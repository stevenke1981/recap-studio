"""Quality gate for a recap project; writes 08_publish/qa_report.md, exit 1 if any check FAILs.

Usage:
    python qa_check.py <project_dir> [--pre-render] [--lufs-tolerance 1.0]

Checks: images present / resolution, audio manifest complete and text_hash fresh, SRT length vs
timeline, final.mp4 duration (< 0.5 s off) with audio/video stream lengths agreeing, integrated
loudness (target +/- 1 LU), sources.csv covers every non-AI asset.
--pre-render skips the final.mp4 checks.  --deep decodes every mp3 and compares its exact length
with the manifest (slow on long projects).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ffmpeg_utils import (  # noqa: E402
    FfmpegError,
    ffprobe_duration,
    ffprobe_stream_durations,
    parse_loudnorm_json,
    pcm_sample_count,
    run_cmd,
)
from make_placeholders import is_placeholder  # noqa: E402
from recap_common import (  # noqa: E402
    SAMPLE_RATE,
    all_segments,
    audio_status,
    build_timeline,
    configure_stdio,
    entry_samples,
    expected_text_hash,
    load_audio_manifest,
    load_project,
    load_shots,
    parse_srt as parse_srt_cues,
    read_text,
    resolve_image,
)

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"
MIN_IMAGE_FRACTION = 0.5  # image shorter side below this fraction of the video's => WARN
DURATION_TOLERANCE = 0.5
SRT_END_SLACK = 2.0  # edge-tts leaves ~0.9 s of silence after the last word, plus the segment gap
AV_SKEW_TOLERANCE = 0.25  # audio and video stream lengths of final.mp4 may differ by this much
DEEP_SAMPLE_TOLERANCE = 0  # decoded samples must equal the manifest exactly
MAX_LISTED = 12


@dataclass
class Check:
    name: str
    status: str = PASS
    notes: list[str] = field(default_factory=list)

    def add(self, status: str, note: str) -> None:
        order = (PASS, SKIP, WARN, FAIL)
        if order.index(status) > order.index(self.status):
            self.status = status
        self.notes.append(f"[{status}] {note}")


# ----------------------------------------------------------------------------- images


def check_images(project_dir: Path, cfg: dict, shots: dict) -> Check:
    from PIL import Image

    chk = Check("圖片完整與解析度")
    need = MIN_IMAGE_FRACTION * min(int(cfg["width"]), int(cfg["height"]))
    missing, small, holders = [], [], []
    for seg in all_segments(shots):
        path = resolve_image(project_dir, seg)
        if path is None:
            missing.append(seg["id"])
            continue
        with Image.open(path) as img:
            if min(img.size) < need:
                small.append(f"{seg['id']} {img.size[0]}x{img.size[1]}")
        if is_placeholder(path):
            holders.append(seg["id"])
    if missing:
        chk.add(FAIL, f"{len(missing)} 段缺圖：{', '.join(missing[:MAX_LISTED])}")
    if small:
        chk.add(WARN, f"{len(small)} 張解析度偏低（短邊 < {need:.0f}px）：{', '.join(small[:MAX_LISTED])}")
    if holders:
        chk.add(WARN, f"{len(holders)} 段仍為佔位圖")
    if not chk.notes:
        chk.add(PASS, "所有 segment 皆有圖且解析度足夠")
    return chk


# ----------------------------------------------------------------------------- manifest


def check_manifest(project_dir: Path, cfg: dict, shots: dict, manifest: dict) -> Check:
    chk = Check("音訊 manifest")
    status = audio_status(project_dir, cfg, shots, manifest)
    if status.missing:
        chk.add(FAIL, f"manifest 缺 {len(status.missing)} 段：" + ", ".join(status.missing[:MAX_LISTED]))
    if status.stale:
        chk.add(FAIL, f"{len(status.stale)} 段 text_hash 過期（文字／語音／語速已改，需重跑 tts_batch）："
                      + ", ".join(status.stale[:MAX_LISTED]))
    if status.nofile:
        chk.add(FAIL, f"{len(status.nofile)} 段音檔不存在：" + ", ".join(status.nofile[:MAX_LISTED]))
    legacy = [sid for sid, e in manifest.get("segments", {}).items() if not e.get("samples")]
    if legacy:
        chk.add(WARN, f"{len(legacy)} 段 manifest 無精確 samples（舊版）；重跑 tts_batch 可補量測")
    if not chk.notes:
        chk.add(PASS, f"{len(manifest.get('segments', {}))} 段音訊齊全且 text_hash 為最新")
    return chk


def check_audio_lengths(project_dir: Path, manifest: dict, jobs: int = 8) -> Check:
    """--deep: decode every mp3 and compare with the manifest sample count."""
    chk = Check("音檔實際長度 vs manifest")
    entries = manifest.get("segments", {})

    def measure(item):
        sid, entry = item
        try:
            return sid, pcm_sample_count(project_dir / entry["file"]), entry_samples(entry)
        except (FfmpegError, KeyError, OSError) as exc:
            return sid, None, str(exc)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        rows = list(pool.map(measure, entries.items()))
    broken = [f"{sid} ({detail})" for sid, got, detail in rows if got is None]
    off = [f"{sid} {(got - want) / SAMPLE_RATE:+.3f}s" for sid, got, want in rows
           if got is not None and abs(got - want) > DEEP_SAMPLE_TOLERANCE]
    if broken:
        chk.add(FAIL, f"{len(broken)} 個音檔無法解碼：" + "; ".join(broken[:MAX_LISTED]))
    if off:
        chk.add(FAIL, f"{len(off)} 段實際長度與 manifest 不符（重跑 tts_batch）：" + ", ".join(off[:MAX_LISTED]))
    if not chk.notes:
        chk.add(PASS, f"{len(rows)} 個音檔解碼長度皆與 manifest samples 完全一致")
    return chk


# ----------------------------------------------------------------------------- subtitles


def parse_srt(path: Path) -> list[tuple[float, float]]:
    return [(start, end) for start, end, _ in parse_srt_cues(read_text(path))]


def check_srt(project_dir: Path, total: float) -> Check:
    chk = Check("字幕與時間軸")
    srt = project_dir / "06_subs" / "full.srt"
    if not srt.is_file():
        chk.add(FAIL, f"找不到 {srt}")
        return chk
    cues = parse_srt(srt)
    if not cues:
        chk.add(FAIL, "SRT 無任何字幕")
        return chk
    last_end = max(end for _, end in cues)
    if last_end > total + 0.1:
        chk.add(FAIL, f"字幕結束 {last_end:.2f}s 超出時間軸總長 {total:.2f}s")
    elif total - last_end > SRT_END_SLACK:
        chk.add(FAIL, f"字幕結束 {last_end:.2f}s 比時間軸 {total:.2f}s 早 {total - last_end:.2f}s")
    backwards = sum(1 for a, b in zip(cues, cues[1:]) if b[0] < a[0])
    if backwards:
        chk.add(WARN, f"{backwards} 處字幕起點時間倒退")
    if not chk.notes:
        chk.add(PASS, f"{len(cues)} 條字幕，結束 {last_end:.2f}s／時間軸 {total:.2f}s")
    return chk


# ----------------------------------------------------------------------------- final video


def measure_integrated_lufs(path: Path) -> tuple[float, float]:
    """Integrated loudness and true peak of a media file (loudnorm analysis pass)."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-i", str(path), "-vn", "-af",
           "loudnorm=print_format=json", "-f", "null", "-"]
    data = parse_loudnorm_json(run_cmd(cmd, "loudness measure").stderr)
    return float(data["input_i"]), float(data["input_tp"])


