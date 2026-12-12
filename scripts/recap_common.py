"""Shared helpers for the recap pipeline: project config, shots, timeline, text and hashing.

Every script imports from here so that the timeline (render, SRT, chapters), the TTS cache hash,
image lookup and sentence splitting have exactly one implementation.
See templates/CONTRACT.md for the data formats.

Timeline model
--------------
Audio is the clock.  The manifest records each segment's exact PCM length (``samples`` at
``SAMPLE_RATE`` Hz, measured by decoding the mp3 with the same ffmpeg pipeline the renderer uses;
``duration`` = samples / SAMPLE_RATE).  ``build_timeline`` accumulates *integer samples*, so a
1000+ segment film has no floating point drift, and ``frames_for`` converts sample boundaries to
video frames with telescoping rounding, so the total frame count is always
``frame_at(total_samples)`` however many segments there are.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SAMPLE_RATE = 48000

DEFAULTS = {
    "aspect": "16:9",
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "voice": "zh-TW-HsiaoChenNeural",
    "tts_engine": "edge-tts",
    "tts_rate": "+0%",
    "target_minutes": 60,
    "segment_max_chars": 60,
    "subtitle_max_chars_per_line": 16,
    "bgm": "",
    "bgm_volume_db": -22,
    "loudness_lufs": -14,
    "chapter_card_seconds": 2.5,
    "segment_gap_seconds": 0.25,
    "pronunciations": {},
}

MOTIONS = ("zoom_in", "zoom_out", "pan_left", "pan_right", "static")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
BOM = "\N{ZERO WIDTH NO-BREAK SPACE}"


def configure_stdio() -> None:
    """Make stdout/stderr UTF-8 (pipes on Windows default to the ANSI code page, e.g. cp950).

    Call from ``if __name__ == "__main__"`` only; unencodable characters become '?'.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def read_text(path: Path) -> str:
    """Read UTF-8 text, tolerating a BOM (Notepad adds one) and CRLF."""
    return Path(path).read_text(encoding="utf-8-sig")


def load_json(path: Path) -> dict:
    return json.loads(read_text(path))


