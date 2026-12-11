#!/usr/bin/env sh
# Start X-Plane Scenery Builder on macOS / Linux.
cd "$(dirname "$0")" || exit 1
python3 -c "import numpy, PIL, shapely, requests, customtkinter, tkintermapview, py7zr" 2>/dev/null \
  || python3 -m pip install -r requirements.txt || exit 1
exec python3 -m xpscenery "$@"
