"""DXT1 (BC1) DDS writer with a full mipmap chain, using Pillow's built-in BC1 encoder.

X-Plane uploads DDS data to the GPU as-is, so the first row stored in the file is the *bottom*
of the texture (t = 0).  Images are therefore flipped vertically before encoding, exactly like
X-Plane's own DDSTool does.
"""

from __future__ import annotations

import io
import os
import struct

from PIL import Image

DDSD_CAPS, DDSD_HEIGHT, DDSD_WIDTH, DDSD_PIXELFORMAT = 0x1, 0x2, 0x4, 0x1000
DDSD_MIPMAPCOUNT, DDSD_LINEARSIZE = 0x20000, 0x80000
DDPF_FOURCC = 0x4
DDSCAPS_COMPLEX, DDSCAPS_TEXTURE, DDSCAPS_MIPMAP = 0x8, 0x1000, 0x400000


def _bc1(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="DDS", pixel_format="DXT1")
    data = buf.getvalue()
    return data[128:]          # strip Pillow's 128-byte header (magic + DDS_HEADER)


def _bc1_size(w: int, h: int) -> int:
    return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * 8


def encode_dds(img: Image.Image, flip: bool = True) -> bytes:
    """Encode an RGB image as DXT1 with mipmaps down to 4x4 (smaller levels are padded blocks anyway)."""
    img = img.convert("RGB")
    if flip:
        img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    w, h = img.size
    levels = []
    cur = img
    while True:
        data = _bc1(cur)
        expected = _bc1_size(*cur.size)
        if len(data) != expected:
            raise RuntimeError(f"unexpected BC1 size {len(data)} != {expected}")
        levels.append(data)
        cw, ch = cur.size
        if cw <= 4 or ch <= 4:
            break
        cur = cur.reduce(2)
    header = struct.pack(
        "<4s7I44x",
        b"DDS ",
        124,
        DDSD_CAPS | DDSD_HEIGHT | DDSD_WIDTH | DDSD_PIXELFORMAT | DDSD_MIPMAPCOUNT | DDSD_LINEARSIZE,
        h, w, len(levels[0]), 0, len(levels),
    )
    header += struct.pack("<2I4s5I", 32, DDPF_FOURCC, b"DXT1", 0, 0, 0, 0, 0)
    header += struct.pack("<5I", DDSCAPS_COMPLEX | DDSCAPS_TEXTURE | DDSCAPS_MIPMAP, 0, 0, 0, 0)
    assert len(header) == 128
    return header + b"".join(levels)


def write_dds(img: Image.Image, path: str, flip: bool = True) -> None:
    data = encode_dds(img, flip=flip)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
