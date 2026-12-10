# -*- coding: utf-8 -*-
"""生成应用图标 icon.ico / icon.png（时钟面 + 表针）。"""
import math
from pathlib import Path

from PIL import Image, ImageDraw

BASE = Path(__file__).resolve().parent
SIZE = 512


def draw(size):
    """与 app.py 中 make_app_icon 一致的高对比设计：实心青盘 + 深表盘 + 粗白针。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = cy = size / 2
    r_out = size / 2 - size * 0.04
    d.ellipse([cx - r_out, cy - r_out, cx + r_out, cy + r_out], fill=(13, 148, 136, 255))
    r_in = r_out * 0.78
    d.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=(11, 21, 38, 255))

    def hand(angle_deg_from_12, frac, width_frac):
        ang = math.radians(angle_deg_from_12)
        x = cx + r_in * frac * math.sin(ang)
        y = cy - r_in * frac * math.cos(ang)
        d.line([cx, cy, x, y], fill=(248, 250, 252, 255),
               width=max(3, int(size * width_frac)), joint="curve")

    hand(300, 0.62, 0.075)
    hand(60, 0.82, 0.065)
    dot = size * 0.11
    d.ellipse([cx - dot / 2, cy - dot / 2, cx + dot / 2, cy + dot / 2], fill=(45, 212, 191, 255))
    return img


def main():
    img = draw(SIZE)
    img.save(BASE / "icon.png")
    img.save(BASE / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("icon written:", BASE / "icon.ico")


if __name__ == "__main__":
    main()
