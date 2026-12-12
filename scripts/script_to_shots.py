"""Parse 02_script/script.md into 03_storyboard/shots.json.

Usage:
    python script_to_shots.py <project_dir> [--force]

Rules (see templates/CONTRACT.md):
  * ``# `` lines are the title (not narrated); ``## `` opens a chapter.
  * ``<!-- image: ... -->`` applies to the next segment's image_prompt;
    other HTML comments (``note:`` ...) are ignored.
  * A paragraph (blank-line separated) never shares a segment with the next
    one.  Inside a paragraph, sentences (ending in 。！？；…) are accumulated up
    to ``segment_max_chars`` without cutting a sentence; a single sentence that
    is too long is cut at commas.
  * Image groups: a paragraph without an image comment reuses the image path of the segment
    that carries the previous image comment (a chapter start without a comment opens its own
    group).  ``--no-group`` gives every segment its own image path instead.
  * ``### `` (and deeper) heading lines are never narrated, like the ``# `` title.
  * An existing shots.json is merged: segments whose text is unchanged keep their
    image / image_prompt / motion / source / source_ref (``--force`` overwrites).

The sentence-splitting helpers live in recap_common (shared with tts_batch.py / build_subs.py)
and are re-exported here.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from recap_common import (  # noqa: E402,F401
    CLAUSE_END,
    CLOSERS,
    MOTIONS,
    SENT_END,
    chunk_text,
    configure_stdio,
    load_json,
    load_project,
    pack,
    read_text,
    save_json,
    sentence_pieces,
    split_clauses,
    split_sentences,
)

ROTATING_MOTIONS = tuple(m for m in MOTIONS if m != "static")
CHARS_PER_MINUTE = 250  # measured: edge-tts zh-TW at +0% speaks about 254 chars/min
PRESERVED_FIELDS = ("image", "image_prompt", "motion", "source", "source_ref")
_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_DIRECTIVE_RE = re.compile(r"^\s*(\w+)\s*:\s*(.*?)\s*$", re.DOTALL)


class ScriptError(ValueError):
    """Raised for unusable script input."""


# --------------------------------------------------------------------------
# Script parsing
# --------------------------------------------------------------------------

def _join_lines(lines: list[str]) -> str:
    """Join wrapped lines; a space is kept only between two ASCII alphanumerics."""
    out = ""
    for line in lines:
        line = line.strip()
        if out and out[-1].isascii() and out[-1].isalnum() and line[:1].isascii() and line[:1].isalnum():
            out += " "
        out += line
    return out


class _Parser:
    def __init__(self) -> None:
        self.chapters: list[dict] = []
        self.lines: list[str] = []
        self.pending_image = ""
        self.warnings: list[str] = []

    def _ensure_chapter(self) -> dict:
        if not self.chapters:
            self.warnings.append("narration before the first '## ' heading; placed in chapter '開場'")
            self.chapters.append({"title": "開場", "paragraphs": []})
        return self.chapters[-1]

    def flush_paragraph(self) -> None:
        if not self.lines:
            return
        text = _join_lines(self.lines)
        self.lines = []
        chapter = self._ensure_chapter()
        chapter["paragraphs"].append({"text": text, "image_prompt": self.pending_image})
        self.pending_image = ""

    def feed_text(self, chunk: str) -> None:
        for raw in chunk.splitlines():
            line = raw.strip()
            if not line:
                self.flush_paragraph()
            elif line.startswith("## "):
                self.flush_paragraph()
                self.chapters.append({"title": line[3:].strip(), "paragraphs": []})
            elif re.match(r"#+(\s|$)", line):
                self.flush_paragraph()  # '# ' title and '### ' sub-headings: never narrated
            elif line.startswith("#"):
                self.warnings.append(f"line starts with '#' but has no space after it, narrated as-is: {line[:30]}")
                self.lines.append(line)
            else:
                self.lines.append(line)

    def feed_comment(self, body: str) -> None:
        match = _DIRECTIVE_RE.match(body)
        if match and match.group(1).lower() == "image":
            self.flush_paragraph()
            self.pending_image = " ".join(match.group(2).split())


def parse_script(text: str) -> tuple[list[dict], list[str]]:
    """Return ([{title, paragraphs:[{text, image_prompt}]}], warnings)."""
    parser = _Parser()
    pos = 0
    for m in _COMMENT_RE.finditer(text):
        parser.feed_text(text[pos : m.start()])
        parser.feed_comment(m.group(1))
        pos = m.end()
    parser.feed_text(text[pos:])
    parser.flush_paragraph()
    return parser.chapters, parser.warnings


# --------------------------------------------------------------------------
# Shots building / merging
# --------------------------------------------------------------------------

def build_shots(slug: str, chapters: list[dict], max_chars: int, group: bool = True) -> dict:
    """Create a fresh shots dict with default image paths and rotating motions.

    With ``group`` a paragraph that has no image comment shares the image path of the segment
    carrying the previous comment (reset at every chapter start); otherwise each segment gets
    an image path of its own.
    """
    out_chapters = []
    counter = 0
    for ci, chapter in enumerate(chapters, 1):
        cid = f"ch{ci:02d}"
        segments: list[dict] = []
        group_image = ""
        for para in chapter["paragraphs"]:
            opens_group = bool(para["image_prompt"]) or not group_image
            for k, piece in enumerate(chunk_text(para["text"], max_chars)):
                sid = f"{cid}_s{len(segments) + 1:03d}"
                own_image = f"04_assets/images/{sid}.png"
                if k == 0 and opens_group:
                    group_image = own_image
                segments.append({
                    "id": sid,
                    "text": piece,
                    "image": group_image if group else own_image,
                    "image_prompt": para["image_prompt"] if k == 0 else "",
                    "motion": ROTATING_MOTIONS[counter % len(ROTATING_MOTIONS)],
                    "source": "ai",
                    "source_ref": "",
                })
                counter += 1
        out_chapters.append({"id": cid, "title": chapter["title"], "segments": segments})
    return {"version": 1, "project": slug, "chapters": out_chapters}


def merge_existing(new: dict, old: dict) -> int:
    """Copy preserved fields from ``old`` segments with identical text. Returns count."""
    pool: dict[str, list[dict]] = {}
    for chapter in old.get("chapters", []):
        for seg in chapter.get("segments", []):
            pool.setdefault(seg.get("text", ""), []).append(seg)
    kept = 0
    for chapter in new["chapters"]:
        for seg in chapter["segments"]:
            candidates = pool.get(seg["text"])
            if not candidates:
                continue
            prev = candidates.pop(0)
            fresh_prompt = seg["image_prompt"]
            for field in PRESERVED_FIELDS:
                if field in prev:
                    seg[field] = prev[field]
            if fresh_prompt:
                seg["image_prompt"] = fresh_prompt  # explicit script comment wins
            kept += 1
    return kept


def summarize(shots: dict) -> dict:
    segs = [s for c in shots["chapters"] for s in c["segments"]]
    chars = sum(len(s["text"]) for s in segs)
    return {
        "chapters": len(shots["chapters"]),
        "segments": len(segs),
        "images": len({seg.get("image") for seg in segs}),
        "chars": chars,
        "minutes": chars / CHARS_PER_MINUTE,
    }


def convert(project_dir: Path, force: bool = False,
            group: bool = True) -> tuple[dict, int, list[str]]:
    """Run the whole conversion. Returns (shots, kept_count, warnings)."""
    project_dir = Path(project_dir)
    script_path = project_dir / "02_script" / "script.md"
    if not script_path.is_file():
        raise ScriptError(f"script not found: {script_path}")
    cfg = load_project(project_dir)
    chapters, warnings = parse_script(read_text(script_path))
    if not chapters or not any(c["paragraphs"] for c in chapters):
        raise ScriptError(f"no narration found in {script_path} (need '## ' chapters with text)")
    shots = build_shots(cfg["slug"], chapters, int(cfg["segment_max_chars"]), group)
    out_path = project_dir / "03_storyboard" / "shots.json"
    kept = 0
    if out_path.exists() and not force:
        kept = merge_existing(shots, load_json(out_path))
    save_json(out_path, shots)
    return shots, kept, warnings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="script.md -> shots.json")
    ap.add_argument("project_dir")
    ap.add_argument("--force", action="store_true", help="overwrite existing shots.json without merging")
    ap.add_argument("--no-group", action="store_true",
                    help="give every segment its own image path (default: paragraphs without an "
                         "image comment share the previous comment's image)")
    args = ap.parse_args(argv)
    try:
        shots, kept, warnings = convert(Path(args.project_dir), args.force, not args.no_group)
    except (ScriptError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    info = summarize(shots)
    print(f"chapters: {info['chapters']}  segments: {info['segments']}  images: {info['images']}  chars: {info['chars']}  "
          f"est. duration: {info['minutes']:.1f} min (@{CHARS_PER_MINUTE} chars/min)")
    if kept:
        print(f"preserved fields for {kept} existing segment(s)")
    return 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
