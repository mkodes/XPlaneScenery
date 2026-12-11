"""Geographic helpers: Web-Mercator (slippy map) math and X-Plane tile naming."""

from __future__ import annotations

import math

import numpy as np

# Web-Mercator cannot represent the poles; X-Plane scenery stops well before this.
MAX_LAT = 85.0
TEXTURE_TILES = 16          # one texture = 16 x 16 slippy tiles
TILE_PX = 256               # pixels per slippy tile
TEXTURE_PX = TEXTURE_TILES * TILE_PX   # 4096


def lonlat_to_tilexy(lon, lat, zoom):
    """Fractional slippy-tile coordinates (x grows east, y grows south). Works on scalars or arrays."""
    n = 2.0 ** zoom
    lat_r = np.radians(np.clip(lat, -MAX_LAT - 0.05, MAX_LAT + 0.05))
    x = (np.asarray(lon, dtype=float) + 180.0) / 360.0 * n
    y = (1.0 - np.log(np.tan(lat_r) + 1.0 / np.cos(lat_r)) / math.pi) / 2.0 * n
    return x, y


def tilex_to_lon(x, zoom):
    return np.asarray(x, dtype=float) / (2.0 ** zoom) * 360.0 - 180.0


def tiley_to_lat(y, zoom):
    n = 2.0 ** zoom
    return np.degrees(np.arctan(np.sinh(math.pi * (1.0 - 2.0 * np.asarray(y, dtype=float) / n))))


def tile_name(lat: int, lon: int) -> str:
    """X-Plane DSF tile name for the 1x1 degree tile whose south-west corner is (lat, lon): '+45+006'."""
    return f"{lat:+03d}{lon:+04d}"


def folder_name(lat: int, lon: int) -> str:
    """X-Plane 10x10 degree 'Earth nav data' folder that contains a tile: '+40+000'."""
    return f"{(lat // 10) * 10:+03d}{(lon // 10) * 10:+04d}"


def parse_tile_name(name: str) -> tuple[int, int]:
    """'+45+006' -> (45, 6)."""
    name = name.strip()
    return int(name[:3]), int(name[3:])


def meters_per_degree(lat: float) -> tuple[float, float]:
    """(meters per degree of longitude, meters per degree of latitude) at a latitude."""
    lat_r = math.radians(lat)
    m_lat = 111132.92 - 559.82 * math.cos(2 * lat_r) + 1.175 * math.cos(4 * lat_r)
    m_lon = 111412.84 * math.cos(lat_r) - 93.5 * math.cos(3 * lat_r)
    return m_lon, m_lat


def texture_blocks_for_tile(lat: int, lon: int, zoom: int):
    """All texture blocks (16x16 slippy tiles, aligned to multiples of 16) that touch a 1x1 degree tile.

    Returns a list of (bx, by) block indices where the block covers slippy tiles
    x in [bx*16, bx*16+16) and y in [by*16, by*16+16).
    """
    x0, y_top = lonlat_to_tilexy(lon, lat + 1, zoom)
    x1, y_bot = lonlat_to_tilexy(lon + 1, lat, zoom)
    bx0 = int(math.floor(float(x0) / TEXTURE_TILES))
    bx1 = int(math.ceil(float(x1) / TEXTURE_TILES))
    by0 = int(math.floor(float(y_top) / TEXTURE_TILES))
    by1 = int(math.ceil(float(y_bot) / TEXTURE_TILES))
    return [(bx, by) for by in range(by0, by1) for bx in range(bx0, bx1)]


def block_bounds(bx: int, by: int, zoom: int) -> tuple[float, float, float, float]:
    """(west, south, east, north) in degrees of a texture block."""
    w = float(tilex_to_lon(bx * TEXTURE_TILES, zoom))
    e = float(tilex_to_lon((bx + 1) * TEXTURE_TILES, zoom))
    n = float(tiley_to_lat(by * TEXTURE_TILES, zoom))
    s = float(tiley_to_lat((by + 1) * TEXTURE_TILES, zoom))
    return w, s, e, n


def ground_resolution(lat: float, zoom: int) -> float:
    """Meters per pixel of a slippy tile at a latitude and zoom."""
    return 156543.03392 * math.cos(math.radians(lat)) / (2 ** zoom)
