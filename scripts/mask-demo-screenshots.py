"""Mask the reviewer's Telegram name in the demo screenshots and crop the Sheet capture.

The unmasked captures live in the git-ignored ``docs/media/raw/``. This script writes the
committed copies to ``docs/media/``:

- ``telegram-approval.png``: on each card's outcome line, the reviewer name is replaced by a
  grey label box reading ``telegram:reviewer``. The text after the name keeps its original
  pixels and is moved left to follow the box.
- ``sheet-ledger.png``: the ``decided_by`` cells of rows 6-10 get the same label box, and the
  image is cropped to rows 1-10 plus the sheet tab bar.

The coordinates were measured on these two captures (Telegram Desktop at 100 % zoom, Google
Sheets at 100 % zoom); a new capture needs new coordinates.

Usage: ``python scripts/mask-demo-screenshots.py`` (needs Pillow, part of the ``dev`` extra).
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

MEDIA = Path(__file__).resolve().parent.parent / "docs" / "media"
RAW = MEDIA / "raw"
LABEL = "telegram:reviewer"
BOX_FILL = (226, 232, 240)
BOX_TEXT = (30, 41, 59)
WHITE = (255, 255, 255)

# Telegram outcome lines: (text top, text bottom, name start x, last dark x of the line).
# The name glyphs span 115 px in every line; the suffix (":" / ";" / " and posted.") follows.
TELEGRAM_NAME_WIDTH = 115
TELEGRAM_LINES = [
    (177, 189, 134, 377),
    (393, 405, 126, 369),
    (591, 603, 126, 369),
    (795, 807, 197, 384),
    (1011, 1023, 187, 440),
]

# Google Sheets grid: decided_by is column M (x 1258..1359); rows are 21 px high.
SHEET_COLUMN = (1258, 1359)
SHEET_ROWS = range(6, 11)  # rows 6..10 hold Telegram decisions
SHEET_ROW_HEIGHT = 21
SHEET_LAST_ROW_BOTTOM = 211  # bottom grid line of row 10, inclusive
SHEET_RIGHT = 1652  # right edge of the grid, before the vertical scrollbar
SHEET_TAB_BAR_TOP = 1068


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    path = Path("C:/Windows/Fonts") / name
    if not path.exists():
        sys.exit(f"font not found: {path} (the script was written for Windows fonts)")
    return ImageFont.truetype(str(path), size)


def _label_box(
    draw: ImageDraw.ImageDraw,
    x: int,
    top: int,
    bottom: int,
    font: ImageFont.FreeTypeFont,
) -> int:
    """Draw the label box with its left edge at ``x``; return its right edge."""
    left, _, right, _ = font.getbbox(LABEL)
    width = right - left + 10
    draw.rounded_rectangle((x, top, x + width, bottom), radius=3, fill=BOX_FILL)
    text_top = top + (bottom - top - font.size) // 2 - 1
    draw.text((x + 5 - left, text_top), LABEL, font=font, fill=BOX_TEXT)
    return x + width


def mask_telegram(src: Path, dst: Path) -> None:
    image = Image.open(src).convert("RGB")
    draw = ImageDraw.Draw(image)
    font = _font("segoeui.ttf", 14)
    for top, bottom, name_x, line_end in TELEGRAM_LINES:
        band = (top - 4, bottom + 4)
        suffix = image.crop((name_x + TELEGRAM_NAME_WIDTH, band[0], line_end + 2, band[1]))
        draw.rectangle((name_x, band[0], line_end + 2, band[1] - 1), fill=WHITE)
        box_right = _label_box(draw, name_x, top - 3, bottom + 2, font)
        image.paste(suffix, (box_right + 1, band[0]))
    image.save(dst, optimize=True)


def mask_and_crop_sheet(src: Path, dst: Path) -> None:
    image = Image.open(src).convert("RGB")
    draw = ImageDraw.Draw(image)
    font = _font("arial.ttf", 11)
    left, right = SHEET_COLUMN
    for row in SHEET_ROWS:
        top = (row - 1) * SHEET_ROW_HEIGHT
        draw.rectangle((left + 1, top + 1, right - 1, top + SHEET_ROW_HEIGHT - 1), fill=WHITE)
        _label_box(draw, left + 3, top + 3, top + SHEET_ROW_HEIGHT - 3, font)
    grid = image.crop((0, 0, SHEET_RIGHT, SHEET_LAST_ROW_BOTTOM))
    tabs = image.crop((0, SHEET_TAB_BAR_TOP, SHEET_RIGHT, image.height))
    out = Image.new("RGB", (SHEET_RIGHT, grid.height + tabs.height), WHITE)
    out.paste(grid, (0, 0))
    out.paste(tabs, (0, grid.height))
    out.save(dst, optimize=True)


def main() -> None:
    for name in ("telegram-approval.png", "sheet-ledger.png"):
        if not (RAW / name).exists():
            sys.exit(f"missing raw capture: {RAW / name}")
    mask_telegram(RAW / "telegram-approval.png", MEDIA / "telegram-approval.png")
    mask_and_crop_sheet(RAW / "sheet-ledger.png", MEDIA / "sheet-ledger.png")
    print(f"wrote {MEDIA / 'telegram-approval.png'} and {MEDIA / 'sheet-ledger.png'}")


if __name__ == "__main__":
    main()
