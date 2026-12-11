"""Command-line interface: python -m xpscenery build +45+006 [+45+007 ...] --out "X-Plane 12/Custom Scenery"."""

from __future__ import annotations

import argparse
import sys

from . import config
from .builder import MESH_DETAIL, BuildSettings, TileBuilder
from .geo import parse_tile_name
from .imagery import load_providers
from .xplane import find_xplane_installs


def main(argv=None) -> int:
    providers = load_providers(config.PROVIDERS_PATH)
    ap = argparse.ArgumentParser(prog="python -m xpscenery build",
                                 description="Build orthophoto scenery tiles for X-Plane without the GUI.")
    ap.add_argument("command", choices=["build"])
    ap.add_argument("tiles", nargs="+", help="tiles like +45+006 (south-west corner lat/lon)")
    ap.add_argument("--out", help="X-Plane 'Custom Scenery' folder (default: detected X-Plane install)")
    ap.add_argument("--provider", default="esri", choices=[p.key for p in providers])
    ap.add_argument("--zoom", type=int, default=16, help="imagery zoom level (15=~4.8 m/px ... 18=~0.6 m/px)")
    ap.add_argument("--mesh", default="Normal", choices=list(MESH_DETAIL))
    ap.add_argument("--no-water", action="store_true", help="do not cut sea/lakes/rivers into the mesh")
    ap.add_argument("--no-overlays", action="store_true", help="do not copy X-Plane's buildings/roads/forests")
    ap.add_argument("--no-register", action="store_true", help="do not edit scenery_packs.ini")
    ap.add_argument("--threads", type=int, default=16)
    a = ap.parse_args(argv)

    out = a.out
    if not out:
        installs = find_xplane_installs()
        if not installs:
            ap.error("no X-Plane install found, please pass --out")
        import os
        out = os.path.join(installs[0], "Custom Scenery")
    provider = next(p for p in providers if p.key == a.provider)
    zoom = min(a.zoom, provider.max_zoom)
    settings = BuildSettings(out, provider, zoom, MESH_DETAIL[a.mesh], water=not a.no_water,
                             overlays=not a.no_overlays, register_packs=not a.no_register,
                             threads=a.threads, cache_dir=config.CACHE_DIR)
    tiles = [parse_tile_name(t) for t in a.tiles]
    last = [-1.0]

    def progress(frac, msg):
        if frac - last[0] >= 0.01 or frac >= 1.0:
            last[0] = frac
            print(f"[{frac * 100:5.1f}%] {msg}", flush=True)

    res = TileBuilder(settings, log=lambda m: print(m, flush=True), progress=progress).build_tiles(tiles)
    print(f"Built: {', '.join(res['built']) or '-'}   Failed: {', '.join(res['failed']) or '-'}")
    return 0 if not res["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
