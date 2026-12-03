#!/usr/bin/env python3
"""Buat ikon aplikasi sederhana (PNG 256x256) tanpa file biner di repo.

Digambar dengan Pillow supaya rilis tidak perlu menyimpan aset gambar dan
ikonnya tetap bisa dibuat ulang kapan saja.
"""
from __future__ import annotations

import sys

from PIL import Image, ImageDraw


def build(path: str, size: int = 256) -> None:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    s = size / 256.0
    def p(*v: float) -> tuple:
        return tuple(round(x * s) for x in v)

    # Latar membulat, gradasi sederhana dua lapis.
    d.rounded_rectangle(p(8, 8, 248, 248), radius=p(48)[0], fill=(43, 43, 43, 255))
    d.rounded_rectangle(p(20, 20, 236, 236), radius=p(38)[0], fill=(30, 30, 30, 255))

    # Tiga "kartu" cover bertingkat, ala grid.
    d.rounded_rectangle(p(44, 58, 118, 168), radius=p(8)[0], fill=(61, 110, 168, 255))
    d.rounded_rectangle(p(134, 58, 208, 168), radius=p(8)[0], fill=(90, 160, 120, 255))
    d.rounded_rectangle(p(44, 180, 208, 208), radius=p(6)[0], fill=(85, 85, 85, 255))

    # Panah unduh di tengah kartu pertama.
    cx = 81.0
    d.rectangle(p(76, 92, 86, 122), fill=(255, 255, 255, 230))
    d.polygon([(cx - 16, 118), (cx + 16, 118), (cx, 142)],
              fill=(255, 255, 255, 230))

    img.save(path, "PNG")
    print(f"ikon: {path} ({size}x{size})")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("pakai: make-icon.py <path-keluaran.png>")
    build(sys.argv[1])
