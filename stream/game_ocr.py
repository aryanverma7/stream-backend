"""
Screen events for bets: GTA 6's WASTED, BUSTED, a mission failed or
passed, and Deadlock's VICTORY / DEFEAT at the end of a match.

Deadlock runs on the gaming PC itself, so the same PC agent screenshot
works for it; the `win` preset maps victory -> yes and defeat -> no.

GTA 6 is console-only and reaches the gaming PC through a capture card,
shown full screen by Veyra, so the PC agent (pc-ocr) can screenshot it like
any other window. While a bet that settles itself from the screen is open
(a preset with an "auto" mapping - deaths, firsttry, wanted), the agent's
heartbeat answer tells it to watch, and it sends the middle of the screen
here about once a second. Tesseract reads it, and a match against
`gta_ocr_keywords` becomes an event for bets.auto_event().

**Settles bets by default ("act").** Over 19 h of real VODs every banner was
caught; the false alarms were Tesseract on non-game screens, and most were
"passed" with no real one. So "passed" has no default words (finish those
bets with the desk button; give it words in `gta_ocr_keywords` to turn it on),
and "log" stays available: events are spotted, logged, shown on the dashboard
and their frames saved to logs/gta-ocr/, but no bet is touched. The
desk-panel buttons stay the backup and override either way.

**Shapes first, text second.** Tesseract cannot read GTA 6's banner font (it got
1 of 19 real WASTED screens). Each banner is the same word at the same place and
size, so `banner_event` compares that spot with the word's stored shape
(game_ocr_shapes.py) before any OCR. A custom `game_region` of another aspect
ratio falls back to OCR; one of the same ratio elsewhere just never matches.

    gta_ocr_mode               "off" | "log" | "act" (default)  - GTA events
    deadlock_ocr_mode          "off" | "log" | "act" (default)  - victory / defeat
    gta_ocr_keywords           {"wasted": ["WASTED"], ...} - whole words/phrases, any case;
                               merged over the defaults, so it can change one event alone
    gta_ocr_debounce_seconds   one event per this many seconds (a banner stays up for several frames)
"""
import asyncio
import base64
import io
import re
import time
import zlib
from collections import deque

import pytesseract
from aiohttp import web
from PIL import Image, ImageChops, ImageOps

from core.config import config
from core.logger import LOG_DIR, get_logger
from stream import bets, credit_ocr
from stream.game_ocr_shapes import SHAPES

log = get_logger("GameOCR")

DEFAULT_KEYWORDS = {
    "wasted": ["WASTED"],
    "busted": ["BUSTED"],
    "failed": ["MISSION FAILED", "FAILED"],
    # Off by default: only false alarms on real VODs. To turn on: "passed": ["MISSION PASSED", "PASSED"].
    "passed": [],
    "victory": ["VICTORY"],
    "defeat": ["DEFEAT"],
}
# Checked in this order: a mission fail screen after a death can carry both.
EVENT_ORDER = ("wasted", "busted", "failed", "passed", "victory", "defeat")
# Which mode key governs an event; anything not listed is GTA's.
DEADLOCK_EVENTS = {"victory", "defeat"}
DEFAULT_DEBOUNCE_SECONDS = 8
FRAMES_DIR = LOG_DIR / "gta-ocr"
MAX_SAVED_FRAMES = 60
# In log mode a frame is also kept this often with no event in it, so a banner the OCR
# missed still leaves something to tune the keywords from.
SAMPLE_EVERY_SECONDS = 30
MAX_FRAME_BYTES = 4 * 1024 * 1024
# Big banner text, not a paragraph: one block, and a bigger image reads better.
_TESSERACT_CONFIG = "--psm 6"
SHAPE_FRAME = (320, 103)  # the agent's default crop (70% x 40% of a 16:9 screen), shrunk
# On 138 real frames a banner's own shape scores about 0.8, any other frame under 0.5.
SHAPE_MIN_SCORE = 0.65


class GameOcrState:
    def __init__(self):
        self.last_event_at: dict[str, float] = {}
        self.recent: deque = deque(maxlen=20)
        self.frames_seen = 0
        self.last_frame_at: "float | None" = None
        self.last_sample_at = 0.0


_state = GameOcrState()


def _now() -> float:
    return time.time()


def _mode_of(key: str) -> str:
    m = str(config.get(key, "act") or "act").lower()
    return m if m in ("off", "log", "act") else "act"


def mode(event: "str | None" = None) -> str:
    """GTA's mode, or the mode governing `event` (Deadlock's for victory / defeat)."""
    return _mode_of("deadlock_ocr_mode" if event in DEADLOCK_EVENTS else "gta_ocr_mode")


def all_off() -> bool:
    return mode() == "off" and mode("victory") == "off"


def keywords() -> dict:
    custom = config.get("gta_ocr_keywords", None)
    if isinstance(custom, dict) and custom:
        merged = dict(DEFAULT_KEYWORDS)
        merged.update({str(k).lower(): [str(w) for w in (v if isinstance(v, list) else [v])]
                       for k, v in custom.items()})
        return merged
    return DEFAULT_KEYWORDS


