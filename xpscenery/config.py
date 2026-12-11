"""App folders and saved settings."""

from __future__ import annotations

import json
import os

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(APP_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
PROVIDERS_PATH = os.path.join(DATA_DIR, "providers.json")
LOG_PATH = os.path.join(DATA_DIR, "last_build.log")

DEFAULTS = {
    "custom_scenery": "",
    "provider": "esri",
    "zoom": 16,
    "mesh": "Normal",
    "water": True,
    "overlays": True,
    "register_packs": True,
    "threads": 16,
    "map_lat": 46.5,
    "map_lon": 7.5,
    "map_zoom": 6,
    "satellite": False,
}


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            s.update(json.load(f))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
    except OSError:
        pass
