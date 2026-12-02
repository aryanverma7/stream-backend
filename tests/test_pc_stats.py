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
