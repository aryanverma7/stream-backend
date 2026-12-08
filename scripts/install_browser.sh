#!/bin/sh
# One-time install of the optional headless browser (Camoufox) for the flat finder. Run from the Stream folder:
#   sh scripts/install_browser.sh            (uses the backend's venv/bin/python; PYTHON=... overrides)
# It installs the package, downloads the browser (hundreds of MB) and opens a blank page to prove it runs.
# On failure it says so and changes nothing else: flats_browser stays whatever you set, searches run without it.
set -e
cd "$(dirname "$0")/.."
PY="${PYTHON:-venv/bin/python}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "No $PY found. Run this from the Stream folder on the machine that runs the backend (it needs its venv), or set PYTHON=/path/to/python." >&2
  exit 1
fi
echo "Using $PY"
"$PY" -m pip install -r requirements-browser.txt
"$PY" -m camoufox fetch
"$PY" - <<'PYEOF'
from camoufox.sync_api import Camoufox
with Camoufox(headless=True) as browser:
    page = browser.new_page()
    page.goto("about:blank")
print("OK: Camoufox runs on this machine. Set flats_browser to camoufox in Settings > Flat finder, then restart the backend.")
PYEOF
