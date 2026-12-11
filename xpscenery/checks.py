"""Start-up check that the installed libraries are new enough."""

from __future__ import annotations


def missing_requirements() -> list[str]:
    problems = []
    try:
        import numpy  # noqa: F401
    except ImportError:
        problems.append("numpy is not installed")
    try:
        import shapely
        if not hasattr(shapely, "constrained_delaunay_triangles"):
            problems.append(f"shapely {shapely.__version__} is too old (need 2.1 or newer)")
    except ImportError:
        problems.append("shapely is not installed")
    try:
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buf, format="DDS", pixel_format="DXT1")
    except ImportError:
        problems.append("Pillow is not installed")
    except Exception:
        problems.append("Pillow is too old to write DDS textures (need 11.2 or newer)")
    for mod in ("requests", "customtkinter", "tkintermapview"):
        try:
            __import__(mod)
        except ImportError:
            problems.append(f"{mod} is not installed")
    return problems
