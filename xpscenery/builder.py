"""Builds complete X-Plane scenery packs for 1x1 degree tiles."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests
from requests.adapters import HTTPAdapter

from . import __version__
from .dds import is_current as dds_is_current, write_dds
from .dem import load_dem
from .dsf import encode_mesh_dsf, load_dsf_bytes, make_overlay_dsf, raster_atoms_from
from .geo import TEXTURE_TILES, block_bounds, folder_name, ground_resolution, tile_name
from .imagery import Provider, TileFetcher, provider_by_key
from .mesh import build_mesh, mesh_patches
from .water import build_water, fetch_osm_water, forget_osm_water, water_from_dem
from .xplane import global_dsf_path, register_packs, xplane_root_from_custom_scenery

USER_AGENT = f"XPSceneryBuilder/{__version__}"
OVERLAY_PACK = "yOrtho_Overlays"

MESH_DETAIL = {           # label -> grid spacing in meters
    "Coarse": 400.0,
    "Normal": 200.0,
    "Fine": 100.0,
}


def pack_name(lat: int, lon: int) -> str:
    return f"zOrtho_{tile_name(lat, lon)}"


@dataclass
class BuildSettings:
    custom_scenery: str
    provider: Provider
    zoom: int = 16
    mesh_spacing_m: float = 200.0
    water: bool = True
    overlays: bool = False           # copy X-Plane's buildings/roads/forests into an overlay pack
    copy_rasters: bool = True        # copy XP12 raster layers (bathymetry, seasons, sound) when available
    register_packs: bool = True
    threads: int = 16
    cache_dir: str = "cache"
    skip_existing: bool = True
    extra: dict = field(default_factory=dict)


class BuildCancelled(Exception):
    pass


class TileBuilder:
    """Runs the whole pipeline. Callbacks are invoked from the worker thread."""

    def __init__(self, settings: BuildSettings, log=print, progress=None, cancel: threading.Event | None = None):
        self.s = settings
        self.log = log
        self.progress = progress or (lambda frac, msg: None)
        self.cancel = cancel or threading.Event()
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=max(8, settings.threads + 4))
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.xplane_root = xplane_root_from_custom_scenery(settings.custom_scenery)

    def _check(self):
        if self.cancel.is_set():
            raise BuildCancelled()

    # ------------------------------------------------------------------------------------------
    def build_tiles(self, tiles: list[tuple[int, int]]) -> dict:
        results = {"built": [], "failed": [], "cancelled": False}
        n = len(tiles)
        built_packs = []
        overlay_written = False
        for k, (lat, lon) in enumerate(tiles):
            name = tile_name(lat, lon)

            def tile_progress(frac, msg, k=k, name=name):
                self.progress((k + max(0.0, min(1.0, frac))) / n, f"Tile {k + 1}/{n} {name}: {msg}")
            try:
                self.log(f"=== Building tile {name} ({k + 1} of {n}) ===")
                info = self.build_tile(lat, lon, tile_progress)
                built_packs.append(pack_name(lat, lon))
                overlay_written |= info.get("overlay", False)
                results["built"].append(name)
            except (BuildCancelled, InterruptedError):
                results["cancelled"] = True
                self.log("Build cancelled.")
                break
            except Exception as exc:   # keep going with the other tiles
                import traceback
                self.log(f"ERROR building {name}: {exc}")
                self.log(traceback.format_exc())
                results["failed"].append(name)
        if built_packs and self.s.register_packs:
            try:
                if register_packs(self.s.custom_scenery, built_packs, OVERLAY_PACK if overlay_written else None,
                                  self.log):
                    self.log("Added the new scenery to scenery_packs.ini.")
            except OSError as exc:
                self.log(f"Could not update scenery_packs.ini: {exc}")
        if not results["cancelled"]:
            self.progress(1.0, "Done")
        return results

    # ------------------------------------------------------------------------------------------
    def build_tile(self, lat: int, lon: int, progress) -> dict:
        s = self.s
        t_start = time.time()
        name = tile_name(lat, lon)
        pack = os.path.join(s.custom_scenery, pack_name(lat, lon))
        tex_dir = os.path.join(pack, "textures")
        ter_dir = os.path.join(pack, "terrain")
        dsf_dir = os.path.join(pack, "Earth nav data", folder_name(lat, lon))
        for d in (tex_dir, ter_dir, dsf_dir):
            os.makedirs(d, exist_ok=True)
        cache = os.path.join(s.cache_dir)

        # 1. elevation
        progress(0.0, "elevation")
        try:
            dem = load_dem(lat, lon, os.path.join(cache, "elevation"), self.session, self.log, self.cancel)
        except InterruptedError:
            raise BuildCancelled()
        self._check()

        # 2. water
        water = None
        if s.water:
            progress(0.02, "water (OpenStreetMap)")
            try:
                osm_cache = os.path.join(cache, "osm")
                osm = fetch_osm_water(lat, lon, osm_cache, self.session, self.log, self.cancel)
                water = build_water(osm, lat, lon, all_sea_hint=(not dem.available) or dem.max_elevation <= 0,
                                    dem=dem)
                for note in water.notes:
                    self.log(f"WARNING: {note}")
                if water.notes:
                    # maybe the server sent incomplete data: ask again next time this tile is built
                    forget_osm_water(lat, lon, osm_cache)
            except InterruptedError:
                raise BuildCancelled()
            except RuntimeError as exc:
                self.log(f"WARNING: {exc}. Using the elevation data to find the sea instead "
                         "(coastline is less precise, lakes and rivers are skipped). "
                         "Rebuild the tile later for OpenStreetMap water.")
                water = water_from_dem(dem)
            self.log(f"Water: {water.sea.area * 100:.1f}% sea, {water.inland.area * 100:.2f}% lakes/rivers")
        self._check()

        # 3. mesh
        progress(0.05, "terrain mesh")
        mesh = build_mesh(lat, lon, dem, water, s.zoom, s.mesh_spacing_m, self.log)
        self.log(f"Mesh: {mesh.n_triangles:,} triangles, {len(mesh.blocks)} textures needed")
        self._check()

        # 4. textures
        code = f"{s.provider.code}{s.zoom}"
        tex_names = {b: f"{b[1] * TEXTURE_TILES}_{b[0] * TEXTURE_TILES}_{code}" for b in mesh.blocks}
        todo = [b for b in mesh.blocks
                if not (s.skip_existing and dds_is_current(os.path.join(tex_dir, tex_names[b] + ".dds")))]
        if len(todo) < len(mesh.blocks):
            self.log(f"{len(mesh.blocks) - len(todo)} textures already exist, reusing them.")
        for b in mesh.blocks:
            self._write_ter(os.path.join(ter_dir, tex_names[b] + ".ter"), tex_names[b], b)

        fallback = provider_by_key(s.provider.fallback) if s.provider.fallback else None
        fetcher = TileFetcher(s.provider, self.session, s.threads, self.cancel, self.log, fallback)
        total_tiles = max(1, len(todo) * TEXTURE_TILES * TEXTURE_TILES)
        done_tiles = [0]
        lock = threading.Lock()
        t_tex = time.time()

        def on_tile():
            with lock:
                done_tiles[0] += 1
                dt = done_tiles[0]
            if dt % 64 == 0 or dt == total_tiles:
                frac = dt / total_tiles
                eta = (time.time() - t_tex) / frac * (1 - frac) if frac > 0 else 0
                progress(0.08 + 0.87 * frac,
                         f"imagery {dt:,}/{total_tiles:,} tiles, about {_fmt_eta(eta)} left")

        def make_texture(b):
            self._check()
            img, missing = fetcher.texture(b[0], b[1], s.zoom, on_tile)
            if missing:
                self.log(f"Texture {tex_names[b]}: {missing} image tiles unavailable (filled in).")
            self._check()
            write_dds(img, os.path.join(tex_dir, tex_names[b] + ".dds"))

        try:
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="tex") as ex:
                futures = [ex.submit(make_texture, b) for b in todo]
                for f in futures:
                    try:
                        f.result()
                    except (InterruptedError, BuildCancelled):
                        for g in futures:
                            g.cancel()
                        raise BuildCancelled()
        finally:
            fetcher.close()
        if todo:
            mb = fetcher.bytes / 1e6
            self.log(f"Downloaded {fetcher.downloaded:,} image tiles ({mb:,.0f} MB) in {_fmt_eta(time.time() - t_tex)}.")
            if fetcher.from_fallback:
                self.log(f"{fetcher.from_fallback:,} image tiles came from {fetcher.fallback.provider.name}: "
                         f"{s.provider.name} has no imagery there (open sea or outside its area).")
        self._check()

        # 5. DSF (+ optional data from X-Plane's own scenery)
        progress(0.96, "writing DSF")
        raster = None
        overlay_ok = False
        gpath = global_dsf_path(self.xplane_root, lat, lon) if self.xplane_root else None
        if gpath and (s.copy_rasters or s.overlays):
            gdata = None
            try:
                gdata = load_dsf_bytes(gpath)
            except Exception as exc:
                self.log(f"Could not read X-Plane's default scenery for this tile: {exc}")
            if gdata is not None and s.copy_rasters:
                try:
                    raster = raster_atoms_from(gdata)
                    if raster:
                        self.log(f"Copied raster layers from X-Plane scenery: {', '.join(raster.names)}")
                except Exception as exc:
                    self.log(f"Could not copy raster layers from X-Plane's scenery: {exc}")
                    raster = None
            if s.overlays:
                odir = os.path.join(s.custom_scenery, OVERLAY_PACK, "Earth nav data", folder_name(lat, lon))
                opath = os.path.join(odir, name + ".dsf")
                try:
                    if gdata is None:
                        raise ValueError("no data")
                    overlay = make_overlay_dsf(gdata)
                    os.makedirs(odir, exist_ok=True)
                    with open(opath + ".part", "wb") as f:
                        f.write(overlay)
                    os.replace(opath + ".part", opath)
                    overlay_ok = True
                    self.log("Wrote overlay DSF (X-Plane's roads, buildings and forests) to " + OVERLAY_PACK)
                except Exception as exc:
                    self.log(f"Could not copy X-Plane's buildings, roads and forests for this tile: {exc}")
                    for leftover in (opath, opath + ".part"):     # never leave an empty DSF behind
                        try:
                            if leftover.endswith(".part") or os.path.getsize(leftover) == 0:
                                os.remove(leftover)
                        except OSError:
                            pass
        elif s.overlays:
            self.log("X-Plane's default scenery for this tile was not found - no overlays.")

        terrain_defs = ["terrain_Water"] + [f"terrain/{tex_names[b]}.ter" for b in mesh.blocks]
        index = {b: i + 1 for i, b in enumerate(mesh.blocks)}
        patches = mesh_patches(mesh, index)
        props = [
            # These two properties make X-Plane flatten the mesh under airports (see "DSF Usage in X-Plane").
            ("sim/creation_agent", "X-Plane Scenery Creator 0.9"),
            ("sim/internal_revision", "0"),
            ("sim/overlay", "0"),
        ]
        data = encode_mesh_dsf(lat, lon, terrain_defs, patches, props, raster)
        dsf_path = os.path.join(dsf_dir, name + ".dsf")
        tmp = dsf_path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dsf_path)

        info = {
            "generator": USER_AGENT, "tile": name, "provider": s.provider.name, "zoom": s.zoom,
            "mesh_spacing_m": s.mesh_spacing_m, "water": s.water, "triangles": int(mesh.n_triangles),
            "textures": len(mesh.blocks), "built": time.strftime("%Y-%m-%d %H:%M:%S"),
            "imagery_attribution": s.provider.attribution,
        }
        with open(os.path.join(pack, "build_info.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
        self.log(f"Tile {name} finished in {_fmt_eta(time.time() - t_start)} -> {pack}")
        progress(1.0, "done")
        info["overlay"] = overlay_ok
        return info

    def _write_ter(self, path: str, tex_name: str, block) -> None:
        w, s_, e, n = block_bounds(block[0], block[1], self.s.zoom)
        lat_c, lon_c = (s_ + n) / 2, (w + e) / 2
        size_m = int(ground_resolution(lat_c, self.s.zoom) * 4096)
        text = (
            "A\n800\nTERRAIN\n\n"
            f"LOAD_CENTER {lat_c:.5f} {lon_c:.5f} {size_m} 4096\n"
            f"BASE_TEX_NOWRAP ../textures/{tex_name}.dds\n"
            "NO_ALPHA\n"
        )
        with open(path, "w", encoding="ascii", newline="\n") as f:
            f.write(text)


def _fmt_eta(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60:02d} s"
    return f"{seconds // 3600} h {(seconds % 3600) // 60:02d} min"


def estimate(tiles: list[tuple[int, int]], zoom: int, water_fraction: float = 0.0) -> dict:
    """Rough size/time estimate for the UI."""
    from .geo import texture_blocks_for_tile
    blocks = sum(len(texture_blocks_for_tile(lat, lon, zoom)) for lat, lon in tiles)
    blocks = int(blocks * (1 - water_fraction))
    dds_mb = 11.2
    return {"textures": blocks, "image_tiles": blocks * 256, "disk_gb": blocks * dds_mb / 1024}
