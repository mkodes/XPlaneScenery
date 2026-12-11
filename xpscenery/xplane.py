"""Finding X-Plane installations and registering scenery packs."""

from __future__ import annotations

import os
import shutil
import sys

from .geo import folder_name, tile_name


def find_xplane_installs() -> list[str]:
    """X-Plane writes the folders it was installed to into x-plane_install_<version>.txt files."""
    if sys.platform.startswith("win"):
        pref_dirs = [os.environ.get("LOCALAPPDATA", "")]
    elif sys.platform == "darwin":
        pref_dirs = [os.path.expanduser("~/Library/Preferences")]
    else:
        pref_dirs = [os.path.expanduser("~/.x-plane")]
    found = []
    for d in pref_dirs:
        for ver in ("12", "11"):
            p = os.path.join(d, f"x-plane_install_{ver}.txt")
            if not os.path.exists(p):
                continue
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        path = line.strip()
                        if path and os.path.isdir(os.path.join(path, "Custom Scenery")) and path not in found:
                            found.append(path)
            except OSError:
                pass
    return found


def xplane_root_from_custom_scenery(custom_scenery: str) -> str | None:
    root = os.path.dirname(os.path.normpath(custom_scenery))
    if os.path.isdir(os.path.join(root, "Global Scenery")) or os.path.isdir(os.path.join(root, "Resources")):
        return root
    return None


def global_dsf_path(xplane_root: str, lat: int, lon: int) -> str | None:
    """Path of X-Plane's own default scenery DSF for a tile (XP12 preferred, then XP11)."""
    for pack in ("X-Plane 12 Global Scenery", "X-Plane 11 Global Scenery", "X-Plane 12 Demo Areas",
                 "X-Plane 11 Demo Areas"):
        p = os.path.join(xplane_root, "Global Scenery", pack, "Earth nav data", folder_name(lat, lon),
                         tile_name(lat, lon) + ".dsf")
        if os.path.exists(p):
            return p
    return None


def register_packs(custom_scenery: str, ortho_packs: list[str], overlay_pack: str | None, log=print) -> bool:
    """Add packs to scenery_packs.ini in a sensible order.

    Orthophoto base meshes go near the bottom (below airports and overlays, above other 'zzz' mesh
    packs); the overlay pack goes right above them.  X-Plane would otherwise put new packs at the top.
    """
    ini = os.path.join(custom_scenery, "scenery_packs.ini")
    if not os.path.exists(ini):
        return False
    with open(ini, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    bak = ini + ".bak"
    if not os.path.exists(bak):
        shutil.copyfile(ini, bak)

    def entry(name):
        return f"SCENERY_PACK Custom Scenery/{name}/"

    ours = [entry(overlay_pack)] if overlay_pack else []
    ours += [entry(n) for n in sorted(ortho_packs)]
    keep = [ln for ln in lines if ln.strip() not in set(ours)]

    # insert above the first other orthophoto / 'zzz' mesh pack, or at the end of the list
    insert_at = len(keep)
    for i, ln in enumerate(keep):
        name = ln.split("Custom Scenery/", 1)[-1].lower() if "Custom Scenery/" in ln else ""
        if ln.startswith("SCENERY_PACK") and (name.startswith("zzz") or name.startswith("zortho_")):
            insert_at = i
            break
    keep[insert_at:insert_at] = ours
    with open(ini, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(keep) + "\n")
    log(f"Updated {ini}")
    return True
