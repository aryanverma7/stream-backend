import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aioresponses import aioresponses

from core.config import config
from stream import pc_stats
from stream.widget_hub import widget_hub

FIX = Path(__file__).parent / "fixtures"
URL = "http://192.168.1.20:8085/data.json"


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("fixture", ["lhm_data.json", "lhm_data_old.json"])
def test_parse_lhm_reads_both_formats_with_comma_decimals(fixture):
    out = pc_stats.parse_lhm(_load(fixture))
    assert out["cpu"] == {"name": "AMD Ryzen 7 5800X3D", "load": 37.4, "temp": 71.5,
                          "temps": [{"name": "Core (Tctl/Tdie)", "value": 71.5}, {"name": "CCD1 (Tdie)", "value": 68.3}]}
    assert out["gpu"] == {"name": "NVIDIA GeForce RTX 4070", "load": 96.0, "temp": 63.0, "hotspot": 76.4,
                          "vram_used": 4.95, "vram_total": 11.99, "fan_rpm": 1650.0, "power_w": 182.6}
    assert out["ram"] == {"load": 48.9, "used_gb": 15.6, "total_gb": 31.9}
    assert out["drives"] == [{"name": "Samsung SSD 980 PRO 1TB", "temp": 44.0}]


def test_missing_values_are_null_never_zero():
    tree = _load("lhm_data.json")
    gpu = tree["Children"][0]["Children"][3]
    gpu["Children"] = [g for g in gpu["Children"] if g["Text"] in ("Load",)]  # no temps, fans, power, memory
    tree["Children"][0]["Children"].remove(tree["Children"][0]["Children"][2])  # no RAM
    out = pc_stats.parse_lhm(tree)
    assert out["gpu"]["load"] == 96.0
    assert [k for k, v in out["gpu"].items() if v is None] == ["temp", "hotspot", "vram_used", "vram_total", "fan_rpm", "power_w"]
    assert out["ram"] == {"load": None, "used_gb": None, "total_gb": None}
    assert pc_stats.parse_lhm({"Children": []})["cpu"] == {"name": None, "load": None, "temp": None, "temps": []}


def test_unparseable_values_are_skipped_and_discrete_gpu_preferred():
    tree = _load("lhm_data.json")
    pc = tree["Children"][0]
    cpu = pc["Children"][1]
    cpu["Children"][2]["Children"][0]["Value"] = "-"  # Tctl unreadable: the CCD reading is not a Package match
    igpu = {"Text": "Intel UHD", "ImageURL": "images_icon/intel.png", "Children": [
        {"Text": "Load", "Children": [{"Text": "GPU Core", "Value": "5 %", "SensorId": "/gpu-intel/0/load/0", "Type": "Load"}]}]}
    pc["Children"].insert(0, igpu)
    out = pc_stats.parse_lhm(tree)
    assert out["cpu"]["temp"] is None
    assert out["cpu"]["temps"] == [{"name": "CCD1 (Tdie)", "value": 68.3}]
    assert out["gpu"]["name"] == "NVIDIA GeForce RTX 4070"


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setattr(pc_stats, "_failing", None)
    monkeypatch.setattr(pc_stats, "_checked_at", 0.0)
    monkeypatch.setattr(pc_stats, "_last", None)
    monkeypatch.setattr(pc_stats, "_session", None)
    monkeypatch.setattr(config, "_data", {"pc_stats_url": URL})
    sent = AsyncMock()
    monkeypatch.setattr(widget_hub, "broadcast", sent)
    return sent


@pytest.mark.asyncio
async def test_without_a_panel_only_a_quiet_status_check_every_30_s(hub, monkeypatch):
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: 0)
    fetch = AsyncMock(return_value={"type": "pc_stats", "ok": False, "error": "PC unreachable"})
    monkeypatch.setattr(pc_stats, "fetch", fetch)
    await pc_stats.tick(now=1000.0)
    await pc_stats.tick(now=1029.0)
    assert fetch.await_count == 1
    hub.assert_not_called()
    assert pc_stats.status(now=1029.0) == {"configured": True, "ok": False, "error": "PC unreachable",
                                           "checked_age_seconds": 29, "panel_connected": False}
    await pc_stats.tick(now=1030.0)
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_nothing_at_all_without_an_address(hub, monkeypatch):
    monkeypatch.setattr(config, "_data", {"pc_stats_url": ""})
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: 0)
    fetch = AsyncMock()
    monkeypatch.setattr(pc_stats, "fetch", fetch)
    await pc_stats.tick(now=1000.0)
    fetch.assert_not_awaited()
    assert pc_stats.status()["configured"] is False and pc_stats.status()["ok"] is None


@pytest.mark.asyncio
async def test_polls_and_broadcasts_while_connected(hub, monkeypatch):
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: 1 if tag == "pcstats" else 0)
    with aioresponses() as m:
        m.get(URL, body=(FIX / "lhm_data.json").read_text(encoding="utf-8"))
        await pc_stats.tick()
    payload = hub.call_args.args[0]
    assert hub.call_args.kwargs == {"tag": "pcstats"}
    assert payload["type"] == "pc_stats" and payload["ok"] is True and payload["gpu"]["temp"] == 63.0


