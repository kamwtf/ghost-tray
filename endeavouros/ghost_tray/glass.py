"""Black-and-white "liquid glass" artwork, drawn once with Pillow.

Every icon is rendered a single time at start-up (supersampled for smooth
edges) and then reused as a static image, so the look costs nothing while the
app runs. Album covers are rendered once per track change.
"""
from __future__ import annotations

import base64
import io
from functools import partial
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

SS = 4  # supersampling factor
BG = "#000000"
CARD = "#0b0b0b"
BASE = "#171717"

# glyph(draw, cx, cy, unit, fill): draws white-on-black into an "L" mask
Glyph = Callable[[ImageDraw.ImageDraw, float, float, float, int], None]


def _rgb(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _vgrad(w: int, h: int, top: float, bottom: float) -> Image.Image:
    lut = [max(0, min(255, int(top + (bottom - top) * v / 255))) for v in range(256)]
    return Image.linear_gradient("L").resize((w, h)).point(lut)


def _layer(size: tuple[int, int], color: str, alpha: Image.Image) -> Image.Image:
    im = Image.new("RGBA", size, _rgb(color) + (255,))
    im.putalpha(alpha)
    return im


def _rounded_mask(w: int, h: int, r: float, inset: float = 0) -> Image.Image:
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rounded_rectangle(
        (inset, inset, w - 1 - inset, h - 1 - inset), radius=max(0, r - inset), fill=255
    )
    return m


def glass(
    width: int,
    height: int,
    radius: int,
    glyph: Glyph | None = None,
    bg: str | None = BG,
    hover: bool = False,
    base: str = BASE,
) -> Image.Image:
    """A dark glass tile: frosted sheen, specular highlight, bright rim."""
    W, H, R = width * SS, height * SS, radius * SS
    size = (W, H)
    out = Image.new("RGBA", size, _rgb(bg) + (255,) if bg else (0, 0, 0, 0))
    mask = _rounded_mask(W, H, R)
    k = 1.45 if hover else 1.0
    out.alpha_composite(_layer(size, base, mask))
    out.alpha_composite(
        _layer(size, "#ffffff", ImageChops.multiply(_vgrad(W, H, 44 * k, 8 * k), mask))
    )
    spec = Image.new("L", size, 0)
    ImageDraw.Draw(spec).ellipse(
        (-0.25 * W, -0.95 * H, 1.25 * W, 0.42 * H), fill=int(min(255, 34 * k))
    )
    spec = spec.filter(ImageFilter.GaussianBlur(H * 0.05))
    out.alpha_composite(_layer(size, "#ffffff", ImageChops.multiply(spec, mask)))
    rim = ImageChops.subtract(mask, _rounded_mask(W, H, R, inset=1.3 * SS))
    out.alpha_composite(
        _layer(size, "#ffffff", ImageChops.multiply(rim, _vgrad(W, H, 190 * k, 50 * k)))
    )
    if glyph is not None:
        gm = Image.new("L", size, 0)
        glyph(ImageDraw.Draw(gm), W / 2, H / 2, min(W, H), 255)
        shadow = ImageChops.offset(gm.filter(ImageFilter.GaussianBlur(SS * 1.4)), 0, SS)
        shadow = ImageChops.multiply(shadow.point(lambda v: v // 2), mask)
        out.alpha_composite(_layer(size, "#000000", shadow))
        out.alpha_composite(_layer(size, "#ffffff", gm))
    return out.resize((width, height), Image.LANCZOS)


# ------------------------------------------------------------------ glyphs
def pause(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    bw, h, gap = 0.1 * u, 0.36 * u, 0.08 * u
    for x0 in (cx - gap / 2 - bw, cx + gap / 2):
        d.rounded_rectangle((x0, cy - h / 2, x0 + bw, cy + h / 2), radius=bw * 0.4, fill=fill)


def play(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    d.polygon(
        [(cx - 0.11 * u, cy - 0.19 * u), (cx - 0.11 * u, cy + 0.19 * u), (cx + 0.2 * u, cy)],
        fill=fill,
    )


def gear(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    import math

    tw, r0, r1 = 0.055 * u, 0.12 * u, 0.29 * u
    for i in range(8):
        a = math.pi * i / 4
        ca, sa = math.cos(a), math.sin(a)
        pts = [(r0, -tw), (r1, -tw), (r1, tw), (r0, tw)]
        d.polygon([(cx + x * ca - y * sa, cy + x * sa + y * ca) for x, y in pts], fill=fill)
    d.ellipse((cx - 0.22 * u, cy - 0.22 * u, cx + 0.22 * u, cy + 0.22 * u), fill=fill)
    d.ellipse((cx - 0.085 * u, cy - 0.085 * u, cx + 0.085 * u, cy + 0.085 * u), fill=0)


def power(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    r, w = 0.21 * u, int(0.075 * u)
    d.arc((cx - r, cy - r + 0.03 * u, cx + r, cy + r + 0.03 * u), start=-55, end=235, fill=fill, width=w)
    d.line((cx, cy - 0.26 * u, cx, cy - 0.02 * u), fill=fill, width=w)
    for y in (cy - 0.26 * u, cy - 0.02 * u):
        d.ellipse((cx - w / 2, y - w / 2, cx + w / 2, y + w / 2), fill=fill)


def ghost(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    w, top, bottom = 0.5 * u, cy - 0.3 * u, cy + 0.17 * u
    d.ellipse((cx - w / 2, top, cx + w / 2, top + w), fill=fill)
    d.rectangle((cx - w / 2, top + w / 2, cx + w / 2, bottom), fill=fill)
    r = w / 8
    for i in range(4):
        x = cx - w / 2 + r + i * 2 * r
        d.ellipse((x - r, bottom - r, x + r, bottom + r), fill=fill)
    for ex in (cx - 0.1 * u, cx + 0.1 * u):
        d.ellipse((ex - 0.045 * u, cy - 0.14 * u, ex + 0.045 * u, cy - 0.02 * u), fill=0)


def note(d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    d.ellipse((cx - 0.17 * u, cy + 0.06 * u, cx + 0.03 * u, cy + 0.22 * u), fill=fill)
    d.rectangle((cx - 0.015 * u, cy - 0.24 * u, cx + 0.035 * u, cy + 0.15 * u), fill=fill)
    d.polygon(
        [(cx + 0.035 * u, cy - 0.24 * u), (cx + 0.19 * u, cy - 0.12 * u),
         (cx + 0.19 * u, cy - 0.05 * u), (cx + 0.035 * u, cy - 0.14 * u)],
        fill=fill,
    )


def _badged_ghost(state: str, d: ImageDraw.ImageDraw, cx: float, cy: float, u: float, fill: int = 255) -> None:
    ghost(d, cx, cy, u, 255 if state == "mirroring" else 110)
    if state not in ("paused", "error"):
        return
    bx, by, br = cx + 0.27 * u, cy + 0.27 * u, 0.17 * u
    d.ellipse((bx - br - 0.04 * u, by - br - 0.04 * u, bx + br + 0.04 * u, by + br + 0.04 * u), fill=0)
    d.ellipse((bx - br, by - br, bx + br, by + br), fill=255)
    if state == "paused":
        pause(d, bx, by, 0.45 * u, 0)
    else:
        d.rounded_rectangle((bx - 0.022 * u, by - 0.11 * u, bx + 0.022 * u, by + 0.03 * u), radius=0.02 * u, fill=0)
        d.ellipse((bx - 0.025 * u, by + 0.06 * u, bx + 0.025 * u, by + 0.11 * u), fill=0)


# ------------------------------------------------------------------ assets
def tray_icon(state: str) -> Image.Image:
    """64 px tray icon. State is shown by shape, not colour: bright ghost =
    mirroring, dim ghost = idle, pause badge = paused, ! badge = error."""
    return glass(64, 64, 16, partial(_badged_ghost, state), bg=None, base="#101010")


def cover(data: bytes | None, size: int, bg: str = CARD) -> Image.Image:
    """Album cover with rounded corners and a glass rim (placeholder if no data)."""
    radius = max(6, size // 7)
    if not data:
        return glass(size, size, radius, note, bg=bg)
    W = size * SS
    src = Image.open(io.BytesIO(data))
    src.draft("RGB", (W, W))
    art = ImageOps.fit(src.convert("RGB"), (W, W), Image.LANCZOS)
    mask = _rounded_mask(W, W, radius * SS)
    out = Image.new("RGBA", (W, W), _rgb(bg) + (255,))
    out.paste(art, (0, 0), mask)
    out.alpha_composite(
        _layer((W, W), "#ffffff", ImageChops.multiply(_vgrad(W, W, 26, 0), mask))
    )
    rim = ImageChops.subtract(mask, _rounded_mask(W, W, radius * SS, inset=1.2 * SS))
    out.alpha_composite(
        _layer((W, W), "#ffffff", ImageChops.multiply(rim, _vgrad(W, W, 120, 35)))
    )
    return out.resize((size, size), Image.LANCZOS)


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def png_b64(img: Image.Image) -> str:
    return base64.b64encode(png_bytes(img)).decode("ascii")