def should_watch() -> bool:
    """What the agent's heartbeat answer says: watch the screen only while it could matter."""
    return any(mode(e) != "off" for e in bets.auto_events())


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


def _decode_shape(box, data: str):
    size = (box[2] - box[0], box[3] - box[1])
    mask = Image.frombytes("1", size, zlib.decompress(base64.b64decode(data)))
    return box, [1 if v else 0 for v in mask.convert("L").tobytes()]


_SHAPES = {event: _decode_shape(*shape) for event, shape in SHAPES.items()}


def _correlation(a, b) -> float:
    n, sa, sb = len(a), sum(a), sum(b)
    va = sum(v * v for v in a) - sa * sa / n
    vb = sum(v * v for v in b) - sb * sb / n
    if va < n or vb <= 0:  # a flat patch (black screen) has no shape
        return 0.0
    return (sum(x * y for x, y in zip(a, b)) - sa * sb / n) / (va * vb) ** 0.5


def shape_scores(image: Image.Image) -> dict:
    """How closely the frame matches each banner's shape, -1 to 1; empty when the crop is not the default one."""
    if abs(image.width / image.height - SHAPE_FRAME[0] / SHAPE_FRAME[1]) > 0.15:
        return {}
    r, g, b = image.convert("RGB").resize(SHAPE_FRAME, Image.BOX).split()
    # Darkest channel: white text off a red or blue tint. Brightest: the red or blue text left on black.
    planes = (ImageChops.darker(ImageChops.darker(r, g), b), ImageChops.lighter(ImageChops.lighter(r, g), b))
    return {event: max(_correlation(plane.crop((x0 + dx, y0 + dy, x1 + dx, y1 + dy)).tobytes(), mask)
                       for plane in planes for dx in (-1, 0, 1) for dy in (-1, 0, 1))
            for event, ((x0, y0, x1, y1), mask) in _SHAPES.items()}


def banner_event(image: Image.Image) -> "str | None":
    scores = shape_scores(image)
    best = max(scores, key=scores.get, default=None)
    return best if best and scores[best] >= SHAPE_MIN_SCORE else None


def read_text(image_bytes: bytes) -> str:
    """
    The banner's word if its shape is on the frame, else Tesseract, trying each prepared view until one shows an
    event (see _views). Returns the text of the view that matched, or all
    of it joined when none did.
    """
    image = Image.open(io.BytesIO(image_bytes))
    banner = banner_event(image)
    if banner and detect(banner) == banner:  # an event whose keywords were emptied or changed stays with OCR
        return banner.upper()
    image = _fit(image)
    texts = []
    for view in _views(image):
        text = pytesseract.image_to_string(view, config=_TESSERACT_CONFIG)
        if detect(text):
            return text
        texts.append(text)
    return "\n".join(texts)


def _save_frame(event: str, image_bytes: bytes, folder=None) -> "str | None":
    folder = FRAMES_DIR if folder is None else folder
    try:
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{event}.png"
        (folder / name).write_bytes(image_bytes)
        frames = sorted(folder.glob("*.png"))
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
        if any(mode(e) == "log" for e in bets.auto_events()) and _now() - _state.last_sample_at >= SAMPLE_EVERY_SECONDS:
            _state.last_sample_at = _now()
            _save_frame("sample", image_bytes, FRAMES_DIR / "samples")  # own folder and cap: never pushes out event frames
        return {"event": None}

    debounce = float(config.get("gta_ocr_debounce_seconds", DEFAULT_DEBOUNCE_SECONDS))
    last = _state.last_event_at.get(event, 0.0)
    if _now() - last < debounce:
        return {"event": event, "repeat": True}
    _state.last_event_at[event] = _now()

    current = mode(event)
    if current == "off":
        return {"event": None}
    acted = None
    if current == "act":
        result = await bets.auto_event(event)
        acted = None if result is None else bool(result.get("ok"))
    frame = _save_frame(event, image_bytes)
    record = {"event": event, "at": _now(), "mode": current, "acted": acted, "frame": frame,
              "text": normalize(text)[:120]}
    _state.recent.appendleft(record)
    log.info(f"Game screen: {event.upper()} ({current} mode{', acted' if acted else ''}) - read {record['text']!r}")
    return {"event": event, "acted": acted}


async def handle_frame(request: web.Request) -> web.Response:
    """POST /api/ocr/game-frame - a screenshot from the PC agent while a screen-settled bet is open."""
    if not credit_ocr._agent_secret_ok(request):
        return web.json_response({"error": "Invalid or missing agent secret"}, status=401)
    if all_off():
        return web.json_response({"error": "gta_ocr_mode and deadlock_ocr_mode are off"}, status=409)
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
        "deadlock_mode": mode("victory"),
        "watching": should_watch(),
        "frames_seen": _state.frames_seen,
        "last_frame_age_seconds": None if _state.last_frame_at is None else round(now - _state.last_frame_at, 1),
        "recent": [{**r, "age_seconds": round(now - r["at"], 1)} for r in list(_state.recent)[:10]],
    }


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/ocr/game-frame", handle_frame)
