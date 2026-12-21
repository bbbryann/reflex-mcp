"""Numbered Coordinate Grid Overlay & Cell Mapper (Set-of-Mark style, SRP)."""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

COLS = "ABCDEFGHIJKLMNOP"  # 16 columns (A..P)
ROWS = 9                   # 9 rows (1..9) -> 16x9 matches 16:9 aspect ratio cleanly


def cell_to_px(cell: str, width: int = 1280, height: int = 720) -> tuple[int, int]:
    """Convert grid cell label like 'K5' (or 'K5.2,8' sub-offset) to screen pixels."""
    s = cell.strip().upper()
    if len(s) < 2 or s[0] not in COLS:
        raise ValueError(f"Invalid grid cell: '{cell}' (expected A1..P9)")
    col_idx = COLS.index(s[0])
    try:
        row_idx = int(s[1:]) - 1
    except ValueError as exc:
        raise ValueError(f"Invalid grid row in '{cell}'") from exc
    if not (0 <= row_idx < ROWS):
        raise ValueError(f"Grid row out of range in '{cell}' (1..{ROWS})")
    cw = width / len(COLS)
    ch = height / ROWS
    return int(round((col_idx + 0.5) * cw)), int(round((row_idx + 0.5) * ch))


def render_grid_overlay(
    raw_jpeg: bytes,
    *,
    out_width: int = 960,
    quality: int = 68,
) -> tuple[bytes, int, int]:
    """Overlay crisp A1..P9 grid lines + labels and compress for ultra-fast LLM vision."""
    with Image.open(BytesIO(raw_jpeg)) as src:
        orig_w, orig_h = src.size
        scale = out_width / orig_w if orig_w > out_width else 1.0
        w = int(round(orig_w * scale))
        h = int(round(orig_h * scale))
        img = src.convert("RGBA").resize((w, h), Image.Resampling.BILINEAR)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    cw = w / len(COLS)
    ch = h / ROWS

    # Subtle translucent grid lines
    for c in range(1, len(COLS)):
        x = int(round(c * cw))
        draw.line([(x, 0), (x, h)], fill=(0, 255, 220, 75), width=1)
    for r in range(1, ROWS):
        y = int(round(r * ch))
        draw.line([(0, y), (w, y)], fill=(0, 255, 220, 75), width=1)

    # Compact cell badges in top-left corner of each cell (minimal visual clutter)
    for r in range(ROWS):
        for c, col_ch in enumerate(COLS):
            label = f"{col_ch}{r + 1}"
            x0 = int(round(c * cw)) + 2
            y0 = int(round(r * ch)) + 2
            draw.rectangle([x0, y0, x0 + 21, y0 + 11], fill=(0, 0, 0, 135))
            draw.text((x0 + 2, y0 + 1), label, fill=(0, 255, 220, 230), font=font)

    merged = Image.alpha_composite(img, overlay).convert("RGB")
    buf = BytesIO()
    merged.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue(), orig_w, orig_h
