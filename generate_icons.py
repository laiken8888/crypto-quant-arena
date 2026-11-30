"""純標準庫產生 PWA 192x192 與 512x512 PNG 圖示（雲端 Docker 免額外安裝 Pillow）"""
from __future__ import annotations

import os
import struct
import zlib


def _make_png(width: int, height: int, rgba_bytes: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack("!I", len(data))
            + tag
            + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw.extend(rgba_bytes[y * stride : (y + 1) * stride])

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def generate_pwa_icons(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    for sz in (192, 512):
        target = os.path.join(out_dir, f"icon-{sz}.png")
        if os.path.exists(target):
            continue
        buf = bytearray(sz * sz * 4)
        for y in range(sz):
            ny = y / sz
            for x in range(sz):
                nx = x / sz
                idx = (y * sz + x) * 4
                r, g, b, a = 10, 17, 34, 255
                if nx < 0.05 or nx > 0.95 or ny < 0.05 or ny > 0.95:
                    r, g, b = 0, 210, 245
                if 0.22 <= nx <= 0.32 and 0.46 <= ny <= 0.68:
                    r, g, b = 244, 63, 94
                elif 0.26 <= nx <= 0.28 and 0.38 <= ny <= 0.75:
                    r, g, b = 244, 63, 94
                elif 0.45 <= nx <= 0.55 and 0.34 <= ny <= 0.60:
                    r, g, b = 16, 185, 129
                elif 0.49 <= nx <= 0.51 and 0.25 <= ny <= 0.68:
                    r, g, b = 16, 185, 129
                elif 0.68 <= nx <= 0.78 and 0.22 <= ny <= 0.48:
                    r, g, b = 0, 229, 255
                elif 0.72 <= nx <= 0.74 and 0.14 <= ny <= 0.56:
                    r, g, b = 0, 229, 255
                buf[idx : idx + 4] = bytes((r, g, b, a))
        with open(target, "wb") as f:
            f.write(_make_png(sz, sz, bytes(buf)))


if __name__ == "__main__":
    base = os.path.dirname(os.path.abspath(__file__))
    generate_pwa_icons(os.path.join(base, "static", "icons"))
