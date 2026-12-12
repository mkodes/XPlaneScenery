"""Reading and writing X-Plane binary DSF files.

Implements the parts of the DSF format (https://developer.x-plane.com/article/dsf-file-format-specification/)
needed for orthophoto base meshes:

* writing: properties, terrain definitions, 16-bit point pools, terrain patches (triangles,
  same-pool and cross-pool), optional raster layers copied from another DSF, MD5 footer;
* reading: any DSF (also 7z-compressed ones from X-Plane's global scenery), with pool decoding and a
  command-stream parser that knows the size of every command, so command streams can be filtered.

Pool layout used by the writer
------------------------------
Every pool covers one 1/32 degree cell of the tile.  Longitude and latitude are stored with a quantum
of exactly 2^-20 degree (~0.1 m) and float32-exact offsets, so a vertex shared by triangles that live
in different pools (texture seams, coastlines) decodes to bit-identical coordinates and the mesh has
no cracks.  Elevation uses one scale/offset for the whole tile for the same reason.
"""

from __future__ import annotations

import hashlib
import io
import struct
from dataclasses import dataclass, field

import numpy as np

COOKIE = b"XPLNEDSF"
MAX_POOL_POINTS = 65535          # indices are uint16; keep one spare
CELLS_PER_DEGREE = 32            # pool cell size = 1/32 degree
COORD_QUANTUM_EXP = 20           # lon/lat quantum = 2^-20 degree
TRIS_PER_CMD = 85                # 255 indices / 3

# command ids
CMD_POOL_SELECT = 1
CMD_SET_DEFINITION_16 = 4
CMD_TERRAIN_PATCH_FLAGS_LOD = 18
CMD_PATCH_TRIANGLE = 23
CMD_PATCH_TRIANGLE_XPOOL = 24

PATCH_COMMANDS = {16, 17, 18, 23, 24, 25, 26, 27, 28, 29, 30, 31}


def _atom_id(code: str) -> bytes:
    # Atom ids are little-endian 32-bit ints of the 4 ASCII chars, so on disk they read reversed.
    return code.encode("ascii")[::-1]


def _atom(code: str, payload: bytes) -> bytes:
    return _atom_id(code) + struct.pack("<I", len(payload) + 8) + payload


def _string_table(strings) -> bytes:
    return b"".join(s.encode("utf-8") + b"\0" for s in strings)


# --------------------------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------------------------

@dataclass
class Patch:
    """A group of triangles that share one terrain definition.

    verts: (N, P) float array.  Planes are lon, lat, elevation, normal-east, normal-south, then
           any extra planes (texture s/t for orthophoto terrain, fetch/depth for water).
    tris:  (T, 3) int array of indices into verts, clockwise when seen from above.
    """
    terrain: int
    verts: np.ndarray
    tris: np.ndarray
    flags: int = 1                    # 1 = physical (base mesh), 2 = overlay
    near_lod: float = 0.0
    far_lod: float = -1.0


@dataclass
class RasterAtoms:
    """Raw raster layer data (DEMN names + DEMS atom payload) copied from another DSF."""
    names: list[str]
    dems_payload: bytes


@dataclass
class _Pool:
    cell: tuple[int, int]
    rows: list = field(default_factory=list)   # list of (n, planes) uint16 arrays
    count: int = 0


