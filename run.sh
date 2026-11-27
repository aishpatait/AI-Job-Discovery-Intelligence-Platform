#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

# --- Detect Python 3 ---
if command -v python3 >/dev/null 2>&1 && python3 -c "import sys; assert sys.version_info >= (3, 10)" 2>/dev/null; then
    GLOBAL_PYTHON=python3
elif command -v python >/dev/null 2>&1 && python -c "import sys; assert sys.version_info >= (3, 10)" 2>/dev/null; then
    GLOBAL_PYTHON=python
else
    echo "ERROR: Python 3.10 or newer was not found. Install Python from https://www.python.org/downloads/ and try again." >&2
    exit 1
fi

# --- Create .venv if missing ---
if [ ! -x ".venv/bin/python" ]; then
    echo "Creating virtual environment ..."
    if ! "$GLOBAL_PYTHON" -m venv .venv; then
        echo "ERROR: Could not create .venv. Install Python's venv support and try again." >&2
        exit 1
    fi
fi
PYTHON=".venv/bin/python"
if ! "$PYTHON" -c "import sys; assert sys.version_info >= (3, 10)" 2>/dev/null; then
    echo "ERROR: .venv is not a working Python 3.10+ environment." >&2
    exit 1
fi

# --- Install core dependencies ---
"$PYTHON" -m pip install --prefer-binary -r requirements.txt

# --- Attempt optional scrapers (non-fatal) ---
if ! "$PYTHON" -m pip install --prefer-binary -r requirements-optional.txt; then
    echo "NOTE: Optional scrapers were not installed; the core app will still run."
fi

# --- Open browser (best-effort) ---
URL="http://127.0.0.1:8000"
if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" 2>/dev/null &
elif command -v open >/dev/null 2>&1; then
    open "$URL" 2>/dev/null &
fi

echo ""
echo "Starting server at $URL  (press Ctrl+C to stop)"
echo ""
exec "$PYTHON" app.py
