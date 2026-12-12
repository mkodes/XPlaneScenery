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
GAP_MAX_DEG = 0.1    # longest break in an OSM coastline that is bridged with a straight line (~11 km)
DEM_LAND_M = 10.0    # elevation that is certainly not sea
DEM_SEA_M = -10.0    # depth that is certainly not land next to a coastline
HIGH_SAMPLES = 20    # ~1 km2 of ground above DEM_LAND_M, far from the coast, inside a 'sea' face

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
    def __init__(self, sea, inland, notes=None):
        self.sea = sea
        self.inland = inland
        self.all = shapely.union(sea, inland)
        self.notes = list(notes or [])     # problems found in the OpenStreetMap data (for the log)

    @property
    def is_empty(self) -> bool:
        return self.all.is_empty


def osm_cache_path(lat: int, lon: int, cache_dir: str) -> str:
    return os.path.join(cache_dir, f"water_{tile_name(lat, lon)}.json.gz")


def forget_osm_water(lat: int, lon: int, cache_dir: str):
    """Drop the cached download so the next build asks OpenStreetMap again."""
    try:
        os.remove(osm_cache_path(lat, lon, cache_dir))
    except OSError:
        pass


def fetch_osm_water(lat: int, lon: int, cache_dir: str, session, log=print, cancel=None,
                    max_wait_s: float = 240.0) -> dict:
    """Download (once) all OSM water features around a tile. Raises RuntimeError if no server answers."""
    os.makedirs(cache_dir, exist_ok=True)
    path = osm_cache_path(lat, lon, cache_dir)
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


def _bridge_gaps(lines: list, frame) -> tuple[list, list]:
    """OpenStreetMap coastlines are sometimes broken (an edit in progress, or an incomplete answer
    from a busy server). A single missing piece lets the sea 'leak' into the land, so the whole
    island would turn into sea. Join every loose end to the nearest loose start instead.
    Returns the bridges and the loose points that could not be joined."""
    edge = frame.exterior
    ends, starts = [], []
    for ln in lines:
        if ln.is_ring:
            continue
        a, b = ln.coords[0], ln.coords[-1]
        if shapely.distance(shapely.Point(b), edge) > 1e-9:
            ends.append(b)
        if shapely.distance(shapely.Point(a), edge) > 1e-9:
            starts.append(a)
    bridges, loose = [], []
    for e in ends:
        if starts:
            d = np.hypot(*(np.asarray(starts) - e).T)
            k = int(np.argmin(d))
            if d[k] <= GAP_MAX_DEG:
                bridges.append(LineString([e, starts.pop(k)]))
                continue
        loose.append(e)
    # the missing piece crossed the edge of the area: run the loose end out to the nearest edge point
    left = []
    for pt, is_end in [(p, True) for p in loose] + [(p, False) for p in starts]:
        q = shapely.Point(pt)
        if shapely.distance(q, edge) <= GAP_MAX_DEG:
            f = shapely.line_interpolate_point(edge, shapely.line_locate_point(edge, q)).coords[0]
            bridges.append(LineString([pt, f] if is_end else [f, pt]))
        else:
            left.append(pt)
    return bridges, left


def _classify_faces(lines: list, frame) -> tuple[list, list]:
    """Split the frame along the coastlines and call each face sea or land: probe points a tiny
    distance to the right (sea) and left (land) of every coastline segment vote."""
    noded = shapely.union_all(lines + [frame.exterior])
    faces = list(shapely.get_parts(shapely.polygonize(shapely.get_parts(noded))))
    if not faces:
        return [], []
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
        return faces, [False] * len(faces)
    pts = np.concatenate(pts)
    votes = np.concatenate(votes)
    pidx, fidx = shapely.STRtree(faces).query(shapely.points(pts), predicate="within")
    score = np.bincount(fidx, weights=votes[pidx], minlength=len(faces))
    return faces, [bool(sc > 0) for sc in score]


def _grow(mask: np.ndarray, r: int) -> np.ndarray:
    """Widen the True areas of a 2-D mask by r cells (square neighbourhood)."""
    for axis in (0, 1):
        pad = [(r, r) if a == axis else (0, 0) for a in range(2)]
        p = np.pad(mask, pad)
        out = np.zeros_like(mask)
        size = mask.shape[axis]
        for k in range(2 * r + 1):
            out |= p[k:k + size] if axis == 0 else p[:, k:k + size]
        mask = out
    return mask