def encode_mesh_dsf(lat: int, lon: int, terrain_defs: list[str], patches: list[Patch],
                    properties: list[tuple[str, str]] | None = None,
                    raster: RasterAtoms | None = None) -> bytes:
    """Build a complete base-mesh DSF file in memory."""
    if not patches:
        raise ValueError("no terrain patches to write")
    planes = patches[0].verts.shape[1]
    for p in patches:
        if p.verts.shape[1] != planes:
            raise ValueError("all patches must use the same number of planes")

    # ---- plane scaling -------------------------------------------------------------------
    q = 2.0 ** -COORD_QUANTUM_EXP
    cell = 1.0 / CELLS_PER_DEGREE
    elev_all = np.concatenate([p.verts[:, 2] for p in patches])
    e_min = float(np.floor(elev_all.min())) - 1.0
    e_range = float(np.ceil(elev_all.max() - e_min)) + 1.0
    e_range = float(np.float32(e_range))
    # (multiplier, offset) for planes 2..; lon/lat get per-pool offsets.
    fixed_scal = [(e_range, e_min), (2.0, -1.0), (2.0, -1.0)] + [(1.0, 0.0)] * (planes - 5)

    pools: list[_Pool] = []
    open_pool_for_cell: dict[tuple[int, int], int] = {}

    def quantize_fixed(v: np.ndarray) -> np.ndarray:
        out = np.empty((v.shape[0], planes - 2), dtype=np.uint16)
        for k, (mult, off) in enumerate(fixed_scal):
            vals = np.clip(np.rint((v[:, 2 + k] - off) / mult * 65535.0), 0, 65535)
            out[:, k] = vals.astype(np.uint16)
        return out

    # ---- assign patch vertices to pools ------------------------------------------------------
    patch_refs = []   # per patch: (pool_id array, index array) per vertex
    for p in patches:
        v = p.verts
        cx = np.clip(np.floor((v[:, 0] - lon) * CELLS_PER_DEGREE).astype(np.int64), 0, CELLS_PER_DEGREE - 1)
        cy = np.clip(np.floor((v[:, 1] - lat) * CELLS_PER_DEGREE).astype(np.int64), 0, CELLS_PER_DEGREE - 1)
        lon_off = lon + cx * cell
        lat_off = lat + cy * cell
        qlon = np.rint((v[:, 0] - lon_off) / q)
        qlat = np.rint((v[:, 1] - lat_off) / q)
        if qlon.min() < 0 or qlat.min() < 0 or qlon.max() > 65535 or qlat.max() > 65535:
            raise ValueError("vertex outside of its pool cell (is it outside the tile?)")
        rows = np.empty((v.shape[0], planes), dtype=np.uint16)
        rows[:, 0] = qlon.astype(np.uint16)
        rows[:, 1] = qlat.astype(np.uint16)
        rows[:, 2:] = quantize_fixed(v)

        pool_of = np.empty(v.shape[0], dtype=np.int64)
        idx_of = np.empty(v.shape[0], dtype=np.int64)
        cell_key = cy * CELLS_PER_DEGREE + cx
        order = np.argsort(cell_key, kind="stable")
        keys_sorted = cell_key[order]
        uniq, starts = np.unique(keys_sorted, return_index=True)
        ends = list(starts[1:]) + [len(order)]
        for key, s, e in zip(uniq, starts, ends):
            sel = order[s:e]
            ccell = (int(key % CELLS_PER_DEGREE), int(key // CELLS_PER_DEGREE))
            pos = 0
            while pos < len(sel):
                pid = open_pool_for_cell.get(ccell)
                if pid is None or pools[pid].count >= MAX_POOL_POINTS:
                    pools.append(_Pool(ccell))
                    pid = len(pools) - 1
                    open_pool_for_cell[ccell] = pid
                pool = pools[pid]
                take = min(MAX_POOL_POINTS - pool.count, len(sel) - pos)
                chunk = sel[pos:pos + take]
                pool_of[chunk] = pid
                idx_of[chunk] = np.arange(pool.count, pool.count + take)
                pool.rows.append(rows[chunk])
                pool.count += take
                pos += take
        patch_refs.append((pool_of, idx_of))

    # ---- commands -------------------------------------------------------------------------
    cmds = bytearray()
    current_def = None
    for p, (pool_of, idx_of) in zip(patches, patch_refs):
        if len(p.tris) == 0:
            continue
        if current_def != p.terrain:
            cmds += struct.pack("<BH", CMD_SET_DEFINITION_16, p.terrain)
            current_def = p.terrain
        tp = pool_of[p.tris]                     # (T,3) pool ids
        ti = idx_of[p.tris]                      # (T,3) indices
        same = (tp[:, 0] == tp[:, 1]) & (tp[:, 1] == tp[:, 2])
        patch_hdr = struct.pack("<BBff", CMD_TERRAIN_PATCH_FLAGS_LOD, p.flags, p.near_lod, p.far_lod)

        if same.any():
            sp = tp[same, 0]
            si = ti[same]
            order = np.argsort(sp, kind="stable")
            sp = sp[order]
            si = si[order].astype("<u2")
            uniq, starts = np.unique(sp, return_index=True)
            ends = list(starts[1:]) + [len(sp)]
            for pid, s, e in zip(uniq, starts, ends):
                cmds += struct.pack("<BH", CMD_POOL_SELECT, int(pid))
                cmds += patch_hdr
                block = si[s:e]
                for c in range(0, len(block), TRIS_PER_CMD):
                    part = block[c:c + TRIS_PER_CMD]
                    cmds += struct.pack("<BB", CMD_PATCH_TRIANGLE, part.size)
                    cmds += part.tobytes()
        if (~same).any():
            xp = tp[~same]
            xi = ti[~same]
            pairs = np.empty((xp.shape[0], 3, 2), dtype="<u2")
            pairs[:, :, 0] = xp
            pairs[:, :, 1] = xi
            cmds += patch_hdr
            for c in range(0, len(pairs), TRIS_PER_CMD):
                part = pairs[c:c + TRIS_PER_CMD]
                cmds += struct.pack("<BB", CMD_PATCH_TRIANGLE_XPOOL, part.shape[0] * 3)
                cmds += part.tobytes()

    # ---- atoms --------------------------------------------------------------------------
    props = [("sim/west", str(lon)), ("sim/east", str(lon + 1)),
             ("sim/south", str(lat)), ("sim/north", str(lat + 1)),
             ("sim/planet", "earth")]
    props += list(properties or [])
    head = _atom("HEAD", _atom("PROP", _string_table([s for kv in props for s in kv])))

    defn = _atom("DEFN",
                 _atom("TERT", _string_table(terrain_defs)) +
                 _atom("OBJT", b"") + _atom("POLY", b"") + _atom("NETW", b"") +
                 _atom("DEMN", _string_table(raster.names) if raster else b""))

    geod_parts = []
    scal_parts = []
    for pool in pools:
        data = np.concatenate(pool.rows, axis=0)
        body = bytearray(struct.pack("<IB", data.shape[0], planes))
        for k in range(planes):
            body += b"\x00"                                  # raw encoding
            body += np.ascontiguousarray(data[:, k]).astype("<u2").tobytes()
        geod_parts.append(_atom("POOL", bytes(body)))
        cx, cy = pool.cell
        scal = [(65535.0 * q, lon + cx * cell), (65535.0 * q, lat + cy * cell)] + fixed_scal
        scal_parts.append(_atom("SCAL", struct.pack(f"<{2 * planes}f", *[x for pair in scal for x in pair])))
    geod = _atom("GEOD", b"".join(geod_parts) + b"".join(scal_parts))

    dems = _atom("DEMS", raster.dems_payload) if raster else b""
    body = COOKIE + struct.pack("<I", 1) + head + defn + geod + dems + _atom("CMDS", bytes(cmds))
    return body + hashlib.md5(body).digest()


# --------------------------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------------------------

CONTAINERS = {"HEAD", "DEFN", "GEOD", "DEMS"}


@dataclass
class Atom:
    code: str
    payload: bytes
    children: list["Atom"] | None = None

    def child(self, code):
        for a in self.children or []:
            if a.code == code:
                return a
        return None

    def all(self, code):
        return [a for a in (self.children or []) if a.code == code]


@dataclass
class DSF:
    version: int
    atoms: list[Atom]
    md5_ok: bool

    def atom(self, code):
        for a in self.atoms:
            if a.code == code:
                return a
        return None

    @property
    def properties(self) -> list[tuple[str, str]]:
        head = self.atom("HEAD")
        prop = head.child("PROP") if head else None
        strings = parse_string_table(prop.payload) if prop else []
        return list(zip(strings[0::2], strings[1::2]))

    def definitions(self, code: str) -> list[str]:
        defn = self.atom("DEFN")
        a = defn.child(code) if defn else None
        return parse_string_table(a.payload) if a else []


def _parse_atoms(data: bytes, start: int, end: int) -> list[Atom]:
    atoms = []
    pos = start
    while pos + 8 <= end:
        code = data[pos:pos + 4][::-1].decode("ascii", errors="replace")
        length = struct.unpack_from("<I", data, pos + 4)[0]
        if length < 8 or pos + length > end:
            raise ValueError(f"corrupt atom {code!r} at offset {pos}")
        payload = data[pos + 8:pos + length]
        atom = Atom(code, payload)
        if code in CONTAINERS:
            atom.children = _parse_atoms(data, pos + 8, pos + length)
        atoms.append(atom)
        pos += length
    return atoms


def load_dsf_bytes(path) -> bytes:
    """Return the raw DSF bytes of a file, transparently extracting 7z-compressed DSFs."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        try:
            import py7zr
        except ImportError as exc:
            raise RuntimeError("This DSF is 7z-compressed; install the 'py7zr' package to read it.") from exc
        with py7zr.SevenZipFile(io.BytesIO(data), mode="r") as z:
            names = z.getnames()
            out = _7z_read_all(z)
            data = out[names[0]]
    return data


def _7z_read_all(z) -> dict:
    """Read every member of a py7zr archive into memory (API differs between py7zr versions)."""
    if hasattr(z, "readall"):
        return {k: v.read() for k, v in z.readall().items()}
    import tempfile
    import os
    with tempfile.TemporaryDirectory() as tmp:
        z.extractall(path=tmp)
        res = {}
        for name in z.getnames():
            p = os.path.join(tmp, name)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    res[name] = f.read()
        return res


def parse_dsf(data: bytes) -> DSF:
    if data[:8] != COOKIE:
        raise ValueError("not a DSF file")
    version = struct.unpack_from("<I", data, 8)[0]
    md5_ok = hashlib.md5(data[:-16]).digest() == data[-16:]
    return DSF(version, _parse_atoms(data, 12, len(data) - 16), md5_ok)


def read_dsf(path) -> DSF:
    return parse_dsf(load_dsf_bytes(path))


def parse_string_table(payload: bytes) -> list[str]:
    if not payload:
        return []
    parts = payload.split(b"\0")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    return [p.decode("utf-8", errors="replace") for p in parts]


def _decode_plane(data: bytes, pos: int, count: int, enc: int, dtype) -> tuple[np.ndarray, int]:
    size = np.dtype(dtype).itemsize
    if enc in (0, 1):
        arr = np.frombuffer(data, dtype=dtype, count=count, offset=pos).copy()
        pos += count * size
    elif enc in (2, 3):
        out = np.empty(count, dtype=dtype)
        n = 0
        while n < count:
            code = data[pos]
            pos += 1
            run = code & 0x7F
            if code & 0x80:
                val = np.frombuffer(data, dtype=dtype, count=1, offset=pos)[0]
                pos += size
                out[n:n + run] = val
            else:
                out[n:n + run] = np.frombuffer(data, dtype=dtype, count=run, offset=pos)
                pos += run * size
            n += run
        arr = out
    else:
        raise ValueError(f"unknown pool encoding {enc}")
    if enc in (1, 3):
        arr = np.cumsum(arr, dtype=np.uint64).astype(dtype)   # wraps like the C implementation
    return arr, pos


def decode_pools(dsf: DSF, bits: int = 16) -> list[np.ndarray]:
    """Decode all 16-bit (or 32-bit) point pools into float64 arrays of shape (N, planes)."""
    geod = dsf.atom("GEOD")
    if geod is None:
        return []
    pool_code, scal_code, dtype = ("POOL", "SCAL", "<u2") if bits == 16 else ("PO32", "SC32", "<u4")
    maxv = 65535.0 if bits == 16 else 4294967295.0
    pools = geod.all(pool_code)
    scals = geod.all(scal_code)
    out = []
    for pool, scal in zip(pools, scals):
        data = pool.payload
        count, planes = struct.unpack_from("<IB", data, 0)
        pos = 5
        cols = []
        for _ in range(planes):
            enc = data[pos]
            pos += 1
            arr, pos = _decode_plane(data, pos, count, enc, dtype)
            cols.append(arr)
        raw = np.stack(cols, axis=1).astype(np.float64) if cols else np.zeros((count, 0))
        sc = struct.unpack(f"<{2 * planes}f", scal.payload[:8 * planes])
        for k in range(planes):
            mult, off = sc[2 * k], sc[2 * k + 1]
            if mult != 0.0:
                raw[:, k] = raw[:, k] / maxv * mult + off
        out.append(raw)
    return out


def command_length(data: bytes, pos: int) -> int:
    """Total length in bytes (including the id byte) of the command starting at data[pos]."""
    c = data[pos]
    p = pos + 1
    fixed = {1: 2, 2: 4, 3: 1, 4: 2, 5: 4, 6: 1, 7: 2, 8: 4, 10: 4, 13: 6, 16: 0, 17: 1, 18: 9,
             25: 4, 28: 4, 31: 4}
    if c in fixed:
        return 1 + fixed[c]
    if c in (9, 23, 26, 29):
        return 2 + 2 * data[p]
    if c in (11, 24, 27, 30):
        return 2 + 4 * data[p]
    if c == 12:
        return 1 + 2 + 1 + 2 * data[p + 2]
    if c == 14:
        n_wind = data[p + 2]
        q = p + 3
        for _ in range(n_wind):
            q += 1 + 2 * data[q]
        return q - pos
    if c == 15:
        # uint8 = number of windings, followed by windings + 1 boundary indices. The written spec
        # says "N indices", but X-Plane's own reader (xptools DSFLib.cpp) reads count + 1.
        return 1 + 2 + 1 + 2 * (data[p + 2] + 1)
    if c == 32:
        return 2 + data[p]
    if c == 33:
        return 3 + struct.unpack_from("<H", data, p)[0]
    if c == 34:
        return 5 + struct.unpack_from("<I", data, p)[0]
    raise ValueError(f"unknown DSF command {c} at offset {pos}")


def iter_commands(cmds: bytes):
    """Yield (command_id, start, end) for every command in a CMDS payload."""
    pos = 0
    n = len(cmds)
    while pos < n:
        length = command_length(cmds, pos)
        if pos + length > n:
            raise ValueError(f"DSF command {cmds[pos]} at offset {pos} runs past the end of the data")
        yield cmds[pos], pos, pos + length
        pos += length


def check_commands(dsf: DSF):
    """Walk all commands and check that pool and definition indices exist. A reader that lost
    its place in the byte stream fails here instead of writing a broken file."""
    geod = dsf.atom("GEOD")
    n_pools = max(len(geod.all("POOL")), len(geod.all("PO32"))) if geod else 0
    n_defs = max(len(dsf.definitions(k)) for k in ("TERT", "OBJT", "POLY", "NETW"))
    cmds = dsf.atom("CMDS").payload
    for c, s, e in iter_commands(cmds):
        if c == 1:
            idx = struct.unpack_from("<H", cmds, s + 1)[0]
            limit = n_pools
        elif c in (3, 4, 5):
            idx = int.from_bytes(cmds[s + 1:e], "little")
            limit = n_defs
        else:
            continue
        if idx >= limit:
            raise ValueError(f"DSF command {c} at offset {s} refers to item {idx} of {limit}")


def extract_patches(dsf: DSF):
    """Decode all terrain patches of a DSF: returns list of (terrain_index, flags, verts (T*3, planes))."""
    pools = decode_pools(dsf)
    cmds = dsf.atom("CMDS").payload
    result = []
    cur_pool = 0
    cur_def = 0
    flags = 1
    current = None
    for c, s, e in iter_commands(cmds):
        if c == 1:
            cur_pool = struct.unpack_from("<H", cmds, s + 1)[0]
        elif c == 3:
            cur_def = cmds[s + 1]
        elif c == 4:
            cur_def = struct.unpack_from("<H", cmds, s + 1)[0]
        elif c == 5:
            cur_def = struct.unpack_from("<I", cmds, s + 1)[0]
        elif c in (16, 17, 18):
            if c in (17, 18):
                flags = cmds[s + 1]
            current = [cur_def, flags, []]
            result.append(current)
        elif c == 23:
            n = cmds[s + 1]
            idx = np.frombuffer(cmds, dtype="<u2", count=n, offset=s + 2)
            current[2].append(pools[cur_pool][idx])
        elif c == 24:
            n = cmds[s + 1]
            pairs = np.frombuffer(cmds, dtype="<u2", count=2 * n, offset=s + 2).reshape(-1, 2)
            current[2].append(np.stack([pools[pp][ii] for pp, ii in pairs]))
        elif c == 25:
            a, b = struct.unpack_from("<HH", cmds, s + 1)
            current[2].append(pools[cur_pool][a:b])
    return [(d, f, np.concatenate(v) if v else np.zeros((0, 2))) for d, f, v in result]


def make_overlay_dsf(data: bytes, creation_agent: str = "XP Scenery Builder") -> bytes:
    """Turn a base-mesh DSF (e.g. from X-Plane's global scenery) into an overlay-only DSF.

    Keeps objects, roads, forests and other polygons, drops the terrain mesh and raster layers,
    and marks the file with sim/overlay = 1 (this is what Ortho4XP's 'overlays' step produces).
    """
    src = parse_dsf(data)
    check_commands(src)
    props = [(k, v) for k, v in src.properties if k not in ("sim/overlay", "sim/creation_agent")]
    props += [("sim/overlay", "1"), ("sim/creation_agent", creation_agent)]
    out = bytearray(COOKIE + struct.pack("<I", 1))
    for atom in src.atoms:
        if atom.code == "HEAD":
            out += _atom("HEAD", _atom("PROP", _string_table([s for kv in props for s in kv])))
        elif atom.code == "DEFN":
            parts = b""
            for ch in atom.children:
                if ch.code in ("TERT", "DEMN"):
                    parts += _atom(ch.code, b"")
                else:
                    parts += _atom(ch.code, ch.payload)
            out += _atom("DEFN", parts)
        elif atom.code == "GEOD":
            out += _atom("GEOD", atom.payload)
        elif atom.code == "DEMS":
            continue
        elif atom.code == "CMDS":
            cmds = atom.payload
            kept = bytearray()
            for c, s, e in iter_commands(cmds):
                if c not in PATCH_COMMANDS:
                    kept += cmds[s:e]
            out += _atom("CMDS", bytes(kept))
        else:
            out += _atom(atom.code, atom.payload)
    out += hashlib.md5(out).digest()
    return bytes(out)


def raster_atoms_from(data: bytes) -> RasterAtoms | None:
    """Copy the raster layers (elevation, bathymetry, sound, seasons...) out of a DSF, if it has any."""
    src = parse_dsf(data)
    dems = src.atom("DEMS")
    names = src.definitions("DEMN")
    if dems is None or not names:
        return None
    return RasterAtoms(names, dems.payload)
