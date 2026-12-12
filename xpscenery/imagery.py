"""Orthophoto imagery: providers, tile download and 4096 x 4096 texture assembly."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass

import numpy as np
from PIL import Image, ImageFilter

from .geo import TEXTURE_PX, TEXTURE_TILES, TILE_PX


@dataclass
class Provider:
    key: str
    name: str
    url: str                 # placeholders: {z} {x} {y} and optionally {quadkey}
    code: str                # short code used in texture file names
    max_zoom: int
    min_zoom: int = 1
    attribution: str = ""
    description: str = ""
    detect_placeholder: bool = False   # treat grey "Map data not yet available" and plain white/black tiles as missing
    fallback: str = ""                 # key of the provider used where this one has no imagery

    def tile_url(self, z: int, x: int, y: int) -> str:
        return self.url.format(z=z, x=x, y=y, quadkey=quadkey(z, x, y))


DEFAULT_PROVIDERS = [
    Provider("esri", "Esri World Imagery",
             "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
             "ESRI", 19,
             attribution="Esri, Maxar, Earthstar Geographics, and the GIS User Community",
             description="Worldwide, high resolution in most populated areas.",
             detect_placeholder=True),
    Provider("ign", "IGN aerial photos (France & overseas)",
             "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0&LAYER=ORTHOIMAGERY.ORTHOPHOTOS"
             "&STYLE=normal&TILEMATRIXSET=PM&FORMAT=image/jpeg&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}",
             "IGN", 19, min_zoom=13,
             attribution="IGN, BD ORTHO (Licence Ouverte / Etalab 2.0)",
             description="20 cm aerial photos of France and its overseas departments (Reunion, Guadeloupe, "
                         "Martinique, French Guiana, Mayotte). Open licence. Esri fills areas outside France.",
             detect_placeholder=True, fallback="esri"),
    Provider("usgs", "USGS Imagery (USA only)",
             "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
             "USGS", 16,
             attribution="USGS The National Map (public domain)",
             description="United States only. Public domain."),
    Provider("s2", "Sentinel-2 cloudless 2024 (10 m)",
             "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2024_3857/default/g/{z}/{y}/{x}.jpg",
             "S2C", 15,
             attribution="Sentinel-2 cloudless by EOX IT Services GmbH (contains modified Copernicus Sentinel data), CC BY-NC-SA 4.0",
             description="Worldwide, cloud-free, 10 m/pixel. Non-commercial use."),
]


def quadkey(z: int, x: int, y: int) -> str:
    out = []
    for i in range(z, 0, -1):
        d = 0
        mask = 1 << (i - 1)
        if x & mask:
            d += 1
        if y & mask:
            d += 2
        out.append(str(d))
    return "".join(out)


def load_providers(path: str) -> list[Provider]:
    """Default providers plus any extra ones the user added to providers.json."""
    providers = list(DEFAULT_PROVIDERS)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                extra = json.load(f)
            known = {p.key for p in providers}
            for item in extra.get("providers", []):
                p = Provider(**item)
                if p.key not in known:
                    providers.append(p)
        except (OSError, ValueError, TypeError) as exc:
            print(f"Ignoring invalid {path}: {exc}")
    else:
        example = {"providers": [
            {"key": "my_wmts", "name": "My imagery server (example, edit me)",
             "url": "https://example.com/tiles/{z}/{x}/{y}.jpg", "code": "MY", "max_zoom": 18,
             "attribution": "", "description": "Example entry - replace with a server you are allowed to use."}
        ], "_comment": "Add your own XYZ tile servers here. Entries whose key already exists are ignored. "
                       "The example entry is only shown if you change its url."}
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(example, f, indent=2)
        except OSError:
            pass
    return [p for p in providers if "example.com" not in p.url]


def provider_by_key(key: str, providers: list | None = None) -> Provider | None:
    for p in (providers or DEFAULT_PROVIDERS):
        if p.key == key:
            return p
    return None


def _is_placeholder(img: Image.Image) -> bool:
    a = np.asarray(img.convert("RGB").reduce(4)).reshape(-1, 3).astype(np.int16)
    if a.std(axis=0).max() <= 1.5 and (a.mean() >= 250 or a.mean() <= 5):
        return True                       # plain white/black: outside the provider's coverage
    med = np.median(a, axis=0)
    if np.abs(med - 204).max() > 3:
        return False
    return (np.abs(a - med).max(axis=1) <= 6).mean() > 0.85


BLANK_RUN = 24   # pixels: shorter runs of pure white are real things (roofs, aircraft, snow patches)


def _white_runs(m: np.ndarray) -> np.ndarray:
    """Pixels that belong to a horizontal run of at least BLANK_RUN True pixels."""
    starts = np.lib.stride_tricks.sliding_window_view(m, BLANK_RUN, axis=1).all(axis=2)
    if not starts.any():
        return np.zeros_like(m)
    c = np.zeros((m.shape[0], m.shape[1] + 1), np.int32)
    c[:, :starts.shape[1]] += starts
    c[:, BLANK_RUN:BLANK_RUN + starts.shape[1]] -= starts
    return np.cumsum(c, axis=1)[:, :m.shape[1]] > 0


def _blank_mask(img: Image.Image) -> np.ndarray | None:
    """Plain white areas where a provider's coverage ends inside a tile (long straight white runs)."""
    white = (np.asarray(img) >= 250).all(axis=2)
    if white.sum() < BLANK_RUN:
        return None
    m = _white_runs(white) | _white_runs(white.T).T
    return m if m.any() else None


