"""Water polygons (sea, lakes, rivers) from OpenStreetMap via the Overpass API."""

from __future__ import annotations

import gzip
import json
import math
import os
import time

import numpy as np
import shapely
from shapely.geometry import LineString, Polygon, box

from .geo import tile_name
from .netutil import run_interruptible

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
BBOX_MARGIN = 0.02   # degrees fetched around the tile so coastlines can be closed correctly

# Two smaller queries are accepted far more often by busy public servers than one big one.
QUERIES = {
    "coastline": """[out:json][timeout:300][maxsize:536870912];
way["natural"="coastline"]({s},{w},{n},{e});
out geom;""",
    "inland": """[out:json][timeout:300][maxsize:536870912];
(
  way["natural"="water"]({s},{w},{n},{e});
  relation["natural"="water"]({s},{w},{n},{e});
  way["waterway"="riverbank"]({s},{w},{n},{e});
  relation["waterway"="riverbank"]({s},{w},{n},{e});
  way["landuse"="reservoir"]({s},{w},{n},{e});
  relation["landuse"="reservoir"]({s},{w},{n},{e});
);
out geom;""",
}


class WaterData:
    def __init__(self, sea, inland):
        self.sea = sea
        self.inland = inland
        self.all = shapely.union(sea, inland)

    @property
    def is_empty(self) -> bool:
        return self.all.is_empty


