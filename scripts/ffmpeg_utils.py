"""Thin, dependency-free wrappers around the ffmpeg / ffprobe command line.

Used by render, tts_batch and qa_check so that every script measures and decodes audio in exactly
the same way (this is what keeps manifest durations, the rendered audio and the timeline in sync).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from recap_common import SAMPLE_RATE

CHANNELS = 2
BYTES_PER_FRAME = 2 * CHANNELS  # s16le stereo


class FfmpegError(RuntimeError):
    """Raised for any ffmpeg / ffprobe failure (or a missing executable)."""


def tail_lines(text: str, n: int = 20) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def run_cmd(cmd: list[str], what: str = "ffmpeg", cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run a command; on failure raise FfmpegError with the last 20 stderr lines."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd
        )
    except FileNotFoundError as exc:
        raise FfmpegError(f"{what}: executable not found ({cmd[0]}); is it on PATH?") from exc
    if proc.returncode != 0:
        raise FfmpegError(
            f"{what} failed (exit {proc.returncode}).\ncmd: {' '.join(map(str, cmd))[:600]}\n"
            f"--- stderr (last 20 lines) ---\n{tail_lines(proc.stderr)}"
        )
    return proc


def ffprobe_duration(path: Path) -> float:
    """Container duration in seconds (fine for video/final files; use decode_pcm for exact audio)."""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
           "default=nw=1:nk=1", str(path)]
    out = run_cmd(cmd, "ffprobe").stdout.strip()
    try:
        return float(out)
    except ValueError as exc:
        raise FfmpegError(f"ffprobe returned no duration for {path}: {out!r}") from exc


def ffprobe_stream_durations(path: Path) -> dict[str, float]:
    """{'video': seconds, 'audio': seconds} from the stream headers (missing -> absent)."""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "json",
           str(path)]
    data = json.loads(run_cmd(cmd, "ffprobe").stdout or "{}")
    out: dict[str, float] = {}
    for stream in data.get("streams", []):
        try:
            out.setdefault(stream["codec_type"], float(stream["duration"]))
        except (KeyError, ValueError):
            continue
    return out


def decode_pcm(path: Path) -> bytes:
    """Decode any audio file to 48 kHz stereo signed 16-bit little-endian PCM (raw bytes).

    The single source of truth for audio length: tts_batch stores ``len(pcm) // 4`` as the
    manifest ``samples`` and render pads / trims each segment from the very same decode.
    """
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-vn", "-map", "0:a:0",
           "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-f", "s16le", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True)
    except FileNotFoundError as exc:
        raise FfmpegError("ffmpeg executable not found; is it on PATH?") from exc
    if proc.returncode != 0 or not proc.stdout:
        err = tail_lines(proc.stderr.decode("utf-8", errors="replace"), 5)
        raise FfmpegError(f"cannot decode audio {path} (exit {proc.returncode}): {err or 'no audio'}")
    return proc.stdout


def pcm_sample_count(path: Path) -> int:
    """Exact number of 48 kHz stereo sample frames in an audio file."""
    return len(decode_pcm(path)) // BYTES_PER_FRAME


def parse_loudnorm_json(stderr: str) -> dict:
    blocks = re.findall(r"\{[^{}]*\}", stderr)
    if not blocks:
        raise FfmpegError("loudnorm measurement produced no JSON:\n" + tail_lines(stderr))
    data = json.loads(blocks[-1])
    needed = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if any(k not in data for k in needed):
        raise FfmpegError(f"loudnorm JSON incomplete: {data}")
    return data
