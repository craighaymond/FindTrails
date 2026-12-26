"""Generate Windows (.ico) and macOS (.icns) app icons from the FindTrails compass SVG design.

Uses only Python stdlib + numpy (already in requirements.txt) so icons can be
reproduced identically on Windows, macOS, or Linux without external image tools.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import numpy as np

PACKAGING_DIR = Path(__file__).resolve().parent


def _hex_rgb(code: str) -> tuple[float, float, float]:
    h = code.lstrip("#")
    return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)


def _over(dst_rgb: np.ndarray, dst_a: np.ndarray, rgb: tuple[float, float, float], cov: np.ndarray) -> None:
    """Premultiplied source-over compositing in-place."""
    a = np.clip(cov, 0.0, 1.0)
    inv = 1.0 - a
    dst_rgb[..., 0] = rgb[0] * a + dst_rgb[..., 0] * inv
    dst_rgb[..., 1] = rgb[1] * a + dst_rgb[..., 1] * inv
    dst_rgb[..., 2] = rgb[2] * a + dst_rgb[..., 2] * inv
    dst_a[:] = a + dst_a * inv


def _sd_circle(x: np.ndarray, y: np.ndarray, cx: float, cy: float, r: float) -> np.ndarray:
    return np.hypot(x - cx, y - cy) - r


def _sd_ring(x: np.ndarray, y: np.ndarray, cx: float, cy: float, r: float, stroke_w: float) -> np.ndarray:
    return np.abs(np.hypot(x - cx, y - cy) - r) - (stroke_w * 0.5)


def _sd_capsule(
    x: np.ndarray,
    y: np.ndarray,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    stroke_w: float,
) -> np.ndarray:
    pax = x - ax
    pay = y - ay
    bax = bx - ax
    bay = by - ay
    h = np.clip((pax * bax + pay * bay) / (bax * bax + bay * bay), 0.0, 1.0)
    return np.hypot(pax - bax * h, pay - bay * h) - (stroke_w * 0.5)


def _sd_triangle(
    x: np.ndarray,
    y: np.ndarray,
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
) -> np.ndarray:
    pts = [p0, p1, p2]
    # Ensure consistent winding via signed area
    area2 = (p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1])
    sgn = 1.0 if area2 >= 0 else -1.0

    min_d2 = np.full_like(x, np.inf)
    inside = np.ones_like(x, dtype=bool)
    for i in range(3):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % 3]
        ex, ey = bx - ax, by - ay
        wx, wy = x - ax, y - ay
        t = np.clip((wx * ex + wy * ey) / (ex * ex + ey * ey), 0.0, 1.0)
        dx = wx - ex * t
        dy = wy - ey * t
        min_d2 = np.minimum(min_d2, dx * dx + dy * dy)
        cross = (ex * wy - ey * wx) * sgn
        inside &= cross >= 0.0
    dist = np.sqrt(min_d2)
    return np.where(inside, -dist, dist)


def render_compass_rgba(size: int, padding_ratio: float = 0.0) -> np.ndarray:
    """Render app/static/favicon.svg geometry to a (size, size, 4) uint8 RGBA array."""
    ss = 4 if size <= 128 else 2
    n = size * ss
    # Map pixel centers into SVG 0..64 coordinate space with optional outer padding.
    span = 64.0 / (1.0 - 2.0 * padding_ratio)
    origin = 32.0 - span * 0.5
    coords = origin + (np.arange(n, dtype=np.float32) + 0.5) * (span / n)
    x, y = np.meshgrid(coords, coords)
    aa = (span / n) * 0.75

    def cov(sd: np.ndarray) -> np.ndarray:
        return np.clip(0.5 - sd / (2.0 * aa), 0.0, 1.0)

    rgb = np.zeros((n, n, 3), dtype=np.float32)
    alpha = np.zeros((n, n), dtype=np.float32)

    # 1. Outer dial fill + sky-blue stroke ring
    _over(rgb, alpha, _hex_rgb("#0b1116"), cov(_sd_circle(x, y, 32.0, 32.0, 29.0)))
    _over(rgb, alpha, _hex_rgb("#38bdf8"), cov(_sd_ring(x, y, 32.0, 32.0, 29.0, 4.0)))

    # 2. Inner ring
    _over(rgb, alpha, _hex_rgb("#1e293b"), cov(_sd_ring(x, y, 32.0, 32.0, 22.0, 2.0)))

    # 3. Cardinal ticks (round caps)
    _over(rgb, alpha, _hex_rgb("#7dd3fc"), cov(_sd_capsule(x, y, 32.0, 6.0, 32.0, 12.0, 2.5)))
    _over(rgb, alpha, _hex_rgb("#475569"), cov(_sd_capsule(x, y, 32.0, 52.0, 32.0, 58.0, 2.5)))
    _over(rgb, alpha, _hex_rgb("#475569"), cov(_sd_capsule(x, y, 6.0, 32.0, 12.0, 32.0, 2.5)))
    _over(rgb, alpha, _hex_rgb("#475569"), cov(_sd_capsule(x, y, 52.0, 32.0, 58.0, 32.0, 2.5)))

    # 4. Bold GPS compass needle
    _over(rgb, alpha, _hex_rgb("#ff6b2b"), cov(_sd_triangle(x, y, (46.0, 18.0), (35.0, 35.0), (29.0, 29.0))))
    _over(rgb, alpha, _hex_rgb("#cbd5e1"), cov(_sd_triangle(x, y, (18.0, 46.0), (29.0, 29.0), (35.0, 35.0))))

    # 5. Center pivot fill + white ring
    _over(rgb, alpha, _hex_rgb("#0b1116"), cov(_sd_circle(x, y, 32.0, 32.0, 4.0)))
    _over(rgb, alpha, _hex_rgb("#ffffff"), cov(_sd_ring(x, y, 32.0, 32.0, 4.0, 2.0)))

    # Downsample premultiplied buffer by ss x ss
    rgb_ds = rgb.reshape(size, ss, size, ss, 3).mean(axis=(1, 3))
    a_ds = alpha.reshape(size, ss, size, ss).mean(axis=(1, 3))

    # Un-premultiply for standard straight-alpha PNG/ICO output
    out = np.zeros((size, size, 4), dtype=np.uint8)
    nz = a_ds > 1e-6
    straight = np.zeros_like(rgb_ds)
    straight[nz] = np.clip(rgb_ds[nz] / a_ds[nz, None], 0.0, 1.0)
    out[..., :3] = np.rint(straight * 255.0).astype(np.uint8)
    out[..., 3] = np.rint(np.clip(a_ds, 0.0, 1.0) * 255.0).astype(np.uint8)
    return out


def encode_png(rgba: np.ndarray) -> bytes:
    """Encode an (H, W, 4) uint8 RGBA array as a standard PNG byte string."""
    h, w, _ = rgba.shape

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + rgba[row].tobytes() for row in range(h))
    idat = zlib.compress(raw_rows, level=9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _encode_ico_dib(rgba: np.ndarray) -> bytes:
    """Encode an (H, W, 4) uint8 RGBA array as a 32-bit BGRA BMP+AND mask for .ico."""
    h, w, _ = rgba.shape
    # BITMAPINFOHEADER (40 bytes): biHeight = 2 * h (XOR + AND masks)
    header = struct.pack(
        "<IIIHHIIIIII",
        40,      # biSize
        w,       # biWidth
        h * 2,   # biHeight
        1,       # biPlanes
        32,      # biBitCount
        0,       # biCompression (BI_RGB)
        w * h * 4,
        0, 0, 0, 0,
    )
    # Bottom-up BGRA pixels
    bgra = rgba[::-1, :, [2, 1, 0, 3]].tobytes()
    # 1-bit AND mask (bottom-up, rows padded to 4-byte boundaries)
    row_stride = ((w + 31) // 32) * 4
    and_mask = bytearray(row_stride * h)
    flipped_a = rgba[::-1, :, 3]
    for y in range(h):
        row_off = y * row_stride
        for x in range(w):
            if flipped_a[y, x] == 0:
                and_mask[row_off + (x // 8)] |= 0x80 >> (x % 8)
    return header + bgra + bytes(and_mask)


def write_ico(path: Path) -> None:
    sizes = [16, 24, 32, 48, 64, 128, 256]
    payloads: list[tuple[int, bytes]] = []
    for s in sizes:
        rgba = render_compass_rgba(s, padding_ratio=0.0)
        data = encode_png(rgba) if s >= 256 else _encode_ico_dib(rgba)
        payloads.append((s, data))

    header = struct.pack("<HHH", 0, 1, len(payloads))
    offset = 6 + 16 * len(payloads)
    entries = []
    for s, data in payloads:
        dim = 0 if s >= 256 else s
        entries.append(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        offset += len(data)
    path.write_bytes(header + b"".join(entries) + b"".join(d for _, d in payloads))


def write_icns(path: Path) -> None:
    # Apple HIG recommends ~8% visual margin around circular Dock icons.
    # Reuse rendered PNGs across matching pixel sizes.
    cache: dict[int, bytes] = {}

    def png_for(s: int) -> bytes:
        if s not in cache:
            cache[s] = encode_png(render_compass_rgba(s, padding_ratio=0.06))
        return cache[s]

    chunk_specs = [
        (b"icp4", 16),
        (b"icp5", 32),
        (b"icp6", 64),
        (b"ic07", 128),
        (b"ic08", 256),
        (b"ic09", 512),
        (b"ic10", 1024),
        (b"ic11", 32),
        (b"ic12", 64),
        (b"ic13", 256),
        (b"ic14", 512),
    ]
    chunks = []
    for tag, s in chunk_specs:
        data = png_for(s)
        chunks.append(tag + struct.pack(">I", 8 + len(data)) + data)
    body = b"".join(chunks)
    path.write_bytes(b"icns" + struct.pack(">I", 8 + len(body)) + body)


def main() -> None:
    ico_path = PACKAGING_DIR / "findtrails.ico"
    icns_path = PACKAGING_DIR / "findtrails.icns"
    write_ico(ico_path)
    write_icns(icns_path)
    print(f"Wrote {ico_path} ({ico_path.stat().st_size:,} bytes)")
    print(f"Wrote {icns_path} ({icns_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