class TileFetcher:
    """Thread-safe tile downloader with retries and lower-zoom fallback for missing tiles."""

    def __init__(self, provider: Provider, session, threads: int = 16, cancel: threading.Event | None = None,
                 log=print, fallback: Provider | None = None):
        self.provider = provider
        self.session = session
        self.cancel = cancel or threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="tiles")
        self.log = log
        self.stats_lock = threading.Lock()
        self.downloaded = 0
        self.bytes = 0
        self.failed = 0
        self.from_fallback = 0
        # tiles this provider has no imagery for come from the fallback provider (same zoom)
        self.fallback = (TileFetcher(fallback, session, 1, self.cancel, log)
                         if fallback is not None and fallback.key != provider.key else None)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.fallback is not None:
            self.fallback.close()

    def fetch(self, z: int, x: int, y: int) -> Image.Image | None:
        """Download one tile; None if the server has no imagery for it."""
        url = self.provider.tile_url(z, x, y)
        delay = 1.0
        for attempt in range(6):
            if self.cancel.is_set():
                raise InterruptedError
            try:
                r = self.session.get(url, timeout=30)
                if r.status_code in (404, 204, 400):
                    return None
                if r.status_code in (429, 500, 502, 503, 504):
                    raise OSError(f"HTTP {r.status_code}")
                r.raise_for_status()
                img = Image.open(io.BytesIO(r.content))
                img.load()
                img = img.convert("RGB")
                with self.stats_lock:
                    self.downloaded += 1
                    self.bytes += len(r.content)
                if self.provider.detect_placeholder and _is_placeholder(img):
                    return None
                if img.size != (TILE_PX, TILE_PX):
                    img = img.resize((TILE_PX, TILE_PX), Image.Resampling.LANCZOS)
                return img
            except (InterruptedError, RuntimeError):
                raise
            except Exception as exc:   # network errors, bad image data
                if attempt == 5:
                    with self.stats_lock:
                        self.failed += 1
                        failed, ok = self.failed, self.downloaded
                    self.log(f"Giving up on tile {z}/{x}/{y}: {exc}")
                    if failed >= 40 and failed > ok:
                        raise RuntimeError(f"Cannot download imagery from {self.provider.name} "
                                           f"(last error: {exc}). Check your internet connection.")
                    return None
                time.sleep(delay)
                delay = min(delay * 2, 20)
        return None

    def _fallback(self, z: int, x: int, y: int, parents: dict, lock: threading.Lock) -> Image.Image | None:
        """Up-sample the matching part of a lower-zoom tile."""
        for k in range(1, 6):
            pz = z - k
            if pz < self.provider.min_zoom:
                break
            key = (pz, x >> k, y >> k)
            with lock:
                have = key in parents
                img = parents.get(key)
            if not have:
                img = self.fetch(*key)
                with lock:
                    parents[key] = img
            if img is None:
                continue
            sub = TILE_PX >> k
            ox = (x - ((x >> k) << k)) * sub
            oy = (y - ((y >> k) << k)) * sub
            part = img.crop((ox, oy, ox + sub, oy + sub))
            if self.provider.detect_placeholder and _is_placeholder(part.resize((64, 64))):
                continue          # the parent tile has imagery, but not in this corner of it
            return part.resize((TILE_PX, TILE_PX), Image.Resampling.BICUBIC)
        return None

    def _fill_blank_parts(self, img: Image.Image, z: int, x: int, y: int, fb_parents: dict,
                          lock: threading.Lock) -> Image.Image:
        """Tiles on the edge of a provider's coverage are partly plain white: take those pixels from
        the fallback provider."""
        blank = _blank_mask(img)
        if blank is None:
            return img
        fb = self.fallback.fetch(z, x, y) or self.fallback._fallback(z, x, y, fb_parents, lock)
        if fb is None:
            return img
        # widen the blank area a little to cover the JPEG fuzz along its edge
        mask = Image.fromarray(blank.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(7))
        out = img.copy()
        out.paste(fb, (0, 0), mask)
        return out

    def texture(self, bx: int, by: int, zoom: int, on_tile=None) -> tuple[Image.Image, int]:
        """Assemble the 4096 x 4096 texture of block (bx, by). Returns (image, number of missing tiles)."""
        canvas = Image.new("RGB", (TEXTURE_PX, TEXTURE_PX))
        parents: dict = {}
        fb_parents: dict = {}
        plock = threading.Lock()
        missing = []

        def job(i, j):
            x, y = bx * TEXTURE_TILES + i, by * TEXTURE_TILES + j
            img = self.fetch(zoom, x, y)
            if img is None:
                img = self._fallback(zoom, x, y, parents, plock)
            if img is not None and self.fallback is not None and self.provider.detect_placeholder:
                img = self._fill_blank_parts(img, zoom, x, y, fb_parents, plock)
            if img is None and self.fallback is not None:
                img = self.fallback.fetch(zoom, x, y) or self.fallback._fallback(zoom, x, y, fb_parents, plock)
                if img is not None:
                    with self.stats_lock:
                        self.from_fallback += 1
            if on_tile:
                on_tile()
            return i, j, img

        futures = [self.pool.submit(job, i, j) for j in range(TEXTURE_TILES) for i in range(TEXTURE_TILES)]
        try:
            for f in futures:
                i, j, img = f.result()
                if img is None:
                    missing.append((i, j))
                else:
                    canvas.paste(img, (i * TILE_PX, j * TILE_PX))
        except BaseException:
            for f in futures:
                f.cancel()
            raise
        if missing:
            have = len(futures) - len(missing)
            if have:
                mean = tuple(int(v) for v in np.asarray(canvas.reduce(64)).reshape(-1, 3).mean(0) * 256 / max(1, have))
            else:
                mean = (88, 96, 74)
            fill = Image.new("RGB", (TILE_PX, TILE_PX), mean)
            for i, j in missing:
                canvas.paste(fill, (i * TILE_PX, j * TILE_PX))
        return canvas, len(missing)


def provider_dict(p: Provider) -> dict:
    return asdict(p)
