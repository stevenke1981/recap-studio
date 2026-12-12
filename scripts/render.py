"""Render a recap project to video: clips -> chapter files -> BGM/ducking/loudnorm -> final.mp4.

Usage:
    python render.py <project_dir> [--chapter ch01] [--preview] [--no-subs] [--no-bgm]
                     [--nvenc] [--jobs N] [--force] [--skip-checks]

Pipeline (ffmpeg CLI only, frame-exact):
  * every timeline item (chapter card / segment) becomes a video-only clip, subtitles burned in,
    whose frame count is frame_at(end) - frame_at(start) on the integer-sample timeline, so
    rounding never accumulates;
  * its audio is a PCM wav padded / trimmed to exactly the sample count of those frames;
  * per chapter the clips are concat-copied and muxed (lossless ALAC audio) into
    07_render/chapters/<id>.mp4 -- these are the only video encodes;
  * chapters are concat-copied (video stream copy), BGM is looped and ducked by the narration
    (sidechaincompress), loudness is normalised with two-pass loudnorm -> 07_render/final.mp4.
Chapter files are skipped when the hash of their inputs + settings (+ their subtitle cues) is
unchanged, so editing one chapter's text or image re-renders only that chapter.

Module layout: recap_common (timeline), ffmpeg_utils (subprocess / probing), render_audio,
render_video, render_cards (Pillow cards); this file holds caching, orchestration and the CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from bisect import bisect_left
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ffmpeg_utils import (  # noqa: E402,F401
    FfmpegError,
    ffprobe_duration,
    parse_loudnorm_json,
    run_cmd,
    tail_lines,
)
from recap_common import (  # noqa: E402,F401
    MOTIONS,
    SAMPLE_RATE,
    TimelineItem,
    audio_status,
    build_timeline,
    configure_stdio,
    declared_image_path,
    format_timestamp,
    frame_at,
    frames_for,
    load_audio_manifest,
    load_project,
    load_shots,
    parse_srt,
    read_text,
    resolve_image,
    samples_for,
)
from render_audio import (  # noqa: E402,F401
    BGM_LIFT_DB,
    TRIM_WARN_SAMPLES,
    audio_graph,
    loudnorm_filter,
    segment_wav,
    write_silence,
)
from render_cards import (  # noqa: E402,F401
    find_font,
    gradient_background,
    make_card_image,
    split_chapter_title,
    wrap_text,
)
from render_video import (  # noqa: E402,F401
    CARD_ZOOM_AMOUNT,
    ZOOM_AMOUNT,
    Settings,
    encoder_args,
    escape_filter_path,
    fit_filter,
    make_settings,
    motion_expressions,
    pick_motion,
    segment_video_cmd,
    subtitles_filter,
    video_filter,
)

RENDER_VERSION = 2  # 2: subtitles burned into clips, integer-sample timeline
MIN_CUE_SECONDS = 0.02
PROGRESS_EVERY = 25
RenderError = FfmpegError

Cue = tuple[float, float, str]  # start, end, text


# ----------------------------------------------------------------------------- specs & caching


@dataclass(frozen=True)
class ItemSpec:
    item: TimelineItem
    frames: int
    samples: int
    motion: str
    image: Path | None  # None for chapter cards
    audio: Path | None  # None for chapter cards
    title: str = ""
    cues: tuple[Cue, ...] = ()  # subtitles relative to this clip's first frame
    expected_samples: int | None = None  # manifest 'samples' (audio decode must agree)


@dataclass
class Context:
    project_dir: Path
    cfg: dict
    shots: dict
    manifest: dict
    settings: Settings
    out_dir: Path  # chapter mp4 directory
    jobs: int
    force: bool
    cues: list[Cue] | None = None  # absolute-time SRT cues, sorted by start (None: no subtitles)


def file_signature(path: Path | None) -> list:
    if path is None:
        return []
    st = path.stat()
    return [path.name, st.st_mtime_ns, st.st_size]


def chapter_fingerprint(s: Settings, title: str, specs: list[ItemSpec]) -> str:
    """Hash of everything that influences a chapter clip (inputs mtime/size, cues, settings)."""
    payload = {
        "v": RENDER_VERSION,
        "settings": [s.width, s.height, s.fps, s.preview, s.nvenc, s.fit, s.oversample],
        "title": title,
        "items": [
            [sp.item.kind, sp.item.segment_id, sp.frames, sp.samples, sp.motion,
             file_signature(sp.image), file_signature(sp.audio), [list(c) for c in sp.cues]]
            for sp in specs
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()


def is_up_to_date(mp4: Path, hash_file: Path, fingerprint: str) -> bool:
    if not (mp4.is_file() and hash_file.is_file()):
        return False
    return hash_file.read_text(encoding="utf-8").strip() == fingerprint


def cues_for_item(cues: list[Cue], starts: list[float], item: TimelineItem, fps: int,
                  max_len: float) -> tuple[Cue, ...]:
    """Cues overlapping ``item``, clipped and re-based to the clip's first frame.

    The clip's first frame sits at frame_at(start)/fps in the final video (not at the exact
    item.start), so cues are re-based on that to stay aligned with the global SRT.
    """
    start_s, _ = item.sample_span
    base = frame_at(start_s, fps) / fps
    clip_end = base + frames_for(item, fps) / fps
    lo = bisect_left(starts, base - max_len)
    hi = bisect_left(starts, clip_end)
    out = []
    for cs, ce, text in cues[lo:hi]:
        rel_start, rel_end = max(0.0, cs - base), min(clip_end - base, ce - base)
        if rel_end - rel_start >= MIN_CUE_SECONDS and text:
            out.append((round(rel_start, 3), round(rel_end, 3), text))
    return tuple(out)


def build_specs(ctx: Context, chapter: dict, items: list[TimelineItem]) -> list[ItemSpec]:
    s = ctx.settings
    segs = {seg["id"]: (i, seg) for i, seg in enumerate(chapter["segments"])}
    cues = ctx.cues or []
    starts = [c[0] for c in cues]
    max_len = max((c[1] - c[0] for c in cues), default=0.0)
    specs, missing = [], []
    for item in items:
        frames = frames_for(item, s.fps)
        samples = samples_for(frames, s.fps)
        if item.kind == "chapter_card":
            specs.append(ItemSpec(item, frames, samples, "zoom_in", None, None, chapter["title"]))
            continue
        idx, seg = segs[item.segment_id]
        image = resolve_image(ctx.project_dir, seg)
        entry = ctx.manifest["segments"][seg["id"]]
        audio = ctx.project_dir / entry["file"]
        if image is None or not audio.is_file():
            missing.append(f"{seg['id']}: " + ("image " if image is None else "")
                           + ("audio" if not audio.is_file() else ""))
            continue
        specs.append(ItemSpec(item, frames, samples, pick_motion(seg, idx), image, audio, "",
                              cues_for_item(cues, starts, item, s.fps, max_len) if cues else (),
                              entry.get("samples")))
    if missing:
        raise RenderError("missing inputs (run make_placeholders.py / tts_batch.py):\n  "
                          + "\n  ".join(missing[:15]) + ("\n  ..." if len(missing) > 15 else ""))
    return specs


# ----------------------------------------------------------------------------- chapter render


def write_clip_srt(cues: tuple[Cue, ...], path: Path) -> None:
    blocks = [f"{i}\n{format_timestamp(a, srt=True)} --> {format_timestamp(b, srt=True)}\n{text}\n"
              for i, (a, b, text) in enumerate(cues, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8")


def render_item(ctx: Context, spec: ItemSpec, tmp: Path, n: int) -> tuple[Path, Path, list[str]]:
    """Render one clip + its exact-length wav; returns (video, audio, warnings)."""
    s = ctx.settings
    video, audio = tmp / f"{n:05d}.mp4", tmp / f"{n:05d}.wav"
    warnings: list[str] = []
    srt_name = None
    if spec.cues:
        srt_name = f"{n:05d}.srt"
        write_clip_srt(spec.cues, tmp / srt_name)
    if spec.image is None:
        card = make_card_image(spec.title, s.width, s.height, tmp / f"{n:05d}_card.png")
        cmd = segment_video_cmd(s, card, spec.motion, spec.frames, video, CARD_ZOOM_AMOUNT)
        write_silence(audio, spec.samples)
    else:
        sid = spec.item.segment_id
        cmd = segment_video_cmd(s, spec.image, spec.motion, spec.frames, video, ZOOM_AMOUNT, srt_name)
        res = segment_wav(spec.audio, spec.samples, audio)
        if res.trimmed > TRIM_WARN_SAMPLES:
            warnings.append(f"{sid}: speech cut by {res.trimmed / SAMPLE_RATE:.2f}s "
                            "(audio longer than its timeline slot; re-run tts_batch.py)")
        if spec.expected_samples is not None and res.decoded != spec.expected_samples:
            warnings.append(f"{sid}: decoded {res.decoded} samples but manifest says "
                            f"{spec.expected_samples} (audio replaced? re-run tts_batch.py)")
    run_cmd(cmd, f"video {spec.item.segment_id or 'chapter card'}", cwd=tmp)
    return video, audio, warnings


def concat_list(paths: list[Path], list_file: Path) -> Path:
    """ffmpeg concat-demuxer list (a quote inside a path is escaped as quote-backslash-quote-quote)."""
    q = chr(39)
    esc = q + chr(92) + q + q
    lines = ["file " + q + p.resolve().as_posix().replace(q, esc) + q for p in paths]
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return list_file


def mux_chapter(videos: list[Path], audios: list[Path], tmp: Path, out: Path) -> None:
    vlist = concat_list(videos, tmp / "video.txt")
    alist = concat_list(audios, tmp / "audio.txt")
    part = out.with_name(out.stem + ".part.mp4")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "concat", "-safe", "0", "-i", str(vlist),
           "-f", "concat", "-safe", "0", "-i", str(alist),
           "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "alac", str(part)]
    run_cmd(cmd, f"mux {out.stem}")
    os.replace(part, out)


def run_clips(ctx: Context, cid: str, specs: list[ItemSpec], tmp: Path) -> list:
    """Render all clips of a chapter in parallel; abort the queue on the first failure."""
    results: list = [None] * len(specs)
    done = 0
    with ThreadPoolExecutor(max_workers=ctx.jobs) as pool:
        futures = {pool.submit(render_item, ctx, sp, tmp, i): i for i, sp in enumerate(specs)}
        pending = set(futures)
        while pending:
            finished, pending = wait(pending, return_when=FIRST_EXCEPTION)
            for fut in finished:
                if fut.exception() is not None:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise fut.exception()
                results[futures[fut]] = fut.result()
                done += 1
                if len(specs) > PROGRESS_EVERY and done % PROGRESS_EVERY == 0:
                    print(f"[{cid}] {done}/{len(specs)} clips", flush=True)
    return results


def render_chapter(ctx: Context, chapter: dict, items: list[TimelineItem]) -> Path:
    cid = chapter["id"]
    out, hash_file = ctx.out_dir / f"{cid}.mp4", ctx.out_dir / f"{cid}.hash"
    specs = build_specs(ctx, chapter, items)
    fingerprint = chapter_fingerprint(ctx.settings, chapter["title"], specs)
    if not ctx.force and is_up_to_date(out, hash_file, fingerprint):
        print(f"[{cid}] up to date, skipped")
        return out
    t0 = time.time()
    hash_file.unlink(missing_ok=True)  # an interrupted run must never look up to date
    tmp = ctx.out_dir / f"_tmp_{cid}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        results = run_clips(ctx, cid, specs, tmp)
        mux_chapter([r[0] for r in results], [r[1] for r in results], tmp, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for _, _, warns in results:
        for w in warns:
            print(f"WARN: {w}", file=sys.stderr)
    hash_file.write_text(fingerprint, encoding="utf-8")
    print(f"[{cid}] {len(specs)} items, {sum(sp.frames for sp in specs)} frames, "
          f"{time.time() - t0:.1f}s -> {out.name}")
    return out


# ----------------------------------------------------------------------------- final assembly


def final_inputs(chapter_list: Path, bgm: Path | None) -> list[str]:
    inputs = ["-f", "concat", "-safe", "0", "-i", str(chapter_list)]
    if bgm:
        inputs += ["-stream_loop", "-1", "-i", str(bgm)]
    return inputs


def measure_loudness(ctx: Context, chapter_list: Path, bgm: Path | None, total: float) -> dict | None:
    """Pass 1 of loudnorm over the exact mix that pass 2 will produce."""
    if ctx.settings.preview:
        return None
    graph = audio_graph(ctx.cfg, bgm is not None, print_json=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-nostdin", *final_inputs(chapter_list, bgm),
           "-filter_complex", graph, "-map", "[a]", "-t", f"{total:.3f}", "-f", "null", "-"]
    try:
        return parse_loudnorm_json(run_cmd(cmd, "loudnorm measure").stderr)
    except (RenderError, json.JSONDecodeError) as exc:
        print(f"WARN: loudnorm measurement failed, falling back to one-pass: {exc}", file=sys.stderr)
        return None


def final_command(ctx: Context, chapter_list: Path, bgm: Path | None, measured: dict | None,
                  total: float, out: Path) -> list[str]:
    """Video is stream-copied from the chapter files; only audio is processed here."""
    graph = audio_graph(ctx.cfg, bgm is not None, measured)
    return ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
            *final_inputs(chapter_list, bgm), "-filter_complex", graph,
            "-map", "0:v", "-map", "[a]", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}", "-movflags", "+faststart", str(out)]


def resolve_bgm(ctx: Context) -> Path | None:
    name = ctx.cfg.get("bgm")
    if not name:
        return None
    path = ctx.project_dir / name
    if not path.is_file():
        print(f"WARN: bgm not found ({path}); rendering without BGM", file=sys.stderr)
        return None
    return path


def load_cues(project_dir: Path) -> list[Cue] | None:
    srt = project_dir / "06_subs" / "full.srt"
    if not srt.is_file():
        print(f"WARN: {srt} not found; rendering without subtitles", file=sys.stderr)
        return None
    return sorted(parse_srt(read_text(srt)), key=lambda c: c[0])


def assemble_final(ctx: Context, chapter_files: list[Path], total: float, use_bgm: bool) -> Path:
    render_dir = ctx.out_dir.parent
    out = render_dir / ("preview.mp4" if ctx.settings.preview else "final.mp4")
    part = out.with_name(out.stem + ".part.mp4")
    bgm = resolve_bgm(ctx) if use_bgm else None
    chapter_list = concat_list(chapter_files, render_dir / "concat_list.txt")
    t0 = time.time()
    measured = measure_loudness(ctx, chapter_list, bgm, total)
    print(f"[final] loudnorm pass 1: {measured['input_i'] if measured else 'skipped'} LUFS "
          f"({time.time() - t0:.1f}s)")
    run_cmd(final_command(ctx, chapter_list, bgm, measured, total, part), "final encode")
    os.replace(part, out)
    print(f"[final] {out} ({time.time() - t0:.1f}s, bgm={'on' if bgm else 'off'}, "
          f"subs={'on' if ctx.cues else 'off'})")
    return out


# ----------------------------------------------------------------------------- CLI


def default_jobs() -> int:
    """Clip encodes in parallel: zoompan is single-threaded, so several clips keep cores busy."""
    return max(2, min(8, (os.cpu_count() or 4) // 2))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Render a recap project to video.")
    p.add_argument("project_dir", type=Path)
    p.add_argument("--chapter", help="render only this chapter id (e.g. ch01); no final assembly")
    p.add_argument("--preview", action="store_true", help="720p, ultrafast, 10 fps quick preview")
    p.add_argument("--no-subs", action="store_true", help="do not burn subtitles")
    p.add_argument("--no-bgm", action="store_true", help="do not mix BGM")
    p.add_argument("--nvenc", action="store_true", help="use h264_nvenc instead of libx264")
    p.add_argument("--jobs", type=int, default=default_jobs(),
                   help="parallel clip encodes (default: %(default)s)")
    p.add_argument("--force", action="store_true", help="ignore cached chapter files")
    p.add_argument("--skip-checks", action="store_true",
                   help="do not abort when the audio manifest is stale (text_hash mismatch)")
    return p.parse_args(argv)


def build_context(args: argparse.Namespace) -> Context:
    project_dir = args.project_dir.resolve()
    cfg = load_project(project_dir)
    settings = make_settings(cfg, args.preview, args.nvenc)
    sub = "preview" if args.preview else "chapters"
    cues = None if args.no_subs else load_cues(project_dir)
    return Context(project_dir, cfg, load_shots(project_dir), load_audio_manifest(project_dir),
                   settings, project_dir / "07_render" / sub, max(1, args.jobs), args.force, cues)


def check_nvenc(ctx: Context) -> None:
    if not ctx.settings.nvenc:
        return
    out = run_cmd(["ffmpeg", "-hide_banner", "-encoders"], "ffmpeg -encoders").stdout
    if "h264_nvenc" not in out:
        raise RenderError("--nvenc requested but this ffmpeg has no h264_nvenc encoder")


def check_audio_fresh(ctx: Context) -> None:
    """Abort when narration text / voice / rate changed after the audio was generated."""
    status = audio_status(ctx.project_dir, ctx.cfg, ctx.shots, ctx.manifest)
    if status.stale:
        raise RenderError(
            f"{len(status.stale)} segment(s) have stale audio (text, voice, rate or pronunciations "
            f"changed since tts_batch.py): {', '.join(status.stale[:12])}"
            f"{' ...' if len(status.stale) > 12 else ''}\n"
            "Re-run tts_batch.py (and build_subs.py), or pass --skip-checks to render anyway.")


def run(args: argparse.Namespace) -> int:
    ctx = build_context(args)
    check_nvenc(ctx)
    if not args.skip_checks:
        check_audio_fresh(ctx)
    try:
        timeline = build_timeline(ctx.cfg, ctx.shots, ctx.manifest)
    except (KeyError, ValueError) as exc:
        raise RenderError(str(exc.args[0])) from exc
    chapters = ctx.shots["chapters"]
    if args.chapter and args.chapter not in {c["id"] for c in chapters}:
        raise RenderError(f"unknown chapter {args.chapter!r}; have: {[c['id'] for c in chapters]}")
    if not timeline:
        raise RenderError("nothing to render: shots.json has no segments and chapter cards are off")
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    t0, files = time.time(), []
    for chapter in chapters:
        if args.chapter and chapter["id"] != args.chapter:
            continue
        items = [it for it in timeline if it.chapter_id == chapter["id"]]
        if items:
            files.append(render_chapter(ctx, chapter, items))
    if args.chapter:
        print(f"done (single chapter) in {time.time() - t0:.1f}s")
        return 0
    total = sum(frames_for(it, ctx.settings.fps) for it in timeline) / ctx.settings.fps
    out = assemble_final(ctx, files, total, not args.no_bgm)
    print(f"done in {time.time() - t0:.1f}s -> {out} (timeline {total:.3f}s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(parse_args(argv))
    except (RenderError, OSError, ValueError, KeyError) as exc:  # ValueError covers JSON errors
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