def check_final_duration(final: Path, total: float) -> Check:
    chk = Check("final.mp4 時長")
    actual = ffprobe_duration(final)
    diff = abs(actual - total)
    status = PASS if diff < DURATION_TOLERANCE else FAIL
    chk.add(status, f"final {actual:.3f}s／時間軸 {total:.3f}s（差 {diff:.3f}s，容許 < {DURATION_TOLERANCE}s）")
    streams = ffprobe_stream_durations(final)
    if "video" in streams and "audio" in streams:
        skew = streams["audio"] - streams["video"]
        chk.add(PASS if abs(skew) <= AV_SKEW_TOLERANCE else FAIL,
                f"影像 {streams['video']:.3f}s／音訊 {streams['audio']:.3f}s（差 {skew:+.3f}s，"
                f"容許 ±{AV_SKEW_TOLERANCE}s）")
    return chk


def check_loudness(final: Path, cfg: dict, tolerance: float) -> Check:
    chk = Check("整體響度")
    target = float(cfg["loudness_lufs"])
    lufs, peak = measure_integrated_lufs(final)
    status = PASS if abs(lufs - target) <= tolerance else FAIL
    chk.add(status, f"integrated {lufs:.1f} LUFS（目標 {target:g} ± {tolerance:g} LU）")
    if peak > -1.0:
        chk.add(WARN, f"true peak {peak:.1f} dBTP 偏高（建議 <= -1.0）")
    return chk


