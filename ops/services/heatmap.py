"""曜日×時間帯のヒートマップ画像（PNG）を作る。Pillow を使用。"""
from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont

WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]
CELL = 22
PAD_LEFT = 40
PAD_TOP = 36
PAD_RIGHT = 12
PAD_BOTTOM = 12


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    # 日本語フォントが無い環境でも落ちないように、最後は既定フォントにフォールバックする
    for path in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _color(value: int, peak: int) -> tuple[int, int, int]:
    """0 は薄いグレー、最大値は濃い青になるように線形補間する。"""
    if peak <= 0 or value <= 0:
        return (236, 239, 244)
    t = min(1.0, value / peak)
    start = (198, 219, 239)
    end = (8, 48, 107)
    return tuple(int(s + (e - s) * t) for s, e in zip(start, end))  # type: ignore[return-value]


def render_heatmap(grid: list[list[int]], title: str) -> bytes:
    width = PAD_LEFT + 24 * CELL + PAD_RIGHT
    height = PAD_TOP + 7 * CELL + PAD_BOTTOM
    image = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    title_font = _font(16)
    small = _font(12)

    draw.text((PAD_LEFT, 8), title, fill=(30, 30, 30), font=title_font)
    peak = max((max(row) for row in grid), default=0)

    for hour in range(0, 24, 3):
        x = PAD_LEFT + hour * CELL
        draw.text((x, PAD_TOP - 18), f"{hour}", fill=(90, 90, 90), font=small)
    for day, name in enumerate(WEEKDAYS):
        y = PAD_TOP + day * CELL
        draw.text((10, y + 4), name, fill=(90, 90, 90), font=small)
        for hour in range(24):
            x = PAD_LEFT + hour * CELL
            value = grid[day][hour] if day < len(grid) and hour < len(grid[day]) else 0
            draw.rectangle(
                [x, y, x + CELL - 3, y + CELL - 3],
                fill=_color(value, peak),
            )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