@pytest.mark.asyncio
async def test_failures_broadcast_ok_false_and_log_once_per_outage(hub, monkeypatch):
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: 1)
    warn = []
    monkeypatch.setattr(pc_stats.log, "warning", warn.append)
    with aioresponses() as m:
        m.get(URL, exception=__import__("aiohttp").ClientConnectionError("refused"), repeat=True)
        await pc_stats.tick()
        await pc_stats.tick()
    assert hub.call_args.args[0] == {"type": "pc_stats", "ok": False, "error": "PC unreachable"}
    assert len(warn) == 1
    with aioresponses() as m:
        m.get(URL, body="<html>not json")
        await pc_stats.tick()
    assert hub.call_args.args[0]["error"] == "Bad data from LibreHardwareMonitor"
    config._data["pc_stats_url"] = ""
    await pc_stats.tick()
    assert hub.call_args.args[0] == {"type": "pc_stats", "ok": False, "error": "PC stats address not set"}



def test_absurdly_nested_json_is_bad_data_not_a_crash():
    deep = '{"Children":' * 100_000 + "[]" + "}" * 100_000
    assert pc_stats.payload(deep) == {"type": "pc_stats", "ok": False, "error": "Bad data from LibreHardwareMonitor"}


def test_a_logged_address_never_carries_credentials():
    assert pc_stats.safe_url("http://me:hunter2@192.168.1.20:8085/data.json") == "http://192.168.1.20:8085/data.json"


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pc_stats, "_session", None)


def _reading(cpu_load, gpu_temp=None, ram=None):
    return {"cpu": {"load": cpu_load, "temp": None}, "gpu": {"temp": gpu_temp}, "ram": {"used_gb": ram}}


def test_summary_is_a_time_weighted_average_with_high_and_low(session):
    assert pc_stats.summary() is None
    pc_stats.record(_reading(10.0, 60.0), now=1000.0, weight=2.0)
    pc_stats.record(_reading(90.0, 80.0), now=1002.0, weight=2.0)
    out = pc_stats.record(_reading(50.0, None), now=1006.0, weight=4.0)  # GPU temp missing is skipped, not 0
    assert out["since"] == 1000.0
    assert out["cpu_load"] == {"avg": 50.0, "high": 90.0, "low": 10.0}  # (10*2 + 90*2 + 50*4) / 8
    assert out["gpu_temp"] == {"avg": 70.0, "high": 80.0, "low": 60.0}
    assert out["cpu_temp"] is None and out["ram_used"] is None
    assert set(out) == {"since", *pc_stats.SUMMARY_FIELDS}


def test_a_new_session_starts_after_15_minutes_without_an_answer_or_a_new_address(session):
    pc_stats.record(_reading(100.0), now=1000.0, weight=2.0, source="a")
    out = pc_stats.record(_reading(20.0), now=1000.0 + 15 * 60 + 1, weight=30.0, source="a")
    assert out["since"] == 1000.0 + 15 * 60 + 1
    assert out["cpu_load"] == {"avg": 20.0, "high": 20.0, "low": 20.0}
    out = pc_stats.record(_reading(70.0), now=2000.0, weight=2.0, source="b")
    assert out["since"] == 2000.0 and out["cpu_load"]["high"] == 70.0


def _ok(cpu_load):
    return {"type": "pc_stats", "ok": True, **_reading(cpu_load)}


@pytest.mark.asyncio
async def test_quiet_checks_count_30_s_and_an_outage_is_not_credited_to_the_next_reading(hub, monkeypatch):
    panel = {"n": 0}
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: panel["n"])
    answers = []
    monkeypatch.setattr(pc_stats, "fetch", AsyncMock(side_effect=lambda url: answers.pop(0)))
    answers += [_ok(80.0), _ok(10.0)]
    await pc_stats.tick(now=1000.0)  # iPad off: the first quiet check counts for 30 s
    await pc_stats.tick(now=1030.0)
    assert pc_stats.summary()["cpu_load"]["avg"] == 45.0
    panel["n"] = 1  # panel open: an outage of failed 2 s polls, then a spike
    answers += [{"type": "pc_stats", "ok": False, "error": "PC unreachable"}] * 150 + [_ok(100.0)]
    for k in range(151):
        await pc_stats.tick(now=1032.0 + 2 * k)
    assert pc_stats.summary()["cpu_load"]["avg"] == round((80 * 30 + 10 * 30 + 100 * 2) / 62, 2)
    assert pc_stats.summary()["since"] == 1000.0


@pytest.mark.asyncio
async def test_the_broadcast_carries_the_summary_and_failures_do_not_touch_it(hub, monkeypatch):
    monkeypatch.setattr(widget_hub, "connected_count", lambda tag=None: 1)
    body = (FIX / "lhm_data.json").read_text(encoding="utf-8")
    with aioresponses() as m:
        m.get(URL, body=body)
        m.get(URL, exception=__import__("aiohttp").ClientConnectionError("refused"))
        await pc_stats.tick(now=1000.0)
        await pc_stats.tick(now=1002.0)
    first, failed = hub.call_args_list[0].args[0], hub.call_args_list[1].args[0]
    assert first["summary"]["gpu_temp"] == {"avg": 63.0, "high": 63.0, "low": 63.0}
    assert first["summary"]["vram_used"] == {"avg": 4.95, "high": 4.95, "low": 4.95}
    assert "summary" not in failed
    assert pc_stats.summary()["since"] == 1000.0
