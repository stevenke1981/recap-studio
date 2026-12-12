"""Batch TTS (edge-tts) for every segment in shots.json.

Usage:
    python tts_batch.py <project_dir> [--only ch01[,ch02]] [--concurrency 4] [--force]
                        [--boundary WordBoundary|SentenceBoundary]

Writes 05_audio/<segment_id>.mp3 and updates 05_audio/manifest.json:
    {"segments": {id: {"file", "duration", "samples", "text_hash", "boundary",
                       "subs": [{start,end,text}]}}}

* ``samples`` is the exact length of the segment after decoding to 48 kHz stereo PCM (the very
  decode render.py uses); ``duration`` = samples / 48000.  The renderer and the subtitle / chapter
  timeline are built from these integers, so they cannot disagree about audio length.
* Pronunciation replacements (project.json "pronunciations") apply only to the text sent to TTS;
  subtitles keep the original text.
* Cache: text_hash = sha1(voice + rate + replaced text) must match, the mp3 must exist and
  ``boundary`` must equal the requested one (subtitle timing comes from the boundary events,
  which only exist while synthesizing, so changing --boundary re-synthesizes).  Entries written
  by older versions without ``samples`` are only re-measured (no network).
* Default boundary is WordBoundary: sentence events carry one time per sentence and their end
  includes the trailing pause, so comma-level subtitle pieces drift by up to ~0.35 s (measured
  against silence detection); word events stay within ~0.1 s.
* Failures are retried with exponential backoff; failed ids are listed and exit code is 1.
  The manifest is checkpointed every few segments, so an interrupted long run resumes cheaply.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ffmpeg_utils import FfmpegError, pcm_sample_count  # noqa: E402
from recap_common import (  # noqa: E402,F401
    SAMPLE_RATE,
    apply_pronunciations,
    configure_stdio,
    load_audio_manifest,
    load_project,
    load_shots,
    save_json,
    sentence_pieces,
    text_hash,
)

TICKS_PER_SECOND = 10_000_000  # edge-tts offsets are in 100 ns units
MAX_EVENT_GAP_CHARS = 8  # max unmatched chars allowed between consecutive boundary events
RETRIES = 3
TRAILING_PAUSE_CHARS = "。！？；…!?;，、：,:」』”’）)" + chr(34) + chr(39) + " 　"
BACKOFF_BASE_SECONDS = 1.0
DEFAULT_BOUNDARY = "WordBoundary"
LEGACY_BOUNDARY = "WordBoundary"  # entries without a 'boundary' key were made with this
CHECKPOINT_EVERY = 25


class TtsError(RuntimeError):
    """Configuration or environment problem (not a per-segment failure)."""


# --------------------------------------------------------------------------
# Subtitle timing
# --------------------------------------------------------------------------

def build_anchors(spoken: str, events: list[dict], duration: float) -> list[tuple[int, float]]:
    """Map boundary events to (char position in ``spoken``, time) anchors.

    Events whose text cannot be located (near the cursor) are skipped.  Returns []
    when nothing usable was found so the caller falls back to even splitting.
    """
    anchors: list[tuple[int, float]] = []
    cursor = 0
    for ev in events:
        word = str(ev.get("text", "")).strip()
        if not word:
            continue
        idx = spoken.find(word, cursor)
        if idx < 0 or idx - cursor > MAX_EVENT_GAP_CHARS:
            continue
        start, end = float(ev["start"]), float(ev["end"])
        last_t = anchors[-1][1] if anchors else 0.0
        start = max(start, last_t)
        anchors.append((idx, start))
        anchors.append((idx + len(word), max(end, start)))
        cursor = idx + len(word)
    if not anchors:
        return []
    if anchors[0][0] > 0:
        anchors.insert(0, (0, 0.0))
    if anchors[-1][0] < len(spoken):
        anchors.append((len(spoken), max(duration, anchors[-1][1])))
    return anchors


def time_at(anchors: list[tuple[int, float]], pos: int, is_end: bool) -> float:
    """Interpolate the time at char position ``pos``.

    At a position shared by two anchors (end of one word, start of the next) a span
    start takes the later one and a span end takes the earlier one.
    """
    positions = [a[0] for a in anchors]
    if is_end:
        i = bisect.bisect_left(positions, pos)
        if i >= len(anchors):
            return anchors[-1][1]
        if positions[i] == pos or i == 0:
            return anchors[i][1]
        lo, hi = anchors[i - 1], anchors[i]
    else:
        j = bisect.bisect_right(positions, pos) - 1
        if j < 0:
            return anchors[0][1]
        if positions[j] == pos or j + 1 >= len(anchors):
            return anchors[j][1]
        lo, hi = anchors[j], anchors[j + 1]
    frac = (pos - lo[0]) / (hi[0] - lo[0])
    return lo[1] + (hi[1] - lo[1]) * frac


def even_subs(pieces: list[str], duration: float) -> list[dict]:
    """Split [0, duration] across pieces in proportion to their char counts."""
    total = sum(len(p) for p in pieces) or 1
    subs, t = [], 0.0
    for piece in pieces:
        end = t + duration * len(piece) / total
        subs.append({"start": round(t, 3), "end": round(end, 3), "text": piece})
        t = end
    return subs


def make_subs(text: str, spoken: str, index_map: list[int], events: list[dict],
              duration: float, max_chars: int) -> list[dict]:
    """Subtitle pieces (original text) with segment-relative times."""
    pieces = [p.strip() for p in sentence_pieces(text, max_chars)]
    pieces = [p for p in pieces if p]
    if not pieces:
        return []
    anchors = build_anchors(spoken, events, duration)
    if not anchors:
        return even_subs(pieces, duration)
    subs, pos = [], 0
    for piece in pieces:
        a = text.find(piece, pos)
        a = pos if a < 0 else a
        b = a + len(piece)
        pos = b
        spoken_end = a + len(piece.rstrip(TRAILING_PAUSE_CHARS))  # end time = last spoken char
        start = time_at(anchors, index_map[a], is_end=False)
        end = max(time_at(anchors, index_map[max(spoken_end, a)], is_end=True), start)
        subs.append({"start": round(start, 3), "end": round(min(end, max(duration, start)), 3), "text": piece})
    return subs



# --------------------------------------------------------------------------
# edge-tts / ffmpeg wrappers (mocked in tests)
# --------------------------------------------------------------------------

async def synthesize(text: str, voice: str, rate: str, boundary: str) -> tuple[bytes, list[dict]]:
    """Return (mp3 bytes, boundary events) from edge-tts.

    Events: {"start": sec, "end": sec, "text": str} for Word/SentenceBoundary chunks.
    """
    try:
        import edge_tts
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise TtsError("edge-tts is not installed for this Python (pip install edge-tts)") from exc
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary=boundary)
    audio = bytearray()
    events: list[dict] = []
    async for chunk in comm.stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
        elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
            start = chunk["offset"] / TICKS_PER_SECOND
            events.append({"start": start, "end": start + chunk["duration"] / TICKS_PER_SECOND,
                           "text": chunk["text"]})
    if not audio:
        raise RuntimeError("edge-tts returned no audio")
    return bytes(audio), events


def measure_samples(path: Path) -> int:
    """Exact 48 kHz stereo sample count of an audio file (same decode as render.py)."""
    try:
        return pcm_sample_count(path)
    except FfmpegError as exc:
        if "not found" in str(exc):
            raise TtsError("ffmpeg not found on PATH (install ffmpeg)") from exc
        raise RuntimeError(str(exc)) from exc


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def select_segments(shots: dict, only: str | None) -> list[dict]:
    """Segments to process, optionally restricted to chapter ids (comma separated)."""
    wanted = {s.strip() for s in only.split(",") if s.strip()} if only else None
    known = [c["id"] for c in shots["chapters"]]
    if wanted and not wanted <= set(known):
        raise TtsError(f"unknown chapter(s) {sorted(wanted - set(known))}; available: {known}")
    return [s for c in shots["chapters"] if wanted is None or c["id"] in wanted for s in c["segments"]]


def plan_action(entry: dict | None, want_hash: str, boundary: str, project_dir: Path,
                force: bool) -> str:
    """Return skip, measure (decode only, no network) or synthesize for one segment."""
    if force or not entry or entry.get("text_hash") != want_hash:
        return "synthesize"
    if not (project_dir / entry.get("file", "")).is_file():
        return "synthesize"
    if entry.get("boundary", LEGACY_BOUNDARY) != boundary:
        return "synthesize"
    return "skip" if entry.get("samples") else "measure"


async def _with_retry(factory, retries: int, backoff: float):
    for attempt in range(retries + 1):
        try:
            return await factory()
        except TtsError:
            raise
        except Exception:
            if attempt == retries:
                raise
            await asyncio.sleep(backoff * (2 ** attempt))


def _duration(samples: int) -> float:
    return round(samples / SAMPLE_RATE, 6)  # under one sample of rounding: round(d*48000) == samples


async def _render_segment(seg: dict, cfg: dict, project_dir: Path, args: dict) -> dict:
    spoken, index_map = apply_pronunciations(seg["text"], cfg["pronunciations"])
    rel = f"05_audio/{seg['id']}.mp3"
    target = project_dir / rel
    audio, events = await _with_retry(
        lambda: synthesize(spoken, cfg["voice"], cfg["tts_rate"], args["boundary"]),
        args["retries"], args["backoff"])
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".mp3.part")
    tmp.write_bytes(audio)
    os.replace(tmp, target)
    samples = await asyncio.to_thread(measure_samples, target)
    duration = _duration(samples)
    subs = make_subs(seg["text"], spoken, index_map, events, duration,
                     int(cfg["subtitle_max_chars_per_line"]) * 2)
    return {"file": rel, "duration": duration, "samples": samples,
            "text_hash": text_hash(cfg["voice"], cfg["tts_rate"], spoken),
            "boundary": args["boundary"], "subs": subs}


async def _remeasure_segment(entry: dict, project_dir: Path) -> dict:
    """Add exact samples to an older entry without touching the network."""
    samples = await asyncio.to_thread(measure_samples, project_dir / entry["file"])
    duration = _duration(samples)
    subs = [{**s, "end": round(min(float(s["end"]), duration), 3)} for s in entry.get("subs", [])]
    return {**entry, "duration": duration, "samples": samples, "subs": subs}


async def run_tts(project_dir: Path, only: str | None = None, concurrency: int = 4,
                  force: bool = False, boundary: str = DEFAULT_BOUNDARY,
                  retries: int = RETRIES, backoff: float = BACKOFF_BASE_SECONDS) -> dict:
    """Generate missing/changed audio.

    Returns {"done": [...], "skipped": [...], "remeasured": [...], "failed": {...}}.
    """
    project_dir = Path(project_dir)
    cfg = load_project(project_dir)
    if cfg["tts_engine"] != "edge-tts":
        raise TtsError(f"tts_engine '{cfg['tts_engine']}' is not supported here (only edge-tts)")
    shots = load_shots(project_dir)
    manifest = load_audio_manifest(project_dir)
    entries = manifest.setdefault("segments", {})
    result = {"done": [], "skipped": [], "remeasured": [], "failed": {}}
    todo: list[tuple[str, dict]] = []
    for seg in select_segments(shots, only):
        spoken, _ = apply_pronunciations(seg["text"], cfg["pronunciations"])
        want = text_hash(cfg["voice"], cfg["tts_rate"], spoken)
        action = plan_action(entries.get(seg["id"]), want, boundary, project_dir, force)
        if action == "skip":
            result["skipped"].append(seg["id"])
        else:
            todo.append((action, seg))
    sem = asyncio.Semaphore(max(1, concurrency))
    opts = {"boundary": boundary, "retries": retries, "backoff": backoff}
    valid = {s["id"] for c in shots["chapters"] for s in c["segments"]}
    finished = 0

    def checkpoint() -> None:
        manifest["segments"] = {k: v for k, v in entries.items() if k in valid}
        save_json(project_dir / "05_audio" / "manifest.json", manifest)

    async def worker(action: str, seg: dict) -> None:
        nonlocal finished
        async with sem:
            try:
                if action == "measure":
                    entries[seg["id"]] = await _remeasure_segment(entries[seg["id"]], project_dir)
                    result["remeasured"].append(seg["id"])
                else:
                    entries[seg["id"]] = await _render_segment(seg, cfg, project_dir, opts)
                    result["done"].append(seg["id"])
            except TtsError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported per segment
                result["failed"][seg["id"]] = f"{type(exc).__name__}: {exc}"
            finished += 1
            if finished % CHECKPOINT_EVERY == 0:
                checkpoint()
                print(f"  ... {finished}/{len(todo)} segments", flush=True)

    try:
        await asyncio.gather(*(worker(a, s) for a, s in todo))
    finally:
        checkpoint()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="shots.json -> 05_audio/*.mp3 + manifest.json")
    ap.add_argument("project_dir")
    ap.add_argument("--only", help="chapter id(s), comma separated, e.g. ch01")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--force", action="store_true", help="regenerate even if the hash matches")
    ap.add_argument("--boundary", choices=["WordBoundary", "SentenceBoundary"],
                    default=DEFAULT_BOUNDARY,
                    help="subtitle timing events (default: %(default)s, the more precise one). "
                         "The boundary is cached per segment: changing it re-synthesizes the "
                         "affected segments (no --force needed).")
    args = ap.parse_args(argv)
    try:
        res = asyncio.run(run_tts(Path(args.project_dir), args.only, args.concurrency,
                                  args.force, args.boundary, RETRIES, BACKOFF_BASE_SECONDS))
    except (TtsError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"generated: {len(res['done'])}  skipped (cached): {len(res['skipped'])}  "
          f"re-measured: {len(res['remeasured'])}  failed: {len(res['failed'])}")
    for sid, msg in sorted(res["failed"].items()):
        print(f"FAILED {sid}: {msg}", file=sys.stderr)
    return 1 if res["failed"] else 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
