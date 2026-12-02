"""
The gaming PC's load and temperatures for the iPad desk panel (desk/desk.html), on tag "pcstats".

The PC runs only LibreHardwareMonitor with its web server on; this polls its data.json every
POLL_SECONDS while a desk panel is connected (otherwise one unbroadcast check every
STATUS_CHECK_SECONDS for the dashboard's status row) and broadcasts
  {"type": "pc_stats", "ok": true, "at": epoch, "cpu": {...}, "gpu": {...}, "ram": {...}, "drives": [...],
   "summary": {"since": epoch, "cpu_load": {"avg": n, "high": n, "low": n} | null, ...}}
or {"type": "pc_stats", "ok": false, "error": "<short reason>"}.
Any value LHM did not report is null, never 0. "summary" is the average, high and low of each tile's
value over this session: since the PC first answered after SESSION_GAP_SECONDS with no answer (a PC
switched off for the night starts a new session) or since the address changed. The average is time-weighted, so the quiet 30 s checks
and the 2 s panel polls count for the time they cover. Setup: docs/DESK_PANEL.md.
"""
import asyncio
import json
import re
import time

import aiohttp
from yarl import URL

from core.config import config
from core.logger import get_logger
from stream.widget_hub import widget_hub

log = get_logger("PcStats")

POLL_SECONDS = 2
TIMEOUT_SECONDS = 2
TAG = "pcstats"

_task: "asyncio.Task | None" = None
_failing: "str | None" = None  # the current outage's reason, so it is logged once
STATUS_CHECK_SECONDS = 30
_checked_at = 0.0
_last: "dict | None" = None  # the newest check, for status()

SESSION_GAP_SECONDS = 15 * 60
# summary key -> (section, field) of the parsed payload
SUMMARY_FIELDS = {"cpu_load": ("cpu", "load"), "cpu_temp": ("cpu", "temp"), "gpu_load": ("gpu", "load"),
                  "gpu_temp": ("gpu", "temp"), "gpu_hotspot": ("gpu", "hotspot"), "gpu_power": ("gpu", "power_w"),
                  "vram_used": ("gpu", "vram_used"), "ram_used": ("ram", "used_gb")}
_session: "dict | None" = None  # {"since", "last", "stats": {key: [weighted sum, weight, high, low]}}

_NUMBER = re.compile(r"\s*(-?\d+(?:[.,]\d+)?)")
# Older LHM builds give no Type: the sensor group's Text says it instead.
_GROUP_TYPES = {"temperatures": "Temperature", "load": "Load", "loads": "Load", "data": "Data",
                "smalldata": "SmallData", "fans": "Fan", "powers": "Power", "clocks": "Clock"}
_ICON_KINDS = {"cpu.png": "cpu", "nvidia.png": "gpu-nvidia", "ati.png": "gpu-amd", "amd.png": "gpu-amd",
               "intel.png": "gpu-intel", "ram.png": "ram", "hdd.png": "drive", "nvme.png": "drive"}


def _number(value) -> "float | None":
    m = _NUMBER.match(str(value or ""))
    return float(m.group(1).replace(",", ".")) if m else None


def _gb(value) -> "float | None":
    n = _number(value)
    if n is None:
        return None
    return round(n / 1024, 2) if "MB" in str(value) else round(n, 2)


def _kind(hw: dict, sensors: list) -> "str | None":
    for s in sensors:
        part = str(s.get("SensorId") or "").split("/")
        if len(part) > 1 and part[1]:
            p = part[1]
            if p in ("amdcpu", "intelcpu"):
                return "cpu"
            if p.startswith("gpu-"):
                return p
            if p == "ram":
                return "ram"
            if p in ("nvme", "hdd", "ssd", "storage"):
                return "drive"
            return None
    icon = str(hw.get("ImageURL") or "").rsplit("/", 1)[-1]
    return _ICON_KINDS.get(icon)


