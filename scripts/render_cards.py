"""Pillow-drawn cards: chapter title cards and shared text helpers (fonts, CJK wrapping, gradient).

Kept apart from render.py so make_placeholders.py can use them without importing the renderer.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msjh.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\mingliu.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


@lru_cache(maxsize=32)
def find_font(size: int):
    """Pillow font for CJK text; falls back to Pillow's default if no known font exists."""
    from PIL import ImageFont

    for cand in FONT_CANDIDATES:
        if Path(cand).is_file():
            try:
                return ImageFont.truetype(cand, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _greedy_wrap(text: str, font, max_width: float) -> list[str]:
    lines: list[str] = []
    line = ""
    for ch in text:
        if line and font.getlength(line + ch) > max_width:
            lines.append(line)
            line = ch
        else:
            line += ch
    return lines + ([line] if line else [])


def wrap_text(text: str, font, max_width: float) -> list[str]:
    """Greedy character wrap (CJK-safe), balanced so the last line is not a lone character."""
    lines = _greedy_wrap(text, font, max_width)
    if len(lines) > 1:  # balance: avoid a one-character orphan on the last line
        balanced = font.getlength(text) / len(lines) * 1.12
        retry = _greedy_wrap(text, font, min(max_width, balanced))
        if len(retry) == len(lines):
            return retry
    return lines


def gradient_background(width: int, height: int, top=(14, 16, 24), bottom=(34, 40, 58)):
    from PIL import Image, ImageOps

    ramp = Image.linear_gradient("L").resize((width, height))
    return ImageOps.colorize(ramp, black=top, white=bottom).convert("RGB")


def split_chapter_title(title: str) -> tuple[str, str]:
    """'第一章 標題' -> ('第一章', '標題'); titles without a prefix return ('', title)."""
    m = re.match(r"^\s*(第[0-9零一二三四五六七八九十百千兩]+[章回卷部集篇幕])\s*[:：、.\-]?\s*(.*)$", title)
    if m and m.group(2):
        return m.group(1), m.group(2)
    return "", title.strip()


def make_card_image(title: str, width: int, height: int, out: Path) -> Path:
    """Chapter card: dark gradient, small accent prefix, large title, thin accent rule."""
    from PIL import ImageDraw

    img = gradient_background(width, height)
    draw = ImageDraw.Draw(img)
    prefix, main = split_chapter_title(title)
    big, small = find_font(int(height * 0.085)), find_font(int(height * 0.045))
    lines = wrap_text(main, big, width * 0.8)
    line_h = int(height * 0.11)
    total_h = line_h * len(lines) + (int(height * 0.08) if prefix else 0)
    y = (height - total_h) // 2
    if prefix:
        w = draw.textlength(prefix, font=small)
        draw.text(((width - w) / 2, y), prefix, font=small, fill=(230, 180, 90))
        y += int(height * 0.08)
    for line in lines:
        w = draw.textlength(line, font=big)
        draw.text(((width - w) / 2, y), line, font=big, fill=(245, 245, 245))
        y += line_h
    draw.rectangle([width * 0.4, y + height * 0.02, width * 0.6, y + height * 0.02 + 4],
                   fill=(230, 180, 90))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out