def fetch_osm_water(lat: int, lon: int, cache_dir: str, session, log=print, cancel=None,
                    max_wait_s: float = 240.0) -> dict:
    """Download (once) all OSM water features around a tile. Raises RuntimeError if no server answers."""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"water_{tile_name(lat, lon)}.json.gz")
    if os.path.exists(path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    bbox = dict(s=lat - BBOX_MARGIN, w=lon - BBOX_MARGIN, n=lat + 1 + BBOX_MARGIN, e=lon + 1 + BBOX_MARGIN)
    elements = []
    for label, template in QUERIES.items():
        elements += _overpass(template.format(**bbox), label, session, log, cancel, max_wait_s)
    data = {"elements": elements}
    tmp = path + ".part"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    return data


def _overpass(query: str, label: str, session, log, cancel, max_wait_s: float) -> list:
    t0 = time.time()
    attempt = 0
    last_err = None
    while True:
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        host = url.split("/")[2]
        if cancel is not None and cancel.is_set():
            raise InterruptedError
        try:
            log(f"Downloading {label} data from OpenStreetMap ({host}) ...")
            r = run_interruptible(lambda: session.post(url, data={"data": query}, timeout=330), cancel)
            if r.status_code != 200:
                raise OSError(f"HTTP {r.status_code}")
            data = r.json()          # error pages are HTML -> ValueError
            remark = data.get("remark", "")
            if "runtime error" in remark.lower() or "timed out" in remark.lower():
                raise OSError(remark[:120])
            return data.get("elements", [])
        except (ValueError, OSError) as exc:     # requests exceptions subclass OSError
            last_err = str(exc) if not isinstance(exc, ValueError) else "server returned an error page"
            attempt += 1
            waited = time.time() - t0
            if waited > max_wait_s:
                raise RuntimeError(f"OpenStreetMap servers are busy ({last_err})")
            pause = min(5 * attempt, 30)
            log(f"  {host}: {last_err} - trying another server in {pause} s")
            for _ in range(pause * 4):
                if cancel is not None and cancel.is_set():
                    raise InterruptedError
                time.sleep(0.25)


def _coords(geom_list) -> np.ndarray:
    return np.array([(p["lon"], p["lat"]) for p in geom_list if p is not None], dtype=float)


def _sea_polygon(coast_lines: list, lat: int, lon: int, all_sea_hint: bool):
    """Build the sea area inside the tile from OSM coastline ways (land is left of their direction)."""
    tile = box(lon, lat, lon + 1, lat + 1)
    if not coast_lines:
        return tile if all_sea_hint else Polygon()
    m = BBOX_MARGIN / 2
    frame = box(lon - m, lat - m, lon + 1 + m, lat + 1 + m)
    merged = shapely.line_merge(shapely.MultiLineString(coast_lines))
    clipped = shapely.intersection(merged, frame)
    lines = [g for g in shapely.get_parts(clipped) if g.geom_type == "LineString" and len(g.coords) >= 2]
    if not lines:
        return tile if all_sea_hint else Polygon()
    noded = shapely.union_all(lines + [frame.exterior])
    faces = list(shapely.get_parts(shapely.polygonize(shapely.get_parts(noded))))
    if not faces:
        return Polygon()

    # probe points a tiny distance to the right (sea) and left (land) of every coastline segment
    eps = 1e-6
    pts, votes = [], []
    for ln in lines:
        c = np.asarray(ln.coords)
        a, b = c[:-1], c[1:]
        d = b - a
        length = np.hypot(d[:, 0], d[:, 1])
        ok = length > 4 * eps
        if not ok.any():
            continue
        a, d, length = a[ok], d[ok], length[ok]
        mid = a + d / 2
        right = np.stack([d[:, 1], -d[:, 0]], axis=1) / length[:, None]
        pts.append(mid + eps * right)
        votes.append(np.ones(len(mid)))
        pts.append(mid - eps * right)
        votes.append(-np.ones(len(mid)))
    if not pts:
        return tile if all_sea_hint else Polygon()
    pts = np.concatenate(pts)
    votes = np.concatenate(votes)
    tree = shapely.STRtree(faces)
    pidx, fidx = tree.query(shapely.points(pts), predicate="within")
    score = np.bincount(fidx, weights=votes[pidx], minlength=len(faces))
    sea_faces = [f for f, s in zip(faces, score) if s > 0]
    if not sea_faces:
        return Polygon()
    return shapely.intersection(shapely.union_all(sea_faces), tile)


def build_water(osm: dict, lat: int, lon: int, all_sea_hint: bool,
                min_area_m2: float = 20000.0, simplify_deg: float = 4e-5) -> WaterData:
    tile = box(lon, lat, lon + 1, lat + 1)
    m2_per_deg2 = 111320.0 * 110574.0 * math.cos(math.radians(lat + 0.5))
    min_area = min_area_m2 / m2_per_deg2

    coast, polys = [], []
    for el in osm.get("elements", []):
        tags = el.get("tags", {})
        if tags.get("intermittent") == "yes" or tags.get("seasonal") == "yes":
            continue
        if el["type"] == "way" and "geometry" in el:
            c = _coords(el["geometry"])
            if len(c) < 2:
                continue
            if tags.get("natural") == "coastline":
                coast.append(LineString(c))
            elif len(c) >= 4 and np.allclose(c[0], c[-1]):
                polys.append(shapely.make_valid(Polygon(c)))
        elif el["type"] == "relation":
            lines = []
            for mem in el.get("members", []):
                if mem.get("type") == "way" and mem.get("geometry"):
                    c = _coords(mem["geometry"])
                    if len(c) >= 2:
                        lines.append(LineString(c))
            if lines:
                area = shapely.build_area(shapely.union_all(lines))
                if not area.is_empty:
                    polys.append(area)

    sea = _sea_polygon(coast, lat, lon, all_sea_hint)
    inland = Polygon()
    if polys:
        polys = [p for p in polys if p.area >= min_area]
        if polys:
            inland = shapely.intersection(shapely.union_all(polys), tile)

    def clean(g):
        if g.is_empty:
            return g
        g = shapely.simplify(g, simplify_deg, preserve_topology=True)
        g = shapely.make_valid(g)
        parts = [p for p in shapely.get_parts(g) if p.geom_type == "Polygon" and p.area >= min_area]
        if not parts:
            return Polygon()
        g = shapely.union_all(parts)
        return shapely.intersection(g, tile)

    sea = clean(sea)
    inland = clean(shapely.difference(inland, sea)) if not inland.is_empty else inland
    return WaterData(sea, inland)


def water_from_dem(dem, step: int = 2, simplify_deg: float = 4e-5, min_area_m2: float = 20000.0) -> WaterData:
    """Fallback when OpenStreetMap is unreachable: the elevation data has bathymetry (negative values)
    in the sea, so 'below 0 m' gives a usable, if blockier, coastline."""
    lat, lon = dem.lat, dem.lon
    tile = box(lon, lat, lon + 1, lat + 1)
    a = dem.data[::step, ::step]
    n = dem.size - 1
    d = step / n                                     # degrees per sampled pixel
    mask = a < 0
    if not mask.any():
        return WaterData(Polygon(), Polygon())
    if mask.all():
        return WaterData(tile, Polygon())
    boxes = []
    for r in range(mask.shape[0]):
        row = mask[r].astype(np.int8)
        edges = np.flatnonzero(np.diff(np.concatenate([[0], row, [0]])))
        if len(edges) == 0:
            continue
        lat_c = lat + 1 - r * d
        for c0, c1 in zip(edges[0::2], edges[1::2]):
            boxes.append(box(lon + (c0 - 0.5) * d, lat_c - d / 2, lon + (c1 - 0.5) * d, lat_c + d / 2))
    sea = shapely.union_all(boxes)
    sea = shapely.simplify(shapely.buffer(sea, 0), d * 1.2, preserve_topology=True)
    m2_per_deg2 = 111320.0 * 110574.0 * math.cos(math.radians(lat + 0.5))
    parts = [p for p in shapely.get_parts(shapely.make_valid(sea))
             if p.geom_type == "Polygon" and p.area * m2_per_deg2 >= min_area_m2]
    sea = shapely.intersection(shapely.union_all(parts), tile) if parts else Polygon()
    return WaterData(sea, Polygon())