def save_json(path: Path, data: dict) -> None:
    """Write JSON atomically (temp file + replace) so an interrupted run never truncates it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_project(project_dir: Path) -> dict:
    """Return project.json merged over DEFAULTS (missing file -> defaults)."""
    project_dir = Path(project_dir)
    cfg_path = project_dir / "project.json"
    user = load_json(cfg_path) if cfg_path.exists() else {}
    return {**DEFAULTS, "slug": project_dir.name, **user}


def load_shots(project_dir: Path) -> dict:
    return load_json(Path(project_dir) / "03_storyboard" / "shots.json")


def load_audio_manifest(project_dir: Path) -> dict:
    path = Path(project_dir) / "05_audio" / "manifest.json"
    return load_json(path) if path.exists() else {"segments": {}}


def all_segments(shots: dict) -> list[dict]:
    return [seg for ch in shots["chapters"] for seg in ch["segments"]]


def resolve_image(project_dir: Path, seg: dict) -> Path | None:
    """Image for a segment: shots 'image' field, else 04_assets/images/<id>.<ext>."""
    project_dir = Path(project_dir)
    declared = seg.get("image")
    if declared and (project_dir / declared).is_file():
        return project_dir / declared
    for ext in IMAGE_EXTS:
        cand = project_dir / "04_assets" / "images" / f"{seg['id']}{ext}"
        if cand.is_file():
            return cand
    return None


def declared_image_path(project_dir: Path, seg: dict) -> Path:
    """Where an image should live (used by placeholder generation)."""
    declared = seg.get("image")
    if declared:
        return Path(project_dir) / declared
    return Path(project_dir) / "04_assets" / "images" / f"{seg['id']}.png"


# ----------------------------------------------------------------------------- text splitting

SENT_END = "。！？；…!?;"
CLAUSE_END = "，、：,:"
CLOSERS = "」』”’）)" + '"' + "'" + "】》"


def _cut_after(text: str, enders: str) -> list[str]:
    """Cut ``text`` after each run of ``enders`` (plus trailing closing quotes)."""
    pieces: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] in enders:
            while i + 1 < n and text[i + 1] in enders:
                i += 1
            while i + 1 < n and text[i + 1] in CLOSERS:
                i += 1
            pieces.append(text[start : i + 1])
            start = i + 1
        i += 1
    if start < n:
        pieces.append(text[start:])
    return [p for p in pieces if p.strip()]


def split_sentences(text: str) -> list[str]:
    """Split at sentence-final punctuation; punctuation stays with its sentence."""
    return _cut_after(text, SENT_END)


def split_clauses(text: str) -> list[str]:
    """Split at commas AND sentence-final punctuation (finest punctuation split)."""
    return _cut_after(text, SENT_END + CLAUSE_END)


def pack(units: list[str], max_chars: int) -> list[str]:
    """Greedily join consecutive units while the result stays <= max_chars."""
    out: list[str] = []
    buf = ""
    for unit in units:
        if buf and len(buf) + len(unit) > max_chars:
            out.append(buf)
            buf = ""
        buf += unit
    if buf:
        out.append(buf)
    return out


def sentence_pieces(text: str, max_chars: int) -> list[str]:
    """One piece per sentence; an over-long sentence is comma-packed to max_chars."""
    out: list[str] = []
    for sent in split_sentences(text):
        out.extend([sent] if len(sent) <= max_chars else pack(split_clauses(sent), max_chars))
    return out


def chunk_text(text: str, max_chars: int) -> list[str]:
    """Split a paragraph into segments of <= max_chars without cutting sentences."""
    units: list[str] = []
    for sent in split_sentences(text):
        units.extend([sent] if len(sent) <= max_chars else split_clauses(sent))
    return pack(units, max_chars)


# ----------------------------------------------------------------------------- pronunciation / hash


def apply_pronunciations(text: str, mapping: dict[str, str]) -> tuple[str, list[int]]:
    """Replace keys in ``text`` (longest key first); also return orig-index -> replaced-index map.

    The map has len(text)+1 entries so span ends can be translated too.
    """
    keys = sorted((k for k in mapping if k), key=len, reverse=True)
    out: list[str] = []
    out_len = 0
    index_map: list[int] = []
    i = 0
    while i < len(text):
        key = next((k for k in keys if text.startswith(k, i)), None)
        if key is None:
            index_map.append(out_len)
            out.append(text[i])
            out_len += 1
            i += 1
            continue
        rep = mapping[key]
        for j in range(len(key)):
            index_map.append(out_len + round(len(rep) * j / len(key)))
        out.append(rep)
        out_len += len(rep)
        i += len(key)
    index_map.append(out_len)
    return "".join(out), index_map


def text_hash(voice: str, rate: str, spoken_text: str) -> str:
    """TTS cache key: sha1(voice + rate + pronunciation-replaced text)."""
    return hashlib.sha1((voice + rate + spoken_text).encode("utf-8")).hexdigest()


def expected_text_hash(cfg: dict, text: str) -> str:
    """The text_hash a manifest entry must carry for this segment text under this config."""
    spoken, _ = apply_pronunciations(text, cfg.get("pronunciations") or {})
    return text_hash(cfg["voice"], cfg["tts_rate"], spoken)


@dataclass(frozen=True)
class AudioStatus:
    missing: list[str]  # no manifest entry
    stale: list[str]  # text_hash differs (text / voice / rate / pronunciations changed)
    nofile: list[str]  # entry exists but the mp3 is gone

    @property
    def ok(self) -> bool:
        return not (self.missing or self.stale or self.nofile)


def audio_status(project_dir: Path, cfg: dict, shots: dict, manifest: dict) -> AudioStatus:
    """Compare every segment with its manifest entry (shared by render and qa_check)."""
    audio = manifest.get("segments", {})
    missing, stale, nofile = [], [], []
    for seg in all_segments(shots):
        entry = audio.get(seg["id"])
        if entry is None:
            missing.append(seg["id"])
            continue
        if entry.get("text_hash") != expected_text_hash(cfg, seg["text"]):
            stale.append(seg["id"])
        if not (Path(project_dir) / entry.get("file", "")).is_file():
            nofile.append(seg["id"])
    return AudioStatus(missing, stale, nofile)


# ----------------------------------------------------------------------------- timeline


@dataclass(frozen=True)
class TimelineItem:
    kind: str  # "chapter_card" | "segment"
    chapter_id: str
    segment_id: str | None
    start: float
    duration: float
    start_sample: int = -1  # exact integer position at SAMPLE_RATE (-1: derive from floats)
    end_sample: int = -1

    @property
    def end(self) -> float:
        return self.start + self.duration

    @property
    def sample_span(self) -> tuple[int, int]:
        if self.start_sample >= 0 and self.end_sample >= 0:
            return self.start_sample, self.end_sample
        return round(self.start * SAMPLE_RATE), round(self.end * SAMPLE_RATE)


def to_samples(seconds: float) -> int:
    return int(round(float(seconds) * SAMPLE_RATE))


def entry_samples(entry: dict) -> int:
    """Exact PCM length of a manifest entry; legacy entries fall back to the rounded duration."""
    samples = entry.get("samples")
    return int(samples) if samples else to_samples(entry["duration"])


def build_timeline(cfg: dict, shots: dict, manifest: dict) -> list[TimelineItem]:
    """Lay out chapter cards and segments back to back (integer-sample arithmetic).

    A segment occupies its audio length plus the inter-segment gap.
    Raises KeyError if a segment has no audio in the manifest and ValueError on duplicate ids.
    """
    card = to_samples(cfg["chapter_card_seconds"])
    gap = to_samples(cfg["segment_gap_seconds"])
    audio = manifest.get("segments", {})
    items: list[TimelineItem] = []
    seen: set[str] = set()
    pos = 0

    def add(kind: str, cid: str, sid: str | None, length: int) -> None:
        nonlocal pos
        items.append(TimelineItem(kind, cid, sid, pos / SAMPLE_RATE, length / SAMPLE_RATE,
                                  pos, pos + length))
        pos += length

    for chapter in shots["chapters"]:
        if card > 0:
            add("chapter_card", chapter["id"], None, card)
        for seg in chapter["segments"]:
            sid = seg["id"]
            if sid in seen:
                raise ValueError(f"duplicate segment id {sid!r} in shots.json")
            seen.add(sid)
            if sid not in audio:
                raise KeyError(f"no audio for segment {sid}; run tts_batch.py first")
            add("segment", chapter["id"], sid, entry_samples(audio[sid]) + gap)
    return items


def frame_at(sample: int, fps: int) -> int:
    """Video frame index of a sample position (exact integer arithmetic, ties round up)."""
    return (2 * sample * fps + SAMPLE_RATE) // (2 * SAMPLE_RATE)


def frames_for(item: TimelineItem, fps: int) -> int:
    """Frame count of an item; telescoping rounding keeps the total drift-free."""
    start, end = item.sample_span
    return max(1, frame_at(end, fps) - frame_at(start, fps))


def samples_for(frames: int, fps: int) -> int:
    """Audio samples spanned by ``frames`` video frames."""
    return int(round(frames * SAMPLE_RATE / fps))


# ----------------------------------------------------------------------------- timestamps / srt


def format_timestamp(seconds: float, srt: bool = False) -> str:
    """SRT: HH:MM:SS,mmm ; YouTube chapters: M:SS or H:MM:SS."""
    if srt:
        ms = int(round(seconds * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_SRT_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    """Parse SRT text into (start, end, body) cues; tolerant of BOM, CRLF and missing indexes."""
    cues: list[tuple[float, float, str]] = []
    normalized = text.lstrip(BOM).replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", normalized):
        lines = block.strip("\n").split("\n")
        for i, line in enumerate(lines):
            m = _SRT_TIME.search(line)
            if not m:
                continue
            g = [int(x) for x in m.groups()]
            start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
            end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
            cues.append((start, end, "\n".join(lines[i + 1 :]).strip()))
            break
    return cues
