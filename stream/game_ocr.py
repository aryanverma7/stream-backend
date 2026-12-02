"""
GTA 6 screen events for bets: WASTED, BUSTED, a mission failed or passed.

GTA 6 is console-only and reaches the gaming PC through a capture card,
shown full screen by Veyra, so the PC agent (pc-ocr) can screenshot it like
any other window. While a bet that settles itself from the screen is open
(a preset with an "auto" mapping - deaths, firsttry, wanted), the agent's
heartbeat answer tells it to watch, and it sends the middle of the screen
here about once a second. Tesseract reads it, and a match against
`gta_ocr_keywords` becomes an event for bets.auto_event().

**Starts in log-only mode.** At launch nobody had published GTA 6's exact
banners: WASTED and BUSTED are still the words, a story mission fail is a
pink "Failed" banner, and the pass screen's wording was unknown. So
`gta_ocr_mode` defaults to "log": events are spotted, logged, shown on the
dashboard and their frames saved to logs/gta-ocr/, but no bet is touched.
After a stream, check those frames, tune the keywords, then set "act". The
desk-panel buttons stay the backup and override either way.

    gta_ocr_mode               "off" | "log" (default) | "act"
    gta_ocr_keywords           {"wasted": ["WASTED"], ...} - whole words/phrases, any case
    gta_ocr_debounce_seconds   one event per this many seconds (a banner stays up for several frames)
"""
import asyncio
import io
import re
import time
from collections import deque

import pytesseract
from aiohttp import web
from PIL import Image, ImageOps

from core.config import config
from core.logger import LOG_DIR, get_logger
from stream import bets, credit_ocr

log = get_logger("GameOCR")

DEFAULT_KEYWORDS = {
    "wasted": ["WASTED"],
    "busted": ["BUSTED"],
    "failed": ["MISSION FAILED", "FAILED"],
    "passed": ["MISSION PASSED", "MISSION COMPLETE", "PASSED"],
}
# Checked in this order: a mission fail screen after a death can carry both.
EVENT_ORDER = ("wasted", "busted", "failed", "passed")
DEFAULT_DEBOUNCE_SECONDS = 8
FRAMES_DIR = LOG_DIR / "gta-ocr"
MAX_SAVED_FRAMES = 60
MAX_FRAME_BYTES = 4 * 1024 * 1024
# Big banner text, not a paragraph: one block, and a bigger image reads better.
_TESSERACT_CONFIG = "--psm 6"


class GameOcrState:
    def __init__(self):
        self.last_event_at: dict[str, float] = {}
        self.recent: deque = deque(maxlen=20)
        self.frames_seen = 0
        self.last_frame_at: "float | None" = None


_state = GameOcrState()


def _now() -> float:
    return time.time()


def mode() -> str:
    m = str(config.get("gta_ocr_mode", "log") or "log").lower()
    return m if m in ("off", "log", "act") else "log"


def keywords() -> dict:
    custom = config.get("gta_ocr_keywords", None)
    if isinstance(custom, dict) and custom:
        return {str(k).lower(): [str(w) for w in (v if isinstance(v, list) else [v])] for k, v in custom.items()}
    return DEFAULT_KEYWORDS


def should_watch() -> bool:
    """What the agent's heartbeat answer says: watch the screen only while it could matter."""
    return mode() != "off" and bets.wants_events()


def normalize(text: str) -> str:
    """Upper case, letters and spaces only, single-spaced - Tesseract's punctuation noise gone."""
    return " ".join(re.sub(r"[^A-Z ]+", " ", (text or "").upper()).split())


def detect(text: str) -> "str | None":
    """The event this OCR text shows, or None. Whole words only: "PASSED" must not hit "BYPASSED"."""
    padded = f" {normalize(text)} "
    words = keywords()
    for event in list(EVENT_ORDER) + [e for e in words if e not in EVENT_ORDER]:
        for phrase in words.get(event, []):
            p = normalize(phrase)
            if p and f" {p} " in padded:
                return event
    return None


