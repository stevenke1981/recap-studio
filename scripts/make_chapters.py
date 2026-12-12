"""Write YouTube chapter timestamps (08_publish/chapters.txt) from the project timeline.

Usage:
    python make_chapters.py <project_dir> [--min-seconds 10]

YouTube needs the first chapter at 0:00, at least 3 chapters, and each chapter >= 10 s.
Chapters shorter than the minimum are merged into the previous one (the first chapter, if short,
absorbs the next one) and a warning is printed.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recap_common import (  # noqa: E402
    TimelineItem,
    build_timeline,
    configure_stdio,
    format_timestamp,
    load_audio_manifest,
    load_project,
    load_shots,
)

MIN_CHAPTER_SECONDS = 10.0
MIN_CHAPTER_COUNT = 3


@dataclass(frozen=True)
class Span:
    title: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


def chapter_spans(timeline: list[TimelineItem], shots: dict) -> list[Span]:
    """One span per chapter (card start -> last segment end)."""
    spans = []
    for chapter in shots["chapters"]:
        items = [it for it in timeline if it.chapter_id == chapter["id"]]
        if items:
            spans.append(Span(chapter["title"], items[0].start, items[-1].end))
    return spans


def merge_short(spans: list[Span], min_seconds: float) -> tuple[list[Span], list[str]]:
    """Merge chapters shorter than min_seconds; returns (spans, warnings)."""
    spans, warnings = list(spans), []
    while len(spans) > 1:
        idx = next((i for i, sp in enumerate(spans) if sp.duration < min_seconds), None)
        if idx is None:
            break
        short = spans[idx]
        warnings.append(f"chapter '{short.title}' is {short.duration:.1f}s (< {min_seconds:g}s); "
                        f"merged into {'previous' if idx else 'next'} chapter")
        if idx > 0:
            spans[idx - 1] = replace(spans[idx - 1], end=short.end)
            del spans[idx]
        else:
            spans[0] = replace(short, end=spans[1].end)
            del spans[1]
    return spans, warnings


def format_chapters(spans: list[Span]) -> str:
    """YouTube chapter text; first line is forced to 0:00."""
    lines = []
    for i, sp in enumerate(spans):
        stamp = "0:00" if i == 0 else format_timestamp(sp.start)
        lines.append(f"{stamp} {sp.title}")
    return "\n".join(lines) + "\n"


def build_chapters_text(project_dir: Path, min_seconds: float) -> tuple[str, list[str]]:
    cfg, shots = load_project(project_dir), load_shots(project_dir)
    timeline = build_timeline(cfg, shots, load_audio_manifest(project_dir))
    spans, warnings = merge_short(chapter_spans(timeline, shots), min_seconds)
    if len(spans) < MIN_CHAPTER_COUNT:
        warnings.append(f"only {len(spans)} chapter(s); YouTube requires at least "
                        f"{MIN_CHAPTER_COUNT} to show chapters")
    return format_chapters(spans), warnings


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate YouTube chapters.txt from the timeline.")
    p.add_argument("project_dir", type=Path)
    p.add_argument("--min-seconds", type=float, default=MIN_CHAPTER_SECONDS)
    args = p.parse_args(argv)
    project_dir = args.project_dir.resolve()
    try:
        text, warnings = build_chapters_text(project_dir, args.min_seconds)
    except (OSError, KeyError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    out = project_dir / "08_publish" / "chapters.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    for w in warnings:
        print(f"WARN: {w}", file=sys.stderr)
    print(f"wrote {out}\n{text}", end="")
    return 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