def _dem_counts(faces: list, dem, lines: list, step: int = 8,
                band_km: float = 4.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per face: number of elevation samples (every ~240 m), and of samples more than 10 m above /
    below sea level that are over ~4 km from any coastline. Closer to the coast the elevation data
    is often off (land heights smeared kilometres out to sea, cliffs, narrow inlets)."""
    n = dem.size
    idx = np.arange(0, n, step)
    cell = step / (n - 1)
    band = int(math.ceil(band_km / (cell * 111.0)))
    near = np.zeros((len(idx), len(idx)), bool)
    c = shapely.get_coordinates(shapely.segmentize(np.asarray(lines, dtype=object), cell / 2))
    col = np.clip(np.rint((c[:, 0] - dem.lon) / cell).astype(int), 0, len(idx) - 1)
    row = np.clip(np.rint((dem.lat + 1 - c[:, 1]) / cell).astype(int), 0, len(idx) - 1)
    near[row, col] = True
    far = ~_grow(near, band).ravel()
    xs, ys = np.meshgrid(dem.lon + idx / (n - 1), dem.lat + 1 - idx / (n - 1))
    z = dem.data[np.ix_(idx, idx)].ravel()
    sel = far & ((z > DEM_LAND_M) | (z < DEM_SEA_M))
    px, py, pz = xs.ravel()[sel], ys.ravel()[sel], z[sel]
    total = np.array([f.area for f in faces]) / (cell * cell)       # samples a face holds
    high = np.zeros(len(faces))
    deep = np.zeros(len(faces))
    for i, f in enumerate(faces):
        x0, y0, x1, y1 = f.bounds
        cand = np.flatnonzero((px >= x0) & (px <= x1) & (py >= y0) & (py <= y1))
        if len(cand) == 0:
            continue
        zz = pz[cand][shapely.contains_xy(f, px[cand], py[cand])]
        high[i] = np.count_nonzero(zz > DEM_LAND_M)
        deep[i] = np.count_nonzero(zz < DEM_SEA_M)
    return total, high, deep


def _suspect_faces(faces: list, is_sea: list, dem, lines: list, loose: list) -> list:
    """Faces whose land/sea class clearly contradicts the elevation data. Sea is never more than
    10 m above sea level, so a sea face with much high ground in it is wrong. Land can lie below
    sea level (polders, the Jordan valley), so a land face is only doubted when it is mostly deep
    or holds a loose coastline end (where land and sea have run into one face)."""
    total, high, deep = _dem_counts(faces, dem, lines)
    with_loose = set()
    if loose:
        _, fidx = shapely.STRtree(faces).query(shapely.points(np.asarray(loose)), predicate="intersects")
        with_loose = set(fidx.tolist())
    bad = []
    for i, sea in enumerate(is_sea):
        if sea:
            if high[i] >= HIGH_SAMPLES:
                bad.append(i)
        elif deep[i] >= 10 and (deep[i] > 0.5 * total[i] or i in with_loose):
            bad.append(i)
    return bad


def _sea_polygon(coast_lines: list, lat: int, lon: int, all_sea_hint: bool, dem=None, notes=None):
    """Build the sea area inside the tile from OSM coastline ways (land is left of their direction)."""
    notes = notes if notes is not None else []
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
    bridges, loose = _bridge_gaps(lines, frame)
    if bridges:
        longest = max(b.length for b in bridges) * 111.0
        notes.append(f"The OpenStreetMap coastline is broken in {len(bridges)} place(s) here "
                     f"(longest gap {longest:.1f} km); the gaps were closed with straight lines.")
    if loose:
        notes.append(f"The OpenStreetMap coastline has {len(loose)} loose end(s) that could not be joined.")
    faces, is_sea = _classify_faces(lines + bridges, frame)
    if not faces:
        return Polygon()

    # second opinion from the elevation data, which has the sea floor (negative heights) in it
    sea_parts = [f for f, sea in zip(faces, is_sea) if sea]
    if dem is not None and dem.available:
        bad = _suspect_faces(faces, is_sea, dem, lines + bridges, loose)
        if bad:
            dem_sea = water_from_dem(dem).sea
            sea_parts = [f for i, (f, sea) in enumerate(zip(faces, is_sea)) if sea and i not in bad]
            sea_parts += [shapely.intersection(faces[i], dem_sea) for i in bad]
            km2 = sum(faces[i].area for i in bad) * 111.32 * 110.57 * math.cos(math.radians(lat + 0.5))
            notes.append(f"OpenStreetMap and the elevation data disagree about land and sea over "
                         f"{km2:,.0f} km2 here; the elevation data was used there (blockier shoreline).")
    sea_parts = [g for g in sea_parts if not g.is_empty]
    if not sea_parts:
        return Polygon()
    return shapely.intersection(shapely.union_all(sea_parts), tile)


def build_water(osm: dict, lat: int, lon: int, all_sea_hint: bool, dem=None,
                min_area_m2: float = 20000.0, simplify_deg: float = 4e-5) -> WaterData:
    """Sea and inland water of one tile. With `dem`, the coastline is checked against the elevation
    data; problems found are listed in the result's `notes`."""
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

    notes = []
    sea = _sea_polygon(coast, lat, lon, all_sea_hint, dem, notes)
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
    return WaterData(sea, inland, notes)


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
