"""Screen capture with optional downscaling, plus the image->screen coordinate mapping.

Agents see a downscaled screenshot. The transform of the most recent screenshot is kept so
that actions can be given in that image's coordinates (space="image").
"""
import io
import threading

import mss
from PIL import Image, ImageDraw

from . import inputs

_local = threading.local()
_last_lock = threading.Lock()
_last_transform: dict | None = None


def _sct() -> "mss.base.MSSBase":
    sct = getattr(_local, "sct", None)
    if sct is None:
        sct = _local.sct = mss.mss()
    return sct


def monitors() -> list[dict]:
    """Index 0 is the whole virtual desktop, 1..n are individual monitors (1 = primary)."""
    return [
        {"index": i, "left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]}
        for i, m in enumerate(_sct().monitors)
    ]


def _draw_cursor(img: Image.Image, left: int, top: int, scale: float) -> None:
    cx, cy = inputs.cursor_pos()
    x, y = cx - left, cy - top
    if not (0 <= x < img.width and 0 <= y < img.height):
        return
    r = max(10, round(10 / scale))
    w = max(2, round(2 / scale))
    d = ImageDraw.Draw(img)
    d.ellipse((x - r, y - r, x + r, y + r), outline=(255, 0, 64), width=w)
    d.line((x - r - w * 2, y, x + r + w * 2, y), fill=(255, 0, 64), width=w)
    d.line((x, y - r - w * 2, x, y + r + w * 2), fill=(255, 0, 64), width=w)


def grab(monitor: int = 1, region: dict | None = None, max_width: int = 1280,
         fmt: str = "jpeg", quality: int = 75, cursor: bool = True) -> tuple[bytes, str, dict]:
    """Return (encoded bytes, mime type, transform)."""
    global _last_transform
    sct = _sct()
    if region:
        box = {k: int(region[k]) for k in ("left", "top", "width", "height")}
        if box["width"] <= 0 or box["height"] <= 0:
            raise ValueError("region width/height must be positive")
    else:
        mons = sct.monitors
        if not 0 <= monitor < len(mons):
            raise ValueError(f"monitor must be 0..{len(mons) - 1}")
        m = mons[monitor]
        box = {"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]}

    shot = sct.grab(box)
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    scale = 1.0
    if max_width and img.width > max_width:
        scale = max_width / img.width
    if cursor:
        _draw_cursor(img, box["left"], box["top"], scale)
    if scale != 1.0:
        img = img.resize((max_width, max(1, round(img.height * scale))), Image.LANCZOS)

    buf = io.BytesIO()
    fmt = fmt.lower()
    if fmt in ("jpg", "jpeg"):
        img.save(buf, "JPEG", quality=max(1, min(int(quality), 95)))
        mime = "image/jpeg"
    elif fmt == "png":
        img.save(buf, "PNG", optimize=False)
        mime = "image/png"
    else:
        raise ValueError("format must be jpeg or png")

    transform = {
        "left": box["left"], "top": box["top"],
        "src_width": box["width"], "src_height": box["height"],
        "width": img.width, "height": img.height, "scale": scale,
    }
    with _last_lock:
        _last_transform = transform
    return buf.getvalue(), mime, transform


def last_transform() -> dict | None:
    with _last_lock:
        return dict(_last_transform) if _last_transform else None


def image_to_screen(x: float, y: float) -> tuple[int, int]:
    t = last_transform()
    if t is None:
        raise ValueError('space="image" needs a screenshot first; take one or use space="screen"')
    return round(t["left"] + x / t["scale"]), round(t["top"] + y / t["scale"])


def screen_to_image(x: int, y: int) -> tuple[int, int] | None:
    t = last_transform()
    if t is None:
        return None
    ix, iy = round((x - t["left"]) * t["scale"]), round((y - t["top"]) * t["scale"])
    if not (0 <= ix < t["width"] and 0 <= iy < t["height"]):
        return None  # cursor is outside the captured area
    return ix, iy
