"""Audio side of the renderer: exact-length segment wavs and the final mix / loudnorm graph.

Segment audio is decoded once by ``ffmpeg_utils.decode_pcm`` (the same call tts_batch uses to
measure the manifest) and padded with silence / trimmed to the exact sample count of its video
frames in plain Python, so lengths are guaranteed and truncation of speech is detectable.
"""

from __future__ import annotations

import wave
from dataclasses import dataclass
from pathlib import Path

from ffmpeg_utils import BYTES_PER_FRAME, CHANNELS, decode_pcm
from recap_common import SAMPLE_RATE

BGM_LIFT_DB = 4.0  # bgm_volume_db is the level under narration; lift the bed, ducking brings it down
TRIM_WARN_SAMPLES = SAMPLE_RATE // 50  # cutting more than 20 ms of decoded audio deserves a warning


@dataclass(frozen=True)
class WavResult:
    decoded: int  # samples the mp3 decoded to
    written: int  # samples in the wav (= requested slot)

    @property
    def trimmed(self) -> int:
        return max(0, self.decoded - self.written)


def fit_pcm(pcm: bytes, samples: int) -> bytes:
    """Pad with silence / trim ``pcm`` (s16le stereo) to exactly ``samples`` sample frames."""
    want = samples * BYTES_PER_FRAME
    if len(pcm) >= want:
        return pcm[:want]
    return pcm + bytes(want - len(pcm))


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


def write_silence(path: Path, samples: int) -> None:
    write_wav(path, bytes(samples * BYTES_PER_FRAME))


def segment_wav(src: Path, samples: int, out: Path) -> WavResult:
    """Decode ``src`` and write ``out`` as a wav of exactly ``samples`` sample frames."""
    pcm = decode_pcm(src)
    write_wav(out, fit_pcm(pcm, samples))
    return WavResult(decoded=len(pcm) // BYTES_PER_FRAME, written=samples)


def loudnorm_filter(cfg: dict, measured: dict | None = None, print_json: bool = False) -> str:
    base = f"loudnorm=I={cfg['loudness_lufs']}:TP=-1.5:LRA=11"
    if measured:
        base += (f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
                 f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
                 f":offset={measured['target_offset']}:linear=true")
    if print_json:
        base += ":print_format=json"
    return base + f",aresample={SAMPLE_RATE}"


def audio_graph(cfg: dict, has_bgm: bool, measured: dict | None = None,
                print_json: bool = False) -> str:
    """Filter graph ending in [a]: narration (+ ducked looped BGM) -> loudnorm."""
    norm = loudnorm_filter(cfg, measured, print_json)
    if not has_bgm:
        return f"[0:a]{norm}[a]"
    bgm_db = float(cfg["bgm_volume_db"]) + BGM_LIFT_DB
    return (
        "[0:a]asplit=2[nar][sc];"
        f"[1:a]aresample={SAMPLE_RATE},aformat=channel_layouts=stereo,volume={bgm_db}dB[bg];"
        "[bg][sc]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=500[duck];"
        "[nar][duck]amix=inputs=2:duration=first:normalize=0[mix];"
        f"[mix]{norm}[a]"
    )