def _views(image: Image.Image):
    """
    The same frame prepared a few ways, cheapest and likeliest first. A
    single greyscale pass loses the banners that matter: red WASTED on a
    dark scene and white "Failed" on a pink strip are close in brightness
    to what is around them, but each stands out in one of these.
    """
    rgb = image.convert("RGB")
    grey = ImageOps.autocontrast(rgb.convert("L"))
    hist = grey.histogram()
    dark = sum(hist[:128]) > sum(hist[128:])
    yield ImageOps.invert(grey) if dark else grey
    # Strongly coloured text (red WASTED, gold PASSED): saturation as ink.
    yield ImageOps.invert(ImageOps.autocontrast(_saturation(rgb)))
    # Near-white text on any colour (white on a pink banner): brightness cut.
    yield rgb.convert("L").point(lambda v: 0 if v > 215 else 255)


def _saturation(rgb: Image.Image) -> Image.Image:
    return rgb.convert("HSV").split()[1]


def _fit(image: Image.Image) -> Image.Image:
    if image.width < 1000:
        return image.resize((1000, max(1, int(image.height * 1000 / image.width))))
    return image


def read_text(image_bytes: bytes) -> str:
    """
    Tesseract on a frame, trying each prepared view until one shows an
    event (see _views). Returns the text of the view that matched, or all
    of it joined when none did.
    """
    image = _fit(Image.open(io.BytesIO(image_bytes)))
    texts = []
    for view in _views(image):
        text = pytesseract.image_to_string(view, config=_TESSERACT_CONFIG)
        if detect(text):
            return text
        texts.append(text)
    return "\n".join(texts)


def _save_frame(event: str, image_bytes: bytes) -> "str | None":
    try:
        FRAMES_DIR.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{event}.png"
        (FRAMES_DIR / name).write_bytes(image_bytes)
        frames = sorted(FRAMES_DIR.glob("*.png"))
        for old in frames[:-MAX_SAVED_FRAMES]:
            old.unlink(missing_ok=True)
        return name
    except Exception:
        log.exception("Could not save a GTA OCR frame")
        return None


async def process_frame(image_bytes: bytes) -> dict:
    """OCR one frame and act on (or log) what it shows. Split from the handler so it is testable."""
    _state.frames_seen += 1
    _state.last_frame_at = _now()
    try:
        text = await asyncio.get_running_loop().run_in_executor(credit_ocr._ocr_executor, read_text, image_bytes)
    except pytesseract.TesseractNotFoundError:
        return {"error": "Tesseract is not installed on the Mac mini", "status": 503}
    except Exception as e:
        log.warning(f"Could not read a GTA frame: {e}")
        return {"event": None}
    event = detect(text)
    if event is None:
        return {"event": None}

    debounce = float(config.get("gta_ocr_debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))
    last = _state.last_event_at.get(event, 0.0)
    if _now() - last < debounce:
        return {"event": event, "repeat": True}
    _state.last_event_at[event] = _now()

    current = mode()
    acted = None
    if current == "act":
        result = await bets.auto_event(event)
        acted = None if result is None else bool(result.get("ok"))
    frame = _save_frame(event, image_bytes)
    record = {"event": event, "at": _now(), "mode": current, "acted": acted, "frame": frame,
              "text": normalize(text)[:120]}
    _state.recent.appendleft(record)
    log.info(f"GTA screen: {event.upper()} ({current} mode{', acted' if acted else ''}) - read {record['text']!r}")
    return {"event": event, "acted": acted}


async def handle_frame(request: web.Request) -> web.Response:
    """POST /api/ocr/game-frame - a screenshot from the PC agent while a GTA bet is open."""
    if not credit_ocr._agent_secret_ok(request):
        return web.json_response({"error": "Invalid or missing agent secret"}, status=401)
    if mode() == "off":
        return web.json_response({"error": "gta_ocr_mode is off"}, status=409)
    body = await request.read()
    if not body or len(body) > MAX_FRAME_BYTES:
        return web.json_response({"error": "No image, or too big"}, status=400)
    result = await process_frame(body)
    status = result.pop("status", 200)
    return web.json_response({**result, "watch": should_watch()}, status=status)


def status() -> dict:
    now = _now()
    return {
        "mode": mode(),
        "watching": should_watch(),
        "frames_seen": _state.frames_seen,
        "last_frame_age_seconds": None if _state.last_frame_at is None else round(now - _state.last_frame_at, 1),
        "recent": [{**r, "age_seconds": round(now - r["at"], 1)} for r in list(_state.recent)[:10]],
    }


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/ocr/game-frame", handle_frame)
