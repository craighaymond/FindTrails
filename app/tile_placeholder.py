"""Parent-tile placeholder: precise quadtree crop/scale, stdlib only.

When a requested tile is not cached and upstream is slow, the map
otherwise shows a gray/black hole. If a cached ancestor tile (parent
z-1 or grandparent z-2) exists locally, the exact quadtree sub-region
covering the requested tile is cropped and scaled up to 256x256:
child (z,x,y) covers parent pixels
[(x%2)*128:(x%2+1)*128] x [(y%2)*128:(y%2+1)*128], grandparent
pixels [(x%4)*64:(x%4+1)*64] x [(y%4)*64:(y%4+1)*64]. Nearest
neighbour scaling keeps the pixel mapping exact and testable.

Only already-cached tiles are used -- no prefetch, and non-cacheable
sources (Esri/RainViewer) never reach here. PNG only (all cacheable
sources serve PNG); anything undecodable returns None and the caller
falls back to waiting for upstream. No Pillow dependency: a minimal
PNG decoder (8/16-bit, gray/RGB/palette/alpha, non-interlaced) plus
an RGBA encoder, both on zlib/struct from the stdlib.
"""
from __future__ import annotations

import struct
import zlib

TILE_PX = 256


def _decode_png(data: bytes):
    """Return (width, height, rgba_bytes) or None if unsupported."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = None
    palette = trns = None
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            (width, height, bit_depth, color_type, _comp, _filt,
             interlace) = struct.unpack(">IIBBBBB", chunk[:13])
        elif kind == b"PLTE":
            palette = chunk
        elif kind == b"tRNS":
            trns = chunk
        elif kind == b"IDAT":
            idat.extend(chunk)
        elif kind == b"IEND":
            break
    if not width or interlace or bit_depth not in (8, 16):
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    bpp = channels * (bit_depth // 8)  # bytes per pixel
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        return None
    # Unfilter scanlines.
    out = bytearray(height * stride)
    prev = bytearray(stride)
    p = 0
    for row in range(height):
        ftype = raw[p]
        line = bytearray(raw[p + 1:p + 1 + stride])
        p += stride + 1
        if ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        elif ftype != 0:
            return None
        out[row * stride:(row + 1) * stride] = line
        prev = line
    if color_type == 6 and bit_depth == 8:
        return width, height, bytes(out)  # already RGBA8
    # Convert to RGBA8.
    step = bit_depth // 8  # sample stride; 16-bit keeps the high byte
    rgba = bytearray(width * height * 4)
    for i in range(width * height):
        src = i * bpp
        dst = i * 4
        if color_type == 6:
            rgba[dst] = out[src]
            rgba[dst + 1] = out[src + step]
            rgba[dst + 2] = out[src + 2 * step]
            rgba[dst + 3] = out[src + 3 * step]
        elif color_type == 2:
            rgba[dst] = out[src]
            rgba[dst + 1] = out[src + step]
            rgba[dst + 2] = out[src + 2 * step]
            rgba[dst + 3] = 255
        elif color_type == 4:
            rgba[dst] = rgba[dst + 1] = rgba[dst + 2] = out[src]
            rgba[dst + 3] = out[src + step]
        elif color_type == 0:
            rgba[dst] = rgba[dst + 1] = rgba[dst + 2] = out[src]
            rgba[dst + 3] = 255
        else:  # palette
            idx = out[src]
            if palette is None or idx * 3 + 2 >= len(palette):
                return None
            rgba[dst] = palette[idx * 3]
            rgba[dst + 1] = palette[idx * 3 + 1]
            rgba[dst + 2] = palette[idx * 3 + 2]
            rgba[dst + 3] = trns[idx] if trns and idx < len(trns) else 255
    return width, height, bytes(rgba)


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))
    raw = bytearray()
    stride = width * 4
    for row in range(height):
        raw.append(0)
        raw.extend(rgba[row * stride:(row + 1) * stride])
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def ancestor_crop(ancestor_png: bytes, levels_up: int,
                  x: int, y: int) -> bytes | None:
    """Crop the exact quadtree region of an ancestor tile covering
    child (x, y) `levels_up` zooms below it, scaled to 256x256 PNG."""
    decoded = _decode_png(ancestor_png)
    if decoded is None:
        return None
    width, height, rgba = decoded
    if width != TILE_PX or height != TILE_PX:
        return None
    factor = 1 << levels_up
    region = TILE_PX // factor
    x0 = (x % factor) * region
    y0 = (y % factor) * region
    rows = []
    for src_row in range(y0, y0 + region):
        base = (src_row * TILE_PX + x0) * 4
        segment = rgba[base:base + region * 4]
        expanded = b"".join(
            segment[i:i + 4] * factor for i in range(0, len(segment), 4))
        rows.extend([expanded] * factor)
    return encode_png_rgba(TILE_PX, TILE_PX, b"".join(rows))
