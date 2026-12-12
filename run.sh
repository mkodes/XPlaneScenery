#!/usr/bin/env sh
# Starts X-Plane Scenery Builder on macOS / Linux. On first run it creates a private Python
# environment in the .venv folder next to this file and installs the required packages there.
cd "$(dirname "$0")" || exit 1

if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c "import sys" 2>/dev/null; then
  echo "Creating a private Python environment in the .venv folder (only needed once)..."
  rm -rf .venv
  python3 -m venv .venv || {
    echo "Could not create the environment. Python 3.10+ with venv and Tk is needed"
    echo "(Debian/Ubuntu: sudo apt install python3-venv python3-tk, macOS: brew install python-tk)."
    exit 1
  }
fi

if ! .venv/bin/python -c "import numpy, PIL, shapely, requests, customtkinter, tkintermapview, py7zr" 2>/dev/null; then
  echo "Installing the required Python packages into .venv (only needed once)..."
  .venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt || exit 1
fi

exec .venv/bin/python -m xpscenery "$@"
