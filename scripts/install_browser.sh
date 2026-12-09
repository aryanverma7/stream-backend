#!/bin/sh
# One-time install of the optional headless browser for the flat finder. Run from the Stream folder:
#   sh scripts/install_browser.sh            Camoufox (downloads its own browser, hundreds of MB; needs macOS 13.5+)
#   sh scripts/install_browser.sh nodriver   nodriver (drives an installed Google Chrome; runs on Catalina)
# Uses the backend's venv/bin/python; PYTHON=... overrides. It installs the package and opens a blank page to
# prove it runs. On failure it says so and changes nothing else: flats_browser stays whatever you set.
set -e
cd "$(dirname "$0")/.."
PY="${PYTHON:-venv/bin/python}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "No $PY found. Run this from the Stream folder on the machine that runs the backend (it needs its venv), or set PYTHON=/path/to/python." >&2
  exit 1
fi
echo "Using $PY"

if [ "$1" = "nodriver" ]; then
  # Same places flats/browser.py's chrome_found() looks.
  if [ ! -d "/Applications/Google Chrome.app" ] && ! command -v google-chrome >/dev/null 2>&1 \
     && ! command -v google-chrome-stable >/dev/null 2>&1; then
    echo "Google Chrome is not installed. Install it first (on macOS Catalina the newest that runs is Chrome 128), then run this again." >&2
    exit 1
  fi
  "$PY" -m pip install -r requirements-nodriver.txt
  if "$PY" - <<'PYEOF'
import nodriver

async def main():
    browser = await nodriver.start(headless=True)
    try:
        await browser.get("about:blank")
    finally:
        browser.stop()

nodriver.loop().run_until_complete(main())
PYEOF
  then
    echo "OK: nodriver runs Chrome on this machine. Set flats_browser to nodriver in Settings > Flat finder, then restart the backend."
  else
    echo "nodriver is installed but could not open Chrome headless (see the error above). Leave flats_browser off." >&2
    exit 1
  fi
  exit 0
fi

if [ -n "$1" ]; then
  echo "Unknown option $1. Use no argument for Camoufox, or: nodriver" >&2
  exit 1
fi
"$PY" -m pip install -r requirements-browser.txt
"$PY" -m camoufox fetch
"$PY" - <<'PYEOF'
from camoufox.sync_api import Camoufox
with Camoufox(headless=True) as browser:
    page = browser.new_page()
    page.goto("about:blank")
print("OK: Camoufox runs on this machine. Set flats_browser to camoufox in Settings > Flat finder, then restart the backend.")
PYEOF
