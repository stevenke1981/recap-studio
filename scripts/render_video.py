"""Video side of the renderer: settings, encoder arguments, motion / fit filters, burned subtitles.

Every timeline item becomes one video-only clip (subtitles already burned in), so the final
assembly can stream-copy the video and only has to process audio.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from recap_common import MOTIONS

ZOOM_AMOUNT = 0.10
CARD_ZOOM_AMOUNT = 0.05
SUB_FONT = "Microsoft JhengHei"
SUB_FONT_SIZE_288 = 16  # subtitles filter uses a 288px-high reference canvas for SRT
SUB_MARGIN_V_288 = 14
PREVIEW_HEIGHT = 720
PREVIEW_FPS = 10
X264_PRESET, X264_CRF = "fast", 20  # clips are the final video: no second generation
KEYFRAME_SECONDS = 2


@dataclass(frozen=True)
class Settings:
    width: int
    height: int
    fps: int
    preview: bool
    nvenc: bool
    fit: str  # "cover" | "contain"
    oversample: int
    card_seconds: float
    gap_seconds: float


def _even(value: float) -> int:
    return max(2, int(round(value / 2)) * 2)


def make_settings(cfg: dict, preview: bool = False, nvenc: bool = False) -> Settings:
    width, height = int(cfg["width"]), int(cfg["height"])
    fps = int(round(float(cfg["fps"])))
    if preview:
        width, height, fps = _even(width * PREVIEW_HEIGHT / height), PREVIEW_HEIGHT, PREVIEW_FPS
    return Settings(
        width=width,
        height=height,
        fps=fps,
        preview=preview,
        nvenc=nvenc,
        fit=str(cfg.get("image_fit", "cover")),
        oversample=1 if preview else 2,
        card_seconds=float(cfg["chapter_card_seconds"]),
        gap_seconds=float(cfg["segment_gap_seconds"]),
    )


def encoder_args(s: Settings) -> list[str]:
    """Video encoder arguments for a clip.  No B-frames: clean timestamps for concat stream copy."""
    gop = ["-g", str(max(1, s.fps * KEYFRAME_SECONDS)), "-bf", "0"]
    if s.nvenc:
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0",
                "-pix_fmt", "yuv420p", *gop]
    preset, crf = ("ultrafast", 28) if s.preview else (X264_PRESET, X264_CRF)
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p", *gop]


def pick_motion(seg: dict, index: int) -> str:
    """Segment motion, rotating through the non-static motions when unspecified."""
    motion = seg.get("motion")
    if motion in MOTIONS:
        return motion
    return MOTIONS[index % (len(MOTIONS) - 1)]


def motion_expressions(motion: str, frames: int, amount: float) -> tuple[str, str, str]:
    """zoompan (z, x, y) expressions for a motion over `frames` output frames."""
    den = max(frames - 1, 1)
    centre_x, centre_y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if motion == "zoom_out":
        return f"1+{amount}*(1-on/{den})", centre_x, centre_y
    if motion == "pan_left":
        return f"1+{amount}", f"(iw-iw/zoom)*(1-on/{den})", centre_y
    if motion == "pan_right":
        return f"1+{amount}", f"(iw-iw/zoom)*on/{den}", centre_y
    return f"1+{amount}*on/{den}", centre_x, centre_y  # zoom_in


def fit_filter(width: int, height: int, fit: str) -> str:
    """Scale an arbitrary image to exactly width x height (cover crops, contain pads)."""
    if fit == "contain":
        return (f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")
    return (f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={width}:{height},setsar=1")


def escape_filter_path(path: str | Path) -> str:
    """Escape a path for use inside a quoted ffmpeg filter option (Windows drive colon etc.)."""
    text = str(path).replace("\\", "/")
    return text.replace(":", r"\:").replace("'", r"\'")


def subtitles_filter(srt: str | Path) -> str:
    """libass filter for an SRT.  Pass a bare file name and run ffmpeg with cwd = its folder to
    avoid Windows drive-colon / quote escaping altogether."""
    style = (f"FontName={SUB_FONT},FontSize={SUB_FONT_SIZE_288},Bold=0,BorderStyle=1,Outline=1,"
             f"Shadow=0,Alignment=2,MarginV={SUB_MARGIN_V_288},"
             "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000")
    return f"subtitles='{escape_filter_path(srt)}':charenc=UTF-8:force_style='{style}'"


def video_filter(s: Settings, motion: str, frames: int, amount: float = ZOOM_AMOUNT,
                 srt: str | Path | None = None) -> str:
    """Filter chain for one clip: static = fit only; others = fit at Nx then zoompan.

    ``srt`` (a bare file name relative to ffmpeg's cwd) burns that segment's subtitles last, so
    they never zoom with the picture.
    """
    if motion == "static":
        chain = fit_filter(s.width, s.height, s.fit) + ",format=yuv420p"
    else:
        big = fit_filter(s.width * s.oversample, s.height * s.oversample, s.fit)
        z, x, y = motion_expressions(motion, frames, amount)
        chain = (f"{big},zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={s.width}x{s.height}:"
                 f"fps={s.fps},format=yuv420p")
    return chain + (f",{subtitles_filter(srt)}" if srt else "")


def segment_video_cmd(s: Settings, image: Path, motion: str, frames: int, out: Path,
                      amount: float = ZOOM_AMOUNT, srt: str | Path | None = None) -> list[str]:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if motion == "static":
        cmd += ["-loop", "1", "-framerate", str(s.fps)]
    cmd += ["-i", str(image), "-vf", video_filter(s, motion, frames, amount, srt), "-an",
            "-frames:v", str(frames), "-r", str(s.fps), *encoder_args(s), str(out)]
    return cmd
