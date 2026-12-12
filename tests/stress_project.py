"""Build a synthetic long-film project (sine audio, no network) to measure render time and drift.

Usage:
    python tests/stress_project.py projects/_stress [--segments 200] [--chapters 10] [--seed 1]
            [--width 640 --height 360 --fps 30]

Creates project.json, shots.json, mp3 sine tones of random length (3-9 s) and a manifest whose
``samples`` come from the same decode render.py uses.  Run afterwards:
    build_subs.py, make_placeholders.py, render.py, make_chapters.py, qa_check.py --deep
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from ffmpeg_utils import pcm_sample_count  # noqa: E402
from recap_common import SAMPLE_RATE, expected_text_hash, load_project, save_json  # noqa: E402

PHRASES = ("夜裡風很大，海面像一塊被揉皺的黑布。", "他沒有抱怨，只是把樓梯擦得比往常更乾淨。",
           "遠處的漁船一艘接一艘地回港，燈火在浪裡碎成一片。", "沒有人知道那一晚究竟發生了什麼事。")


def make_tone(path: Path, seconds: float, freq: int) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={freq}:duration={seconds:.3f}:sample_rate=24000", "-ac", "1",
                    "-b:a", "48k", str(path)], check=True)


def build(root: Path, segments: int, chapters: int, seed: int, width: int, height: int, fps: int) -> None:
    rng = random.Random(seed)
    for sub in ("03_storyboard", "04_assets/bgm", "05_audio", "06_subs"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    save_json(root / "project.json", {"slug": root.name, "width": width, "height": height, "fps": fps,
                                      "bgm": "04_assets/bgm/main.mp3"})
    cfg = load_project(root)
    per = max(1, segments // chapters)
    shots_chapters, jobs = [], []
    for ci in range(1, chapters + 1):
        segs = []
        for si in range(1, per + 1):
            sid = f"ch{ci:02d}_s{si:03d}"
            text = "".join(rng.choice(PHRASES) for _ in range(rng.randint(1, 3)))
            segs.append({"id": sid, "text": text, "image": f"04_assets/images/ch{ci:02d}_g{(si - 1) // 4}.png",
                         "image_prompt": "", "motion": rng.choice(["zoom_in", "zoom_out", "pan_left", "pan_right", "static"]),
                         "source": "ai", "source_ref": ""})
            jobs.append((sid, rng.uniform(3.0, 9.0), 200 + 7 * (len(jobs) % 40)))
        shots_chapters.append({"id": f"ch{ci:02d}", "title": f"第{ci}章 壓力測試", "segments": segs})
    save_json(root / "03_storyboard" / "shots.json", {"version": 1, "project": root.name, "chapters": shots_chapters})
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda j: make_tone(root / "05_audio" / f"{j[0]}.mp3", j[1], j[2]), jobs))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=110:duration=20:sample_rate=44100",
                    "-b:a", "96k", str(root / "04_assets/bgm/main.mp3")], check=True)
    texts = {s["id"]: s["text"] for c in shots_chapters for s in c["segments"]}
    manifest = {}
    for sid, _, _ in jobs:
        samples = pcm_sample_count(root / "05_audio" / f"{sid}.mp3")
        duration = round(samples / SAMPLE_RATE, 6)
        manifest[sid] = {"file": f"05_audio/{sid}.mp3", "duration": duration, "samples": samples,
                         "text_hash": expected_text_hash(cfg, texts[sid]), "boundary": "WordBoundary",
                         "subs": [{"start": 0.1, "end": round(duration - 0.5, 3), "text": texts[sid]}]}
    save_json(root / "05_audio" / "manifest.json", {"segments": manifest})
    print(f"built {len(jobs)} segments in {chapters} chapters, audio total "
          f"{sum(m['duration'] for m in manifest.values()):.1f}s -> {root}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Create a synthetic stress project.")
    ap.add_argument("root", type=Path)
    ap.add_argument("--segments", type=int, default=200)
    ap.add_argument("--chapters", type=int, default=10)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=360)
    ap.add_argument("--fps", type=int, default=30)
    args = ap.parse_args()
    build(args.root.resolve(), args.segments, args.chapters, args.seed, args.width, args.height, args.fps)
    return 0


if __name__ == "__main__":
    sys.exit(main())
