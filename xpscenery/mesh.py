"""Terrain mesh generation for one 1x1 degree tile.

The mesh is a rectilinear grid whose lines include every texture boundary, so each grid cell lies
inside exactly one orthophoto texture.  Cells crossed by a coastline or a lake/river shore are cut
along the water boundary (the whole set of such cells is noded in one GEOS operation, so cut cells
share identical vertices with their neighbours and the mesh has no T-junctions), and every
resulting face is triangulated with a constrained Delaunay triangulation.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import shapely

from .dem import DEM
from .geo import (TEXTURE_TILES, lonlat_to_tilexy, meters_per_degree, texture_blocks_for_tile,
                  tilex_to_lon, tiley_to_lat)
from .water import WaterData

LAND, SEA, INLAND_WATER = 0, 1, 2
# All mesh vertices are snapped to this lattice, which is exactly what the DSF encoder can store,
# so encoding never moves a vertex (no collapsed or flipped slivers).
GRID = 2.0 ** -20


@dataclass
class Mesh:
    lat: int
    lon: int
    zoom: int
    vlon: np.ndarray
    vlat: np.ndarray
    velev: np.ndarray
    vn_east: np.ndarray
    vn_north: np.ndarray
    tris: np.ndarray          # (T, 3) vertex ids, clockwise seen from above
    kind: np.ndarray          # (T,) LAND / SEA / INLAND_WATER
    block: np.ndarray         # (T,) index into blocks for land triangles, -1 for water
    blocks: list              # [(bx, by), ...] texture blocks used by land triangles
    coast: np.ndarray         # (V,) bool: vertex on a land/water boundary

    @property
    def n_triangles(self) -> int:
        return len(self.tris)


def _breaks(lo: float, hi: float, step: float, fixed) -> np.ndarray:
    """Grid lines between lo and hi: all `fixed` lines plus evenly spaced ones about `step` apart."""
    pts = sorted({lo, hi, *[f for f in fixed if lo < f < hi]})
    out = []
    for a, b in zip(pts[:-1], pts[1:]):
        n = max(1, int(round((b - a) / step)))
        out.extend(a + (b - a) * k / n for k in range(n))
    out.append(hi)
    return np.array(out, dtype=np.float64)


def _mark_boundary_cells(lines, X: np.ndarray, Y: np.ndarray) -> np.ndarray:
    """Boolean (ny, nx) mask of cells whose (slightly expanded) rectangle touches `lines`."""
    nx, ny = len(X) - 1, len(Y) - 1
    mask = np.zeros((ny, nx), dtype=bool)
    eps = 1e-9
    stack = [(lines, 0, nx, 0, ny)]
    while stack:
        g, i0, i1, j0, j1 = stack.pop()
        if g is None or g.is_empty:
            continue
        if (i1 - i0) * (j1 - j0) <= 16:
            ii, jj = np.meshgrid(np.arange(i0, i1), np.arange(j0, j1))
            ii, jj = ii.ravel(), jj.ravel()
            boxes = shapely.box(X[ii] - eps, Y[jj] - eps, X[ii + 1] + eps, Y[jj + 1] + eps)
            hit = shapely.intersects(g, boxes)
            mask[jj[hit], ii[hit]] = True
            continue
        if (i1 - i0) >= (j1 - j0):
            im = (i0 + i1) // 2
            halves = [(i0, im, j0, j1), (im, i1, j0, j1)]
        else:
            jm = (j0 + j1) // 2
            halves = [(i0, i1, j0, jm), (i0, i1, jm, j1)]
        for a0, a1, b0, b1 in halves:
            sub = shapely.clip_by_rect(g, X[a0] - eps, Y[b0] - eps, X[a1] + eps, Y[b1] + eps)
            stack.append((sub, a0, a1, b0, b1))
    return mask


def _cell_index(v: np.ndarray, breaks: np.ndarray) -> np.ndarray:
    return np.clip(np.searchsorted(breaks, v, side="right") - 1, 0, len(breaks) - 2)


def build_mesh(lat: int, lon: int, dem: DEM, water: WaterData | None, zoom: int,
               spacing_m: float = 200.0, log=print) -> Mesh:
    m_lon, m_lat = meters_per_degree(lat + 0.5)

    # ---- grid lines: regular spacing + every texture boundary -----------------------------------
    blocks_all = texture_blocks_for_tile(lat, lon, zoom)
    bxs = sorted({b[0] for b in blocks_all})
    bys = sorted({b[1] for b in blocks_all})
    tex_x = [float(tilex_to_lon(bx * TEXTURE_TILES, zoom)) for bx in range(bxs[0], bxs[-1] + 2)]
    tex_y = [float(tiley_to_lat(by * TEXTURE_TILES, zoom)) for by in range(bys[0], bys[-1] + 2)]
    if water is not None and water.all.area >= 1.0 - 1e-9:
        # open ocean: nothing to texture, so a coarse water-only grid is enough
        spacing_m, tex_x, tex_y = max(spacing_m, 3000.0), [], []
    X = np.unique(np.round(_breaks(lon, lon + 1, spacing_m / m_lon, tex_x) / GRID) * GRID)
    Y = np.unique(np.round(_breaks(lat, lat + 1, spacing_m / m_lat, tex_y) / GRID) * GRID)
    nx, ny = len(X) - 1, len(Y) - 1
    log(f"Mesh grid {nx} x {ny} cells ({spacing_m:.0f} m spacing)")

    # ---- node elevations ------------------------------------------------------------------
    dem_res_m = m_lat / (dem.size - 1)
    smooth = dem.smoothed(max(0, int(round(spacing_m / dem_res_m / 3))))
    XX, YY = np.meshgrid(X, Y)
    Z = smooth.sample(XX, YY).astype(np.float64)

    W = water.all if (water is not None and not water.is_empty) else None
    sea = water.sea if (water is not None and not water.sea.is_empty) else None
    if sea is not None:
        shapely.prepare(sea)
        in_sea = shapely.contains_xy(sea, XX, YY)
        Z[in_sea] = 0.0
        Z[~in_sea] = np.maximum(Z[~in_sea], 0.0)    # bathymetry bleeding onto the shore
    elif water is None:
        Z = np.maximum(Z, 0.0)     # no water cut: don't show the sea floor (bathymetry) as land

    # ---- normals (east, north components of the unit surface normal) ------------------------------
    dz_dy, dz_dx = np.gradient(Z, Y * m_lat, X * m_lon)
    norm = np.sqrt(dz_dx ** 2 + dz_dy ** 2 + 1.0)
    NE, NN = -dz_dx / norm, -dz_dy / norm

    # ---- classify cells ------------------------------------------------------------------
    CX = (X[:-1] + X[1:]) / 2
    CY = (Y[:-1] + Y[1:]) / 2
    CXX, CYY = np.meshgrid(CX, CY)
    if W is not None:
        shapely.prepare(W)
        cell_water = shapely.contains_xy(W, CXX, CYY)
        cell_sea = shapely.contains_xy(sea, CXX, CYY) if sea is not None else np.zeros_like(cell_water)
        boundary = _mark_boundary_cells(W.boundary, X, Y)
    else:
        cell_water = np.zeros((ny, nx), dtype=bool)
        cell_sea = cell_water
        boundary = cell_water

    # ---- regular cells: two triangles each ----------------------------------------------------
    rj, ri = np.nonzero(~boundary)
    n00 = rj * (nx + 1) + ri
    n10 = n00 + 1
    n01 = n00 + (nx + 1)
    n11 = n01 + 1
    reg_tris = np.concatenate([np.stack([n00, n01, n11], 1), np.stack([n00, n11, n10], 1)])
    reg_kind_cell = np.where(cell_water[rj, ri], np.where(cell_sea[rj, ri], SEA, INLAND_WATER), LAND)
    reg_kind = np.concatenate([reg_kind_cell, reg_kind_cell]).astype(np.int8)

    vlon = XX.ravel()
    vlat = YY.ravel()
    velev = Z.ravel()
    vne = NE.ravel()
    vnn = NN.ravel()
    tri_list = [reg_tris]
    kind_list = [reg_kind]

    # ---- boundary cells: cut along the water outline -------------------------------------------
    if boundary.any():
        bj, bi = np.nonzero(boundary)
        log(f"Cutting {len(bj)} shoreline cells ...")
        hj = np.concatenate([bj, bj + 1]); hi = np.concatenate([bi, bi])
        h = np.unique(np.stack([hj, hi], 1), axis=0)
        vj = np.concatenate([bj, bj]); vi = np.concatenate([bi, bi + 1])
        v = np.unique(np.stack([vj, vi], 1), axis=0)
        hseg = np.stack([np.stack([X[h[:, 1]], Y[h[:, 0]]], 1), np.stack([X[h[:, 1] + 1], Y[h[:, 0]]], 1)], 1)
        vseg = np.stack([np.stack([X[v[:, 1]], Y[v[:, 0]]], 1), np.stack([X[v[:, 1]], Y[v[:, 0] + 1]], 1)], 1)
        edges = shapely.linestrings(np.concatenate([hseg, vseg]))
        shore = shapely.get_parts(W.boundary)
        linework = shapely.union_all(np.concatenate([edges, shore]), grid_size=GRID)
        faces = shapely.get_parts(shapely.polygonize(shapely.get_parts(linework)))
        faces = faces[shapely.area(faces) > 0]
        rp = shapely.get_coordinates(shapely.point_on_surface(faces))
        fi = _cell_index(rp[:, 0], X)
        fj = _cell_index(rp[:, 1], Y)
        keep = boundary[fj, fi]
        faces, rp = faces[keep], rp[keep]
        f_water = shapely.contains_xy(W, rp[:, 0], rp[:, 1])
        f_sea = shapely.contains_xy(sea, rp[:, 0], rp[:, 1]) if sea is not None else np.zeros(len(rp), bool)
        f_kind = np.where(f_water, np.where(f_sea, SEA, INLAND_WATER), LAND).astype(np.int8)

        tri_geoms = shapely.constrained_delaunay_triangles(faces)
        parts, owner = shapely.get_parts(tri_geoms, return_index=True)
        coords = shapely.get_coordinates(shapely.get_exterior_ring(parts)).reshape(len(parts), 4, 2)[:, :3, :]
        # signed area; make every triangle clockwise seen from above (negative area)
        area2 = ((coords[:, 1, 0] - coords[:, 0, 0]) * (coords[:, 2, 1] - coords[:, 0, 1]) -
                 (coords[:, 2, 0] - coords[:, 0, 0]) * (coords[:, 1, 1] - coords[:, 0, 1]))
        good = np.abs(area2) > 1e-18
        coords, owner, area2 = coords[good], owner[good], area2[good]
        ccw = area2 > 0
        coords[ccw] = coords[ccw][:, [0, 2, 1], :]
        pts = coords.reshape(-1, 2)

        # map points to grid nodes when they coincide, otherwise create new vertices
        ii = np.clip(np.searchsorted(X, pts[:, 0]), 0, nx)
        jj = np.clip(np.searchsorted(Y, pts[:, 1]), 0, ny)
        on_node = (X[ii] == pts[:, 0]) & (Y[jj] == pts[:, 1])
        ids = np.where(on_node, jj * (nx + 1) + ii, -1)
        extra = pts[~on_node]
        if len(extra):
            uniq, inv = np.unique(extra, axis=0, return_inverse=True)
            inv = inv.ravel()
            base = len(vlon)
            ids[~on_node] = base + inv
            # bilinear interpolation of node values inside the containing cell
            ci = _cell_index(uniq[:, 0], X)
            cj = _cell_index(uniq[:, 1], Y)
            fx = (uniq[:, 0] - X[ci]) / (X[ci + 1] - X[ci])
            fy = (uniq[:, 1] - Y[cj]) / (Y[cj + 1] - Y[cj])

            def bil(G):
                return ((G[cj, ci] * (1 - fx) + G[cj, ci + 1] * fx) * (1 - fy) +
                        (G[cj + 1, ci] * (1 - fx) + G[cj + 1, ci + 1] * fx) * fy)

            ne, nn = bil(NE), bil(NN)
            ln = np.sqrt(ne ** 2 + nn ** 2)
            scale = np.where(ln > 0.999, 0.999 / np.maximum(ln, 1e-12), 1.0)
            vlon = np.concatenate([vlon, uniq[:, 0]])
            vlat = np.concatenate([vlat, uniq[:, 1]])
            velev = np.concatenate([velev, bil(Z)])
            vne = np.concatenate([vne, ne * scale])
            vnn = np.concatenate([vnn, nn * scale])
        tri_list.append(ids.reshape(-1, 3))
        kind_list.append(f_kind[owner])

    tris = np.concatenate(tri_list).astype(np.int64)
    kind = np.concatenate(kind_list).astype(np.int8)

    # ---- texture block of each land triangle ---------------------------------------------------
    land = kind == LAND
    cxm = vlon[tris].mean(axis=1)
    cym = vlat[tris].mean(axis=1)
    tx, ty = lonlat_to_tilexy(cxm[land], cym[land], zoom)
    bx = np.floor(tx / TEXTURE_TILES).astype(np.int64)
    by = np.floor(ty / TEXTURE_TILES).astype(np.int64)
    key = by * (1 << 24) + bx
    ukeys, binv = np.unique(key, return_inverse=True)
    blocks = [(int(k % (1 << 24)), int(k // (1 << 24))) for k in ukeys]
    block = np.full(len(tris), -1, dtype=np.int64)
    block[land] = binv.ravel()

    # ---- coastline vertices (used by both land and water triangles) -------------------------------
    used_land = np.zeros(len(vlon), bool)
    used_water = np.zeros(len(vlon), bool)
    used_land[tris[land].ravel()] = True
    used_water[tris[~land].ravel()] = True

    return Mesh(lat, lon, zoom, vlon, vlat, velev, vne, vnn, tris, kind, block, blocks,
                used_land & used_water)


def mesh_patches(mesh: Mesh, block_terrain_index: dict):
    """Split a mesh into DSF patches (7 planes: lon, lat, elev, normal-east, normal-south, s/t or fetch/depth).

    block_terrain_index maps (bx, by) -> TERT index of that texture's .ter file.  Water uses TERT index 0.
    """
    from .dsf import Patch

    patches = []
    land = mesh.kind == LAND
    for b_i, (bx, by) in enumerate(mesh.blocks):
        sel = mesh.tris[mesh.block == b_i]
        if len(sel) == 0:
            continue
        vids, local = np.unique(sel.ravel(), return_inverse=True)
        lon_v, lat_v = mesh.vlon[vids], mesh.vlat[vids]
        tx, ty = lonlat_to_tilexy(lon_v, lat_v, mesh.zoom)
        s = np.clip(tx / TEXTURE_TILES - bx, 0.0, 1.0)
        t = np.clip(1.0 - (ty / TEXTURE_TILES - by), 0.0, 1.0)
        verts = np.stack([lon_v, lat_v, mesh.velev[vids], mesh.vn_east[vids], -mesh.vn_north[vids], s, t], 1)
        patches.append(Patch(block_terrain_index[(bx, by)], verts, local.reshape(-1, 3)))

    water_tris = mesh.tris[~land]
    if len(water_tris):
        sea_vertex = np.zeros(len(mesh.vlon), bool)
        sea_vertex[mesh.tris[mesh.kind == SEA].ravel()] = True
        vids, local = np.unique(water_tris.ravel(), return_inverse=True)
        n = len(vids)
        fetch = sea_vertex[vids].astype(float)
        depth = np.where(mesh.coast[vids], 0.0, 1.0)
        verts = np.stack([mesh.vlon[vids], mesh.vlat[vids], mesh.velev[vids], np.zeros(n), np.zeros(n),
                          fetch, depth], 1)
        patches.append(Patch(0, verts, local.reshape(-1, 3)))
    return patches