def _hardware(tree: dict) -> list:
    """[(hardware node, [(type, leaf)])]: a hardware node is the grandparent of a sensor leaf."""
    found = []

    def walk(node, parent, grand):
        children = node.get("Children") or []
        if not children:
            if parent is not None and grand is not None and str(node.get("Value") or "").strip():
                t = node.get("Type") or _GROUP_TYPES.get(str(parent.get("Text") or "").lower().replace(" ", ""))
                for hw, sensors in found:
                    if hw is grand:
                        sensors.append((t, node))
                        break
                else:
                    found.append((grand, [(t, node)]))
            return
        for c in children:
            if isinstance(c, dict):
                walk(c, node, parent)

    walk(tree, None, None)
    return found


def _find(sensors, kind, *names):
    """Value of the first sensor of `kind` whose name is one of `names`, in that order of preference."""
    for name in names:
        for t, s in sensors:
            if t == kind and s.get("Text") == name:
                return s.get("Value")
    return None


def _first(sensors, kind):
    return next((s.get("Value") for t, s in sensors if t == kind), None)


def parse_lhm(tree: dict) -> dict:
    cpu = gpu = ram = None
    gpus, drives = [], []
    for hw, sensors in _hardware(tree):
        kind = _kind(hw, [s for _, s in sensors])
        name = hw.get("Text")
        if kind == "cpu" and cpu is None:
            temp = None
            for t, s in sensors:  # "Package", "Core (Tctl/Tdie)", "Core Max": the first one present
                if t == "Temperature" and any(k in str(s.get("Text")) for k in ("Package", "Tctl/Tdie", "Core Max")):
                    temp = _number(s.get("Value"))
                    break
            cpu = {"name": name, "load": _number(_find(sensors, "Load", "CPU Total")), "temp": temp,
                   "temps": [{"name": s.get("Text"), "value": v} for t, s in sensors
                             if t == "Temperature" and (v := _number(s.get("Value"))) is not None]}
        elif kind and kind.startswith("gpu-"):
            gpus.append((kind, name, sensors))
        elif kind == "ram" and ram is None:
            used = _gb(_find(sensors, "Data", "Memory Used") or _find(sensors, "SmallData", "Memory Used"))
            avail = _gb(_find(sensors, "Data", "Memory Available") or _find(sensors, "SmallData", "Memory Available"))
            ram = {"load": _number(_find(sensors, "Load", "Memory")), "used_gb": used,
                   "total_gb": round(used + avail, 2) if used is not None and avail is not None else None}
        elif kind == "drive":
            temp = _number(_first(sensors, "Temperature"))
            if temp is not None:
                drives.append({"name": name, "temp": temp})
    if gpus:
        kind, name, sensors = next((g for g in gpus if g[0] in ("gpu-nvidia", "gpu-amd")), gpus[0])
        mem = lambda n: _gb(_find(sensors, "SmallData", n) or _find(sensors, "Data", n))  # noqa: E731
        gpu = {"name": name, "load": _number(_find(sensors, "Load", "GPU Core")),
               "temp": _number(_find(sensors, "Temperature", "GPU Core")),
               "hotspot": _number(_find(sensors, "Temperature", "GPU Hot Spot")),
               "vram_used": mem("GPU Memory Used"), "vram_total": mem("GPU Memory Total"),
               "fan_rpm": _number(_first(sensors, "Fan")),
               "power_w": _number(_find(sensors, "Power", "GPU Package", "GPU Power") or _first(sensors, "Power"))}
    empty_cpu = {"name": None, "load": None, "temp": None, "temps": []}
    empty_gpu = dict.fromkeys(("name", "load", "temp", "hotspot", "vram_used", "vram_total", "fan_rpm", "power_w"))
    return {"cpu": cpu or empty_cpu, "gpu": gpu or empty_gpu,
            "ram": ram or {"load": None, "used_gb": None, "total_gb": None}, "drives": drives}


def safe_url(url: str) -> str:
    """The address for a log line, without any user:password@ (LHM's web server can take basic auth)."""
    try:
        return str(URL(url).with_user(None))
    except (ValueError, TypeError):
        return "(unparseable address)"


