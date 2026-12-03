"""
game_ocr against real screenshots. The images are other people's footage and are
never committed: only fixtures/game_ocr_real/manifest.json is (file, source with
its timestamp, expected event or null). Every entry whose image is present is
checked; with no images or no tesseract binary this skips.
"""
import io
import json
import os
from pathlib import Path

import pytest
from PIL import Image

from core.config import config
from stream import credit_ocr, game_ocr

ROOT = Path(__file__).parent / "fixtures" / "game_ocr_real"
ENTRIES = [e for e in json.loads((ROOT / "manifest.json").read_text()) if (ROOT / e["file"]).exists()]

pytestmark = pytest.mark.skipif(not credit_ocr._find_tesseract(os.environ)
                                or not os.path.exists(credit_ocr._find_tesseract(os.environ)),
                                reason="no tesseract binary (set DUALBLADEX_TESSERACT)")


def agent_frame(name: str) -> bytes:
    """The frame as the PC agent sends it: game_watch.default_region + frame_bytes in pc-ocr."""
    image = Image.open(ROOT / name).convert("RGB")
    w, h = image.size
    left, top = int(w * 0.15), int(h * 0.30)
    image = image.crop((left, top, left + int(w * 0.70), top + int(h * 0.40)))
    if image.width > 1280:
        image = image.resize((1280, max(1, int(image.height * 1280 / image.width))))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


@pytest.mark.skipif(not ENTRIES, reason="no real screenshots here (they are never committed)")
@pytest.mark.parametrize("entry", ENTRIES, ids=lambda e: e["file"])
def test_real_frame(entry, monkeypatch):
    monkeypatch.setattr(config, "_data", {})
    text = game_ocr.read_text(agent_frame(entry["file"]))
    got = game_ocr.detect(text)
    if entry.get("known_miss") and got is None:  # a wrong event still fails
        pytest.xfail(entry["known_miss"])
    assert got == entry["event"], game_ocr.normalize(text)[:200]
