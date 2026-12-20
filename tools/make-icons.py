#!/usr/bin/env python3
"""Render the CaCs app icons, with nothing but the standard library.

The mark is the brand's own two letters, C and a mirrored C, turned to face
each other: two sides kept in step, which is the whole job of the app. White on
the interface's accent blue, so the Home Screen icon and the app agree.

    python3 tools/make-icons.py app/static/icons

Re-run it only when the mark or the accent colour changes; the PNGs it writes
are committed, so a build never needs this script.
"""
import math
import struct
import sys
import zlib

SS = 4                       # supersampling per axis, for smooth edges
G = 1024.0                   # design grid; every measure below is on it
CX = CY = G / 2

# --- the mark ---------------------------------------------------------------
OFF = 196.0                  # how far each letter sits from the centre
R_OUT, R_IN = 215.0, 138.0   # the stroke, as an outer and inner radius
OPEN = 46.0                  # half the letter's opening, in degrees

# --- palette: the interface's accent, as a quiet vertical wash --------------
TOP = (0x1a, 0x76, 0xec)
BOTTOM = (0x07, 0x44, 0xa0)
MARK = (0xff, 0xff, 0xff)


def on_mark(x: float, y: float) -> bool:
    """True where the point falls on one of the two letters."""
    for sign in (-1, 1):                     # the C, then its mirror
        dx, dy = x - (CX + sign * OFF), y - CY
        if R_IN <= math.hypot(dx, dy) <= R_OUT:
            a = math.degrees(math.atan2(dy, dx)) % 360.0
            if sign < 0:                     # opening faces right
                if OPEN <= a <= 360.0 - OPEN:
                    return True
            elif a <= 180.0 - OPEN or a >= 180.0 + OPEN:   # faces left
                return True
    return False


def render(size: int, inset: float = 1.0) -> list[bytes]:
    """One icon, as rows of RGB bytes.

    inset below 1 shrinks the mark into the safe zone a maskable icon needs,
    where the launcher is free to crop a corner off.
    """
    scale = G / size
    rows = []
    for py in range(size):
        # The wash runs top to bottom, so one background value serves the row.
        t = py / max(1, size - 1)
        bg = tuple(round(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
        row = bytearray()
        for px in range(size):
            hits = 0
            for sy in range(SS):
                for sx in range(SS):
                    gx = (px + (sx + 0.5) / SS) * scale
                    gy = (py + (sy + 0.5) / SS) * scale
                    if inset != 1.0:
                        gx, gy = CX + (gx - CX) / inset, CY + (gy - CY) / inset
                    hits += on_mark(gx, gy)
            a = hits / (SS * SS)
            if a == 0:
                row += bytes(bg)
            elif a == 1:
                row += bytes(MARK)
            else:
                row += bytes(round(bg[i] + (MARK[i] - bg[i]) * a) for i in range(3))
        rows.append(bytes(row))
    return rows


def write_png(path: str, rows: list[bytes]) -> int:
    raw = b"".join(b"\x00" + r for r in rows)        # filter type 0 per row

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", len(rows), len(rows), 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)
    return len(png)


ICONS = (
    ("icon-32.png", 32, 1.0),              # the browser tab, and /favicon.ico
    # iOS ignores the manifest's icons when a page goes on the Home Screen and
    # takes this one, so it has to be a real PNG at exactly this size.
    ("apple-touch-icon.png", 180, 1.0),
    ("icon-192.png", 192, 1.0),
    ("icon-512.png", 512, 1.0),
    ("icon-maskable-512.png", 512, 0.62),
)

if __name__ == "__main__":
    out = (sys.argv[1] if len(sys.argv) > 1 else "app/static/icons").rstrip("/")
    for name, size, inset in ICONS:
        print(f"{name:24} {size:>4}px  {write_png(f'{out}/{name}', render(size, inset)):>7} bytes")
