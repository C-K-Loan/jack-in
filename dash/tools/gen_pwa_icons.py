#!/usr/bin/env python3
"""Regenerate dash/static/pwa/icon-{192,512}.png (the installable-PWA icons): the neon-green terminal prompt on the dashboard's dark
background, full-bleed (maskable-safe: the glyph sits inside the central 60%). Dev-only (needs Pillow); the PNGs are committed."""
import os
from PIL import Image, ImageDraw, ImageFilter

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "pwa")


def render(size: int) -> Image.Image:
    s = size * 4
    k = s / 64
    glyph = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(glyph)
    w = int(7 * k)
    pts = [(17, 20), (33, 32), (17, 44)]
    d.line([(x * k, y * k) for x, y in pts], fill="#00ff41", width=w, joint="curve")
    d.line([(38 * k, 46 * k), (50 * k, 46 * k)], fill="#00ff41", width=w)
    for x, y in [*pts, (38, 46), (50, 46)]:
        r = w / 2
        d.ellipse([x * k - r, y * k - r, x * k + r, y * k + r], fill="#00ff41")
    glow = glyph.filter(ImageFilter.GaussianBlur(2.2 * k))
    img = Image.new("RGBA", (s, s), "#0a0e0b")
    img.alpha_composite(glow)
    img.alpha_composite(glyph)
    return img.convert("RGB").resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for n in (192, 512):
        render(n).save(os.path.join(OUT, f"icon-{n}.png"), optimize=True)