async def fetch(url: str) -> dict:
    """One poll as the broadcast payload. Never raises."""
    if not url:
        return {"type": "pc_stats", "ok": False, "error": "PC stats address not set"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as s:
            async with s.get(url) as resp:
                if resp.status != 200:
                    return {"type": "pc_stats", "ok": False, "error": f"PC answered HTTP {resp.status}"}
                body = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return {"type": "pc_stats", "ok": False, "error": "PC unreachable"}
    return payload(body)


def payload(body: str) -> dict:
    """The broadcast payload for one data.json body. Never raises (deep nesting is a RecursionError)."""
    try:
        tree = json.loads(body)
        if not isinstance(tree, dict):
            raise ValueError
        return {"type": "pc_stats", "ok": True, "at": time.time(), **parse_lhm(tree)}
    except (ValueError, TypeError, AttributeError, RecursionError):
        return {"type": "pc_stats", "ok": False, "error": "Bad data from LibreHardwareMonitor"}


def record(data: dict, now: float, weight: float, source: str = "") -> dict:
    """Add one good reading, counting for `weight` seconds, to the session and return the session's summary.
    A new session starts after SESSION_GAP_SECONDS without a good reading, or when the PC address changes."""
    global _session
    if (_session is None or now - _session["last"] > SESSION_GAP_SECONDS or now < _session["last"]
            or _session["source"] != source):
        _session = {"since": now, "last": now, "source": source, "stats": {}}
    _session["last"] = now
    for key, (section, field) in SUMMARY_FIELDS.items():
        v = (data.get(section) or {}).get(field)
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue
        st = _session["stats"].get(key)
        if st is None:
            _session["stats"][key] = [v * weight, weight, v, v]
        else:
            st[0] += v * weight
            st[1] += weight
            st[2] = max(st[2], v)
            st[3] = min(st[3], v)
    return summary()


def summary() -> "dict | None":
    if _session is None:
        return None
    out = {"since": _session["since"]}
    for key in SUMMARY_FIELDS:
        st = _session["stats"].get(key)
        out[key] = None if st is None else {"avg": round(st[0] / st[1], 2) if st[1] else st[2],  # weight 0: same instant
                                             "high": st[2], "low": st[3]}
    return out


async def tick(now: "float | None" = None) -> None:
    """Every POLL_SECONDS while a desk panel is open; otherwise one quiet check every STATUS_CHECK_SECONDS
    (no broadcast), so the dashboard's status row stays current without the panel."""
    global _failing, _checked_at, _last
    now = time.time() if now is None else now
    url = str(config.get("pc_stats_url", "") or "").strip()
    panel = widget_hub.connected_count(TAG) > 0
    if not panel and (not url or now - _checked_at < STATUS_CHECK_SECONDS):
        return
    payload = await fetch(url)
    # A reading counts for the time since the previous check (failed ones too, so an outage is not credited
    # to the first reading after it), at most one quiet-check interval.
    cadence = POLL_SECONDS if panel else STATUS_CHECK_SECONDS
    weight = min(max(now - _checked_at, 0.0), float(STATUS_CHECK_SECONDS)) if _checked_at else float(cadence)
    _checked_at = now
    _last = {"ok": payload["ok"], "error": payload.get("error"), "at": now}
    if payload["ok"]:
        payload["summary"] = record(payload, now, weight, url)
        if _failing:
            log.info("PC stats are back")
        _failing = None
    elif url and _failing != payload["error"]:
        log.warning(f"PC stats: {payload['error']} ({safe_url(url)})")
        _failing = payload["error"]
    if panel:
        await widget_hub.broadcast(payload, tag=TAG)


def status(now: "float | None" = None) -> dict:
    """For /api/status: configured, the last check's answer (ok null = not checked yet), how long ago, and
    whether a panel is open."""
    now = time.time() if now is None else now
    url = str(config.get("pc_stats_url", "") or "").strip()
    last = _last if url else None
    return {"configured": bool(url), "ok": last["ok"] if last else None, "error": last["error"] if last else None,
            "checked_age_seconds": max(0, round(now - last["at"])) if last else None,
            "panel_connected": widget_hub.connected_count(TAG) > 0}


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("PC stats broadcast failed")
        await asyncio.sleep(POLL_SECONDS)


async def start() -> None:
    """Safe to call twice."""
    global _task
    if _task and not _task.done():
        return
    _task = asyncio.create_task(_loop())


async def stop() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None
