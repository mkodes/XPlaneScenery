"""Elevation data: download, cache and sample 1x1 degree DEM tiles.

Source: the AWS Open Data "Terrain Tiles" set in Skadi (SRTM .hgt) layout,
https://registry.opendata.aws/terrain-tiles/ - global, 1 arc-second where SRTM exists, with
bathymetry in the oceans.  Attribution is listed in the README.
"""

from __future__ import annotations

import gzip
import math
import os
import warnings

import numpy as np

from .netutil import run_interruptible

SKADI_URL = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{ns}{alat:02d}/{ns}{alat:02d}{ew}{alon:03d}.hgt.gz"


def skadi_name(lat: int, lon: int) -> tuple[str, str]:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    url = SKADI_URL.format(ns=ns, ew=ew, alat=abs(lat), alon=abs(lon))
    return url, f"{ns}{abs(lat):02d}{ew}{abs(lon):03d}.hgt.gz"


class DEM:
    """A 1x1 degree elevation grid. data[0, 0] is the north-west corner; rows go south."""

    def __init__(self, lat: int, lon: int, data: np.ndarray, available: bool = True):
        self.lat = lat
        self.lon = lon
        self.data = data.astype(np.float32)
        self.available = available

    @property
    def size(self) -> int:
        return self.data.shape[0]

    def smoothed(self, radius_px: int) -> "DEM":
        """Box-filtered copy (removes noise that a coarser mesh would otherwise alias)."""
        if radius_px < 1:
            return self
        sm = _box_blur(self.data, radius_px)
        # keep the original values on the tile border so neighbouring tiles still match up
        sm[0, :], sm[-1, :], sm[:, 0], sm[:, -1] = self.data[0, :], self.data[-1, :], self.data[:, 0], self.data[:, -1]
        return DEM(self.lat, self.lon, sm, self.available)

    def sample(self, lon, lat) -> np.ndarray:
        """Bilinear elevation (meters) at arrays of lon/lat inside the tile."""
        n = self.size - 1
        col = np.clip((np.asarray(lon) - self.lon) * n, 0, n)
        row = np.clip((self.lat + 1 - np.asarray(lat)) * n, 0, n)
        c0 = np.minimum(np.floor(col).astype(np.int64), n - 1)
        r0 = np.minimum(np.floor(row).astype(np.int64), n - 1)
        fc = col - c0
        fr = row - r0
        d = self.data
        top = d[r0, c0] * (1 - fc) + d[r0, c0 + 1] * fc
        bot = d[r0 + 1, c0] * (1 - fc) + d[r0 + 1, c0 + 1] * fc
        return top * (1 - fr) + bot * fr

    @property
    def max_elevation(self) -> float:
        return float(self.data.max())


def _box_blur(a: np.ndarray, r: int) -> np.ndarray:
    def blur_axis(x, axis):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r + 1, r)
        p = np.pad(x, pad, mode="edge").astype(np.float64)
        c = np.cumsum(p, axis=axis)
        if axis == 0:
            return ((c[2 * r + 1:, :] - c[:-2 * r - 1, :]) / (2 * r + 1)).astype(np.float32)
        return ((c[:, 2 * r + 1:] - c[:, :-2 * r - 1]) / (2 * r + 1)).astype(np.float32)
    return blur_axis(blur_axis(a, 0), 1)


def _fill_voids(a: np.ndarray) -> np.ndarray:
    void = (a <= -32767)
    if not void.any():
        return a
    a = a.astype(np.float32)
    a[void] = np.nan
    for _ in range(64):
        nan = np.isnan(a)
        if not nan.any():
            break
        p = np.pad(a, 1, mode="edge")
        neigh = np.stack([p[:-2, 1:-1], p[2:, 1:-1], p[1:-1, :-2], p[1:-1, 2:]])
        with np.errstate(invalid="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            mean = np.nanmean(neigh, axis=0)
        a[nan] = mean[nan]
    a[np.isnan(a)] = 0.0
    return a


def load_dem(lat: int, lon: int, cache_dir: str, session, log=print, cancel=None) -> DEM:
    """Download (once) and load the DEM for a tile."""
    url, fname = skadi_name(lat, lon)
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, fname)
    if not os.path.exists(path):
        log(f"Downloading elevation data {fname} ...")
        r = run_interruptible(lambda: session.get(url, timeout=300), cancel)
        if r.status_code in (403, 404):
            log("No elevation data for this tile, assuming sea level.")
            return DEM(lat, lon, np.zeros((1201, 1201), np.float32), available=False)
        r.raise_for_status()
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(r.content)
        os.replace(tmp, path)
    with gzip.open(path, "rb") as f:
        raw = f.read()
    n = int(math.isqrt(len(raw) // 2))
    if n * n * 2 != len(raw):
        os.remove(path)
        raise RuntimeError(f"Corrupt elevation file {fname}, deleted - please retry.")
    data = np.frombuffer(raw, dtype=">i2").reshape(n, n).astype(np.float32)
    return DEM(lat, lon, _fill_voids(data))