def check_final(project_dir: Path, cfg: dict, total: float, tolerance: float) -> list[Check]:
    final = project_dir / "07_render" / "final.mp4"
    if not final.is_file():
        miss = Check("final.mp4")
        miss.add(FAIL, f"找不到 {final}，請先 render（或用 --pre-render 略過）")
        return [miss]
    return [check_final_duration(final, total), check_loudness(final, cfg, tolerance)]


# ----------------------------------------------------------------------------- sources


def read_sources(path: Path) -> str:
    """All sources.csv cell text, lower-cased, for substring coverage matching."""
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return "\n".join(cell for row in csv.reader(fh) for cell in row).lower()


def is_covered(seg: dict, blob: str) -> bool:
    keys = [seg["id"], Path(seg.get("image") or "").name, seg.get("source_ref", "")]
    return any(k and k.lower() in blob for k in keys)


def check_sources(project_dir: Path, shots: dict) -> Check:
    chk = Check("素材來源紀錄")
    external = [s for s in all_segments(shots) if s.get("source", "ai") != "ai"]
    if not external:
        chk.add(PASS, "全部為 AI 生成素材，無需 sources.csv")
        return chk
    path = project_dir / "00_source" / "sources.csv"
    if not path.is_file():
        chk.add(FAIL, f"有 {len(external)} 段非 ai 素材，但找不到 {path}")
        return chk
    blob = read_sources(path)
    uncovered = [s["id"] for s in external if not is_covered(s, blob)]
    if uncovered:
        chk.add(FAIL, f"{len(uncovered)} 段非 ai 素材未列於 sources.csv：{', '.join(uncovered[:MAX_LISTED])}")
    else:
        chk.add(PASS, f"sources.csv 涵蓋全部 {len(external)} 段非 ai 素材")
    return chk


# ----------------------------------------------------------------------------- report


def render_report(project: str, checks: list[Check], total: float | None) -> str:
    fails = sum(c.status == FAIL for c in checks)
    lines = [f"# QA 報告：{project}", "",
             f"- 結論：**{'FAIL' if fails else 'PASS'}**（FAIL {fails}／WARN "
             f"{sum(c.status == WARN for c in checks)}）"]
    if total is not None:
        lines.append(f"- 時間軸總長：{total:.2f}s")
    lines += ["", "| 檢查項 | 結果 |", "|---|---|"]
    lines += [f"| {c.name} | {c.status} |" for c in checks]
    for c in checks:
        lines += ["", f"## {c.name}：{c.status}", *[f"- {n}" for n in c.notes]]
    return "\n".join(lines) + "\n"


def run_checks(project_dir: Path, pre_render: bool, tolerance: float,
               deep: bool = False) -> tuple[list[Check], float | None]:
    cfg, shots = load_project(project_dir), load_shots(project_dir)
    manifest = load_audio_manifest(project_dir)
    checks = [check_images(project_dir, cfg, shots), check_manifest(project_dir, cfg, shots, manifest)]
    if deep:
        checks.append(check_audio_lengths(project_dir, manifest))
    try:
        total = build_timeline(cfg, shots, manifest)[-1].end
    except (KeyError, ValueError) as exc:
        bad = Check("字幕與時間軸")
        bad.add(FAIL, "無法建立時間軸：" + str(exc.args[0] if exc.args else exc))
        return checks + [bad], None
    checks.append(check_srt(project_dir, total))
    if pre_render:
        skipped = Check("final.mp4 時長／響度")
        skipped.add(SKIP, "--pre-render：略過")
        checks.append(skipped)
    else:
        checks += check_final(project_dir, cfg, total, tolerance)
    checks.append(check_sources(project_dir, shots))
    return checks, total


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="QA checks for a recap project.")
    p.add_argument("project_dir", type=Path)
    p.add_argument("--pre-render", action="store_true", help="skip final.mp4 duration/loudness checks")
    p.add_argument("--lufs-tolerance", type=float, default=1.0)
    p.add_argument("--deep", action="store_true",
                   help="decode every mp3 and compare its exact length with the manifest")
    args = p.parse_args(argv)
    project_dir = args.project_dir.resolve()
    try:
        checks, total = run_checks(project_dir, args.pre_render, args.lufs_tolerance, args.deep)
    except (OSError, FfmpegError, json.JSONDecodeError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    report = render_report(load_project(project_dir)["slug"], checks, total)
    out = project_dir / "08_publish" / "qa_report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(report)
    print(f"report: {out}")
    return 1 if any(c.status == FAIL for c in checks) else 0


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
