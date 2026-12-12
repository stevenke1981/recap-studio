"""Build 06_subs/full.srt from shots.json + 05_audio/manifest.json.

Usage:
    python build_subs.py <project_dir>

Times come from recap_common.build_timeline (chapter cards + segment gaps), so the
SRT agrees with chapters.txt and the renderer.  Each manifest sub is wrapped to
``subtitle_max_chars_per_line`` (max 2 lines per cue); text needing more lines is
split into several cues with time shared in proportion to character count.
Trailing commas/periods are removed from every line.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from recap_common import (  # noqa: E402
    audio_status,
    build_timeline,
    configure_stdio,
    format_timestamp,
    load_audio_manifest,
    load_project,
    load_shots,
    split_clauses,
)

MAX_LINES_PER_CUE = 2
MIN_CUE_SECONDS = 0.2
_TRAILING_PUNCT_RE = re.compile(r"[，、。,.；;：:\s]+(?=[」』”’）)\"'】》]*$)")


def strip_line_end(line: str) -> str:
    """Drop trailing commas / periods (also when followed by closing quotes)."""
    return _TRAILING_PUNCT_RE.sub("", line.strip())


def wrap_lines(text: str, max_chars: int) -> list[str]:
    """Greedy-pack punctuation-delimited clauses into lines of <= max_chars."""
    if max_chars < 1:
        raise ValueError("subtitle_max_chars_per_line must be >= 1")
    lines: list[str] = []
    buf = ""
    for clause in split_clauses(text.strip()):
        if len(clause) > max_chars:  # no punctuation to cut at: hard split into even parts
            if buf:
                lines.append(buf)
                buf = ""
            parts = -(-len(clause) // max_chars)
            size = -(-len(clause) // parts)
            lines.extend(clause[i : i + size] for i in range(0, len(clause), size))
            continue
        if buf and len(buf) + len(clause) > max_chars:
            lines.append(buf)
            buf = ""
        buf += clause
    if buf:
        lines.append(buf)
    return lines


def split_cue(start: float, end: float, text: str, max_chars: int) -> list[tuple[float, float, str]]:
    """Wrap ``text`` and split into cues of <= 2 lines, sharing [start, end] by char count."""
    lines = wrap_lines(text, max_chars)
    groups = [lines[i : i + MAX_LINES_PER_CUE] for i in range(0, len(lines), MAX_LINES_PER_CUE)]
    weights = [sum(len(line) for line in g) for g in groups]
    total = sum(weights) or 1
    cues, t = [], start
    for group, weight in zip(groups, weights):
        t_end = t + (end - start) * weight / total
        body = "\n".join(s for s in (strip_line_end(line) for line in group) if s)
        if body:
            cues.append((t, t_end, body))
        t = t_end
    return cues


def segment_subs(entry: dict, text: str) -> list[dict]:
    """Manifest subs for a segment, or one sub spanning the whole audio if missing."""
    subs = entry.get("subs") or []
    if subs:
        return subs
    return [{"start": 0.0, "end": float(entry["duration"]), "text": text}]


def build_cues(cfg: dict, shots: dict, manifest: dict) -> list[tuple[float, float, str]]:
    """All SRT cues (absolute seconds) in timeline order."""
    max_chars = int(cfg["subtitle_max_chars_per_line"])
    texts = {s["id"]: s["text"] for c in shots["chapters"] for s in c["segments"]}
    cues: list[tuple[float, float, str]] = []
    for item in build_timeline(cfg, shots, manifest):
        if item.kind != "segment":
            continue
        entry = manifest["segments"][item.segment_id]
        for sub in segment_subs(entry, texts[item.segment_id]):
            start = item.start + float(sub["start"])
            end = max(item.start + float(sub["end"]), start + MIN_CUE_SECONDS)
            cues.extend(split_cue(start, end, sub["text"], max_chars))
    return cues


def render_srt(cues: list[tuple[float, float, str]]) -> str:
    blocks = [
        f"{i}\n{format_timestamp(s, srt=True)} --> {format_timestamp(e, srt=True)}\n{body}\n"
        for i, (s, e, body) in enumerate(cues, 1)
    ]
    return "\n".join(blocks)


def build(project_dir: Path) -> tuple[Path, int, float]:
    """Write full.srt. Returns (path, cue count, last cue end seconds)."""
    project_dir = Path(project_dir)
    cfg = load_project(project_dir)
    shots = load_shots(project_dir)
    cues = build_cues(cfg, shots, load_audio_manifest(project_dir))
    out = project_dir / "06_subs" / "full.srt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_srt(cues), encoding="utf-8")
    return out, len(cues), (cues[-1][1] if cues else 0.0)


def warn_if_stale(project_dir: Path) -> None:
    """Subs come from the manifest; warn when the narration changed after the audio was made."""
    stale = audio_status(project_dir, load_project(project_dir), load_shots(project_dir),
                         load_audio_manifest(project_dir)).stale
    if stale:
        print(f"warning: {len(stale)} segment(s) changed since tts_batch.py ran, so their subtitles "
              f"are out of date: {', '.join(stale[:8])}{' ...' if len(stale) > 8 else ''}; "
              "re-run tts_batch.py then build_subs.py", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="shots + manifest -> 06_subs/full.srt")
    ap.add_argument("project_dir")
    args = ap.parse_args(argv)
    try:
        out, count, last = build(Path(args.project_dir))
        warn_if_stale(Path(args.project_dir))
    except FileNotFoundError as exc:
        print(f"error: missing input file: {exc.filename} (run script_to_shots.py / tts_batch.py first)",
              file=sys.stderr)
        return 2
    except (KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {out}: {count} cues, last cue ends at {format_timestamp(last)}")
    return 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
