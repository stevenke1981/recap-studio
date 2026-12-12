"""Generate placeholder images for segments whose image file is missing.

Usage:
    python make_placeholders.py <project_dir> [--force] [--chars 30]

Each placeholder is a dark card with the segment id and the first N characters of the narration,
sized to the project resolution. Files carry a marker (PNG text chunk / JPEG comment) so that
qa_check.py can warn while placeholders are still in use.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recap_common import (  # noqa: E402
    configure_stdio,
    declared_image_path,
    load_project,
    load_shots,
    resolve_image,
)
from render_cards import find_font, gradient_background, wrap_text  # noqa: E402

PLACEHOLDER_KEY = "recap_placeholder"
ACCENT = (230, 180, 90)
TEXT = (240, 240, 240)
MUTED = (140, 148, 168)


def draw_placeholder(seg_id: str, text: str, width: int, height: int, max_chars: int):
    """Return a PIL image: gradient bg, id label, wrapped narration excerpt, 'PLACEHOLDER' tag."""
    from PIL import ImageDraw

    img = gradient_background(width, height)
    draw = ImageDraw.Draw(img)
    excerpt = " ".join(text.split())[:max_chars]
    if len(" ".join(text.split())) > max_chars:
        excerpt += "…"
    body, label, tag = (find_font(int(height * 0.06)), find_font(int(height * 0.05)),
                        find_font(int(height * 0.03)))
    margin = int(width * 0.06)
    draw.text((margin, margin), seg_id, font=label, fill=ACCENT)
    draw.text((margin, margin + int(height * 0.075)), "PLACEHOLDER", font=tag, fill=MUTED)
    lines = wrap_text(excerpt, body, width * 0.78)
    line_h = int(height * 0.085)
    y = (height - line_h * len(lines)) // 2
    for line in lines:
        w = draw.textlength(line, font=body)
        draw.text(((width - w) / 2, y), line, font=body, fill=TEXT)
        y += line_h
    return img


def save_marked(img, path: Path) -> None:
    """Save with a placeholder marker so QA can detect it later."""
    from PIL.PngImagePlugin import PngInfo

    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".png":
        info = PngInfo()
        info.add_text(PLACEHOLDER_KEY, "1")
        img.save(path, pnginfo=info)
    elif suffix in (".jpg", ".jpeg"):
        img.save(path, quality=90, comment=PLACEHOLDER_KEY.encode())
    else:
        img.save(path)


def is_placeholder(path: Path) -> bool:
    """True if the image file carries the placeholder marker."""
    from PIL import Image

    try:
        with Image.open(path) as img:
            return (img.info.get(PLACEHOLDER_KEY) == "1"
                    or img.info.get("comment") == PLACEHOLDER_KEY.encode())
    except OSError:
        return False


def generate(project_dir: Path, force: bool, max_chars: int) -> tuple[int, int]:
    """Create placeholders; returns (created, skipped_existing)."""
    cfg = load_project(project_dir)
    width, height = int(cfg["width"]), int(cfg["height"])
    created = skipped = 0
    for chapter in load_shots(project_dir)["chapters"]:
        for seg in chapter["segments"]:
            existing = resolve_image(project_dir, seg)
            if existing is not None and not (force and is_placeholder(existing)):
                skipped += 1
                continue
            target = existing or declared_image_path(project_dir, seg)
            save_marked(draw_placeholder(seg["id"], seg.get("text", ""), width, height, max_chars),
                        target)
            created += 1
    return created, skipped


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Create placeholder images for missing segment images.")
    p.add_argument("project_dir", type=Path)
    p.add_argument("--force", action="store_true",
                   help="regenerate existing placeholders (real images are never overwritten)")
    p.add_argument("--chars", type=int, default=30, help="narration characters to print")
    args = p.parse_args(argv)
    try:
        created, skipped = generate(args.project_dir.resolve(), args.force, args.chars)
    except (OSError, KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"placeholders created: {created}, existing images kept: {skipped}")
    return 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
