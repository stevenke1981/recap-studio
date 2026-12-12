"""Tests for render.py, make_chapters.py, make_placeholders.py and qa_check.py.

Run:  python -m unittest tests.test_render -v      (from D:\\recap-studio)
      python tests/test_render.py
"""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ffmpeg_utils  # noqa: E402
import make_chapters  # noqa: E402
import make_placeholders  # noqa: E402
import qa_check  # noqa: E402
import render  # noqa: E402
import render_audio  # noqa: E402
from recap_common import (  # noqa: E402
    DEFAULTS,
    SAMPLE_RATE,
    TimelineItem,
    build_timeline,
    expected_text_hash,
    save_json,
)

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def make_cfg(**over) -> dict:
    return {**DEFAULTS, "slug": "t", **over}


def make_shots(durations_by_chapter: list[list[float]]) -> tuple[dict, dict]:
    """Return (shots, manifest) with the given segment durations per chapter."""
    chapters, audio = [], {}
    for ci, durs in enumerate(durations_by_chapter, 1):
        segs = []
        for si, d in enumerate(durs, 1):
            sid = f"ch{ci:02d}_s{si:03d}"
            segs.append({"id": sid, "text": f"text {sid}", "image": f"04_assets/images/{sid}.png",
                         "motion": "zoom_in", "source": "ai", "source_ref": ""})
            audio[sid] = {"file": f"05_audio/{sid}.mp3", "duration": d, "text_hash": "x", "subs": []}
        chapters.append({"id": f"ch{ci:02d}", "title": f"第{ci}章 標題{ci}", "segments": segs})
    return {"version": 1, "project": "t", "chapters": chapters}, {"segments": audio}


class FrameDriftTests(unittest.TestCase):
    def test_frame_counts_telescope_to_total(self) -> None:
        rng = random.Random(7)
        for fps in (30, 25, 24, 10, 60):
            durs = [[rng.uniform(1.0, 9.0) for _ in range(40)] for _ in range(3)]
            shots, manifest = make_shots(durs)
            timeline = build_timeline(make_cfg(fps=fps), shots, manifest)
            frames = [render.frames_for(it, fps) for it in timeline]
            self.assertEqual(sum(frames), round(timeline[-1].end * fps), f"fps={fps}")
            self.assertTrue(all(f >= 1 for f in frames))

    def test_item_start_frames_are_cumulative(self) -> None:
        shots, manifest = make_shots([[3.37, 4.11, 2.93], [5.55, 1.01]])
        timeline = build_timeline(make_cfg(), shots, manifest)
        running = 0
        for it in timeline:
            self.assertEqual(round(it.start * 30), running)
            running += render.frames_for(it, 30)

    def test_samples_match_frames_exactly(self) -> None:
        self.assertEqual(render.samples_for(30, 30), render.SAMPLE_RATE)
        self.assertEqual(render.samples_for(7, 10), 33600)

    def test_pick_motion_rotates_and_respects_explicit(self) -> None:
        self.assertEqual(render.pick_motion({"motion": "pan_left"}, 0), "pan_left")
        picked = [render.pick_motion({}, i) for i in range(8)]
        self.assertEqual(picked[:4], list(render.MOTIONS[:4]))
        self.assertNotIn("static", picked)


class ChapterFormatTests(unittest.TestCase):
    def _text(self, durs: list[list[float]], min_seconds: float = 10.0) -> tuple[str, list[str]]:
        shots, manifest = make_shots(durs)
        timeline = build_timeline(make_cfg(), shots, manifest)
        spans, warns = make_chapters.merge_short(make_chapters.chapter_spans(timeline, shots), min_seconds)
        return make_chapters.format_chapters(spans), warns

    def test_format_starts_at_zero_and_matches_youtube(self) -> None:
        text, warns = self._text([[20.0], [30.0], [40.0]])
        lines = text.strip().splitlines()
        self.assertEqual(lines[0], "0:00 第1章 標題1")
        for line in lines:
            self.assertRegex(line, r"^\d+:\d{2}(:\d{2})? \S")
        self.assertEqual(warns, [])

    def test_hour_timestamps(self) -> None:
        text, _ = self._text([[1800.0], [1800.0], [60.0]])
        self.assertRegex(text.splitlines()[2], r"^1:\d{2}:\d{2} ")

    def test_short_middle_chapter_merges_into_previous(self) -> None:
        text, warns = self._text([[20.0], [1.0], [30.0]])
        self.assertEqual(len(text.strip().splitlines()), 2)
        self.assertEqual(len(warns), 1)
        self.assertIn("previous", warns[0])

    def test_short_first_chapter_merges_into_next(self) -> None:
        text, warns = self._text([[1.0], [30.0], [30.0]])
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("0:00 第1章"))
        self.assertIn("next", warns[0])

    def test_every_remaining_chapter_is_long_enough(self) -> None:
        shots, manifest = make_shots([[1.0], [2.0], [3.0], [40.0], [1.5], [50.0]])
        spans = make_chapters.chapter_spans(build_timeline(make_cfg(), shots, manifest), shots)
        merged, _ = make_chapters.merge_short(spans, 10.0)
        self.assertTrue(all(s.duration >= 10.0 for s in merged))
        self.assertAlmostEqual(sum(s.duration for s in merged), sum(s.duration for s in spans))


class FilterStringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s = render.make_settings(make_cfg())

    def test_zoom_in_uses_zoompan_with_exact_frames_and_size(self) -> None:
        vf = render.video_filter(self.s, "zoom_in", 90)
        self.assertIn("zoompan=", vf)
        self.assertIn("d=90", vf)
        self.assertIn("s=1920x1080", vf)
        self.assertIn("fps=30", vf)
        self.assertIn("scale=3840:2160", vf)  # 2x oversample against jitter
        self.assertIn("on/89", vf)

    def test_static_has_no_zoompan(self) -> None:
        self.assertNotIn("zoompan", render.video_filter(self.s, "static", 90))

    def test_motion_expressions_direction(self) -> None:
        z_in, *_ = render.motion_expressions("zoom_in", 100, 0.1)
        z_out, *_ = render.motion_expressions("zoom_out", 100, 0.1)
        self.assertTrue(z_in.startswith("1+0.1*on"))
        self.assertIn("(1-on/", z_out)
        _, x_left, _ = render.motion_expressions("pan_left", 100, 0.1)
        _, x_right, _ = render.motion_expressions("pan_right", 100, 0.1)
        self.assertIn("(1-on/", x_left)
        self.assertNotIn("(1-on/", x_right)

    def test_contain_fit_pads_instead_of_cropping(self) -> None:
        self.assertIn("pad=", render.fit_filter(1920, 1080, "contain"))
        self.assertIn("crop=", render.fit_filter(1920, 1080, "cover"))

    def test_escape_filter_path_windows(self) -> None:
        got = render.escape_filter_path("C:\\Users\\me\\it's\\full.srt")
        self.assertEqual(got, "C\\:/Users/me/it\\'s/full.srt")

    def test_subtitles_filter(self) -> None:
        f = render.subtitles_filter(Path("D:/p/06_subs/full.srt"))
        self.assertIn("subtitles='D\\:/p/06_subs/full.srt'", f)
        self.assertIn("FontName=Microsoft JhengHei", f)
        self.assertIn("Alignment=2", f)
        self.assertIn("Outline=", f)

    def test_audio_graph_with_bgm_has_ducking_and_loudnorm(self) -> None:
        g = render.audio_graph(make_cfg(bgm_volume_db=-22), True)
        self.assertIn("sidechaincompress", g)
        self.assertIn("loudnorm=I=-14:TP=-1.5:LRA=11", g)
        self.assertIn("[1:a]", g)
        self.assertTrue(g.endswith("[a]"))

    def test_audio_graph_without_bgm(self) -> None:
        g = render.audio_graph(make_cfg(), False)
        self.assertNotIn("sidechaincompress", g)
        self.assertTrue(g.startswith("[0:a]loudnorm"))

    def test_loudnorm_second_pass_uses_measurements(self) -> None:
        m = {"input_i": "-20.1", "input_tp": "-3.0", "input_lra": "4.2",
             "input_thresh": "-30.5", "target_offset": "0.3"}
        f = render.loudnorm_filter(make_cfg(), m)
        self.assertIn("measured_I=-20.1", f)
        self.assertIn("linear=true", f)

    def test_fit_pcm_pads_and_trims_to_exact_samples(self) -> None:
        pcm = bytes(range(256)) * 4  # 1024 bytes = 256 stereo s16 frames
        self.assertEqual(len(render_audio.fit_pcm(pcm, 100)), 400)
        self.assertEqual(render_audio.fit_pcm(pcm, 100), pcm[:400])
        padded = render_audio.fit_pcm(pcm, 300)
        self.assertEqual((len(padded), padded[:1024], set(padded[1024:])), (1200, pcm, {0}))

    def test_preview_settings(self) -> None:
        p = render.make_settings(make_cfg(), preview=True)
        self.assertEqual((p.width, p.height, p.fps), (1280, 720, 10))
        args = render.encoder_args(p)
        self.assertIn("ultrafast", args)

    def test_nvenc_encoder_args(self) -> None:
        args = render.encoder_args(render.make_settings(make_cfg(), nvenc=True))
        self.assertIn("h264_nvenc", args)
        self.assertIn("-bf", args)

    def test_final_command_copies_video_and_caps_duration(self) -> None:
        ctx = render.Context(Path("."), make_cfg(), {}, {}, self.s, Path("."), 1, False)
        cmd = render.final_command(ctx, Path("c.txt"), Path("bgm.mp3"), None, 31.0, Path("final.mp4"))
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertNotIn("subtitles=", graph)  # burned into the clips already
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-t") + 1], "31.000")
        self.assertIn("-stream_loop", cmd)
        no_bgm = render.final_command(ctx, Path("c.txt"), None, None, 31.0, Path("f.mp4"))
        self.assertNotIn("-stream_loop", no_bgm)

    def test_video_filter_burns_clip_subtitles_after_zoom(self) -> None:
        vf = render.video_filter(self.s, "zoom_in", 90, srt="00001.srt")
        self.assertGreater(vf.index("subtitles="), vf.index("zoompan="))
        self.assertIn("subtitles='00001.srt'", vf)
        self.assertNotIn("subtitles", render.video_filter(self.s, "static", 90))

    def test_timeline_helpers_are_reexported_from_common(self) -> None:
        import recap_common
        self.assertIs(render.resolve_image, recap_common.resolve_image)
        self.assertIs(render.frames_for, recap_common.frames_for)

    def test_run_cmd_error_shows_last_20_stderr_lines(self) -> None:
        code = "import sys; [print(f'line{i}', file=sys.stderr) for i in range(1, 31)]; sys.exit(3)"
        with self.assertRaises(render.RenderError) as cm:
            render.run_cmd([sys.executable, "-c", code], "probe")
        msg = str(cm.exception)
        self.assertIn("line30", msg)
        self.assertIn("line11", msg)
        self.assertNotIn("line10\n", msg + "\n")


class HashSkipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.img, self.wav = self.tmp / "a.png", self.tmp / "a.mp3"
        self.img.write_bytes(b"img")
        self.wav.write_bytes(b"aud")
        self.s = render.make_settings(make_cfg())

    def _specs(self, motion: str = "zoom_in") -> list[render.ItemSpec]:
        item = TimelineItem("segment", "ch01", "ch01_s001", 0.0, 3.0)
        return [render.ItemSpec(item, 90, 144000, motion, self.img, self.wav)]

    def test_fingerprint_stable(self) -> None:
        a = render.chapter_fingerprint(self.s, "T", self._specs())
        self.assertEqual(a, render.chapter_fingerprint(self.s, "T", self._specs()))

    def test_fingerprint_changes_with_inputs_and_settings(self) -> None:
        base = render.chapter_fingerprint(self.s, "T", self._specs())
        self.assertNotEqual(base, render.chapter_fingerprint(self.s, "T", self._specs("pan_left")))
        self.assertNotEqual(base, render.chapter_fingerprint(self.s, "Other", self._specs()))
        preview = render.make_settings(make_cfg(), preview=True)
        self.assertNotEqual(base, render.chapter_fingerprint(preview, "T", self._specs()))
        self.img.write_bytes(b"image changed")  # size + mtime change
        self.assertNotEqual(base, render.chapter_fingerprint(self.s, "T", self._specs()))

    def test_is_up_to_date_rules(self) -> None:
        mp4, h = self.tmp / "ch01.mp4", self.tmp / "ch01.hash"
        fp = render.chapter_fingerprint(self.s, "T", self._specs())
        self.assertFalse(render.is_up_to_date(mp4, h, fp))  # nothing yet
        mp4.write_bytes(b"x")
        self.assertFalse(render.is_up_to_date(mp4, h, fp))  # no hash file
        h.write_text(fp, encoding="utf-8")
        self.assertTrue(render.is_up_to_date(mp4, h, fp))
        self.assertFalse(render.is_up_to_date(mp4, h, "different"))
        mp4.unlink()
        self.assertFalse(render.is_up_to_date(mp4, h, fp))  # mp4 deleted -> re-render


def build_tiny_project(root: Path) -> Path:
    """2 chapters x 1 segment, 320x180 @10fps, 2 s sine audio, generated image, srt, bgm."""
    from PIL import Image

    proj = root / "tiny"
    for d in ("03_storyboard", "04_assets/images", "04_assets/bgm", "05_audio", "06_subs"):
        (proj / d).mkdir(parents=True)
    save_json(proj / "project.json", {"width": 320, "height": 180, "fps": 10, "bgm": "04_assets/bgm/b.mp3"})
    shots, manifest = make_shots([[2.0], [2.0]])
    shots["chapters"][1]["segments"][0]["motion"] = "static"
    save_json(proj / "03_storyboard" / "shots.json", shots)
    cfg = make_cfg()
    for i, sid in enumerate(m for m in manifest["segments"]):
        Image.effect_noise((400, 300), 80).convert("RGB").save(proj / "04_assets" / "images" / f"{sid}.png")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"sine=frequency={300 + 100 * i}:duration=2:sample_rate=24000", "-ac", "1",
                        str(proj / "05_audio" / f"{sid}.mp3")], check=True)
        entry = manifest["segments"][sid]
        entry["samples"] = ffmpeg_utils.pcm_sample_count(proj / entry["file"])
        entry["duration"] = entry["samples"] / SAMPLE_RATE
        entry["text_hash"] = expected_text_hash(cfg, f"text {sid}")
    save_json(proj / "05_audio" / "manifest.json", manifest)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=100:duration=3:sample_rate=44100", str(proj / "04_assets/bgm/b.mp3")],
                   check=True)
    (proj / "06_subs" / "full.srt").write_text(
        "1\n00:00:02,500 --> 00:00:04,500\nhello\n\n2\n00:00:07,250 --> 00:00:09,250\nworld\n",
        encoding="utf-8")
    return proj


def probe_counts(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries",
                          "stream=codec_type,nb_read_packets,duration", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not available")
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp())
        cls.proj = build_tiny_project(cls.tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_1_render_is_frame_exact_and_cached(self) -> None:
        self.assertEqual(render.main([str(self.proj), "--jobs", "2"]), 0)
        final = self.proj / "07_render" / "final.mp4"
        streams = probe_counts(final)
        total = 2.5 + 2.25 + 2.5 + 2.25  # cards + (audio + gap)
        self.assertEqual(int(streams["video"]["nb_read_packets"]), round(total * 10))
        self.assertAlmostEqual(float(streams["video"]["duration"]), total, delta=0.11)
        self.assertAlmostEqual(qa_check.ffprobe_duration(final), total, delta=0.05)
        counts = [int(probe_counts(self.proj / "07_render" / "chapters" / f"{cid}.mp4")
                      ["video"]["nb_read_packets"]) for cid in ("ch01", "ch02")]
        self.assertEqual(sum(counts), 95)  # per-chapter 47/48 split, but no drift in total
        self.assertTrue(all(c in (47, 48) for c in counts), counts)
        mp4 = self.proj / "07_render" / "chapters" / "ch01.mp4"
        before = mp4.stat().st_mtime_ns
        sv = ffmpeg_utils.ffprobe_stream_durations(final)
        self.assertAlmostEqual(sv["audio"], sv["video"], delta=0.05)
        self.assertEqual(render.main([str(self.proj), "--jobs", "2"]), 0)
        self.assertEqual(mp4.stat().st_mtime_ns, before, "unchanged chapter must be skipped")
        self.assertTrue((self.proj / "07_render" / "concat_list.txt").is_file())
        self.assertFalse((self.proj / "07_render" / "chapters.txt").exists())

    def test_2_changed_input_rerenders_only_that_chapter(self) -> None:
        ch1 = self.proj / "07_render" / "chapters" / "ch01.mp4"
        ch2 = self.proj / "07_render" / "chapters" / "ch02.mp4"
        m1, m2 = ch1.stat().st_mtime_ns, ch2.stat().st_mtime_ns
        img = self.proj / "04_assets" / "images" / "ch01_s001.png"
        img.write_bytes(img.read_bytes() + b"\0")  # size change invalidates the hash
        self.assertEqual(render.main([str(self.proj), "--chapter", "ch01"]), 0)
        self.assertNotEqual(ch1.stat().st_mtime_ns, m1)
        self.assertEqual(ch2.stat().st_mtime_ns, m2)

    def test_3_placeholders_chapters_and_qa(self) -> None:
        (self.proj / "04_assets" / "images" / "ch02_s001.png").unlink()
        self.assertEqual(make_placeholders.main([str(self.proj)]), 0)
        ph = self.proj / "04_assets" / "images" / "ch02_s001.png"
        self.assertTrue(make_placeholders.is_placeholder(ph))
        self.assertFalse(make_placeholders.is_placeholder(
            self.proj / "04_assets" / "images" / "ch01_s001.png"))
        self.assertEqual(make_chapters.main([str(self.proj), "--min-seconds", "1"]), 0)
        text = (self.proj / "08_publish" / "chapters.txt").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("0:00 "))
        self.assertEqual(len(text.strip().splitlines()), 2)
        self.assertEqual(qa_check.main([str(self.proj), "--pre-render", "--deep"]), 0)  # placeholders only warn
        report = (self.proj / "08_publish" / "qa_report.md").read_text(encoding="utf-8")
        self.assertIn("仍為佔位圖", report)
        self.assertIn("完全一致", report)
        shots = json.loads((self.proj / "03_storyboard" / "shots.json").read_text(encoding="utf-8"))
        shots["chapters"][0]["segments"][0]["text"] = "changed narration"
        save_json(self.proj / "03_storyboard" / "shots.json", shots)
        self.assertEqual(qa_check.main([str(self.proj), "--pre-render"]), 1)
        report = (self.proj / "08_publish" / "qa_report.md").read_text(encoding="utf-8")
        self.assertIn("text_hash 過期", report)
        self.assertEqual(render.main([str(self.proj), "--chapter", "ch02"]), 1)  # stale audio aborts
        shots["chapters"][0]["segments"][0]["text"] = "text ch01_s001"
        save_json(self.proj / "03_storyboard" / "shots.json", shots)

    def test_4_missing_audio_manifest_gives_clear_error(self) -> None:
        bad = self.tmp / "bad"
        shutil.copytree(self.proj, bad)
        (bad / "05_audio" / "manifest.json").write_text('{"segments": {}}', encoding="utf-8")
        self.assertEqual(render.main([str(bad)]), 1)

    def test_5_stale_audio_aborts_unless_skipped(self) -> None:
        stale = self.tmp / "stale"
        shutil.copytree(self.proj, stale)
        shots = json.loads((stale / "03_storyboard" / "shots.json").read_text(encoding="utf-8"))
        shots["chapters"][0]["segments"][0]["text"] = "edited after tts"
        save_json(stale / "03_storyboard" / "shots.json", shots)
        self.assertEqual(render.main([str(stale), "--chapter", "ch01", "--preview"]), 1)
        self.assertEqual(render.main([str(stale), "--chapter", "ch01", "--preview", "--skip-checks"]), 0)

    def test_6_subtitles_are_burned_into_the_clips(self) -> None:
        def frame(path: Path) -> bytes:
            return subprocess.run(["ffmpeg", "-v", "error", "-ss", "3.0", "-i", str(path), "-frames:v", "1",
                                   "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True,
                                  check=True).stdout

        subbed = self.tmp / "subbed"
        shutil.copytree(self.proj, subbed)
        self.assertEqual(render.main([str(subbed), "--chapter", "ch01"]), 0)
        with_subs = frame(subbed / "07_render" / "chapters" / "ch01.mp4")
        self.assertEqual(render.main([str(subbed), "--chapter", "ch01", "--no-subs"]), 0)
        without = frame(subbed / "07_render" / "chapters" / "ch01.mp4")
        self.assertEqual(len(with_subs), len(without))
        self.assertNotEqual(with_subs, without, "cue 2.5-4.5 s must appear on the frame at 3.0 s")


class ClipCueTests(unittest.TestCase):
    def test_cues_are_clipped_and_rebased_to_the_clip(self) -> None:
        shots, manifest = make_shots([[2.0]])
        item = build_timeline(make_cfg(), shots, manifest)[1]  # segment: 2.5 s .. 4.75 s
        cues = [(1.0, 3.0, "early"), (3.5, 4.0, "mid"), (4.7, 6.0, "tail"), (6.0, 7.0, "later")]
        got = render.cues_for_item(cues, [c[0] for c in cues], item, 30, 2.0)
        self.assertEqual([c[2] for c in got], ["early", "mid", "tail"])
        self.assertEqual(got[0][:2], (0.0, 0.5))
        self.assertEqual(got[1][:2], (1.0, 1.5))

    def test_tiny_overlap_is_dropped(self) -> None:
        shots, manifest = make_shots([[2.0]])
        item = build_timeline(make_cfg(), shots, manifest)[1]
        cues = [(4.76, 5.5, "sliver")]  # clip ends at frame 143 = 4.7667 s
        self.assertEqual(render.cues_for_item(cues, [4.76], item, 30, 1.0), ())


class QaUnitTests(unittest.TestCase):
    def test_expected_hash_matches_tts_batch_formula(self) -> None:
        cfg = make_cfg(voice="v", tts_rate="+0%", pronunciations={"重慶": "崇慶"})
        import hashlib
        want = hashlib.sha1(("v" + "+0%" + "到崇慶去").encode("utf-8")).hexdigest()
        self.assertEqual(qa_check.expected_text_hash(cfg, "到重慶去"), want)

    def test_srt_parse(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        p = tmp / "a.srt"
        p.write_text("1\n00:00:01,000 --> 00:01:02,500\nx\n", encoding="utf-8")
        self.assertEqual(qa_check.parse_srt(p), [(1.0, 62.5)])

    def test_sources_coverage(self) -> None:
        seg = {"id": "ch01_s002", "image": "04_assets/images/shot.png", "source_ref": "https://x.test/a"}
        self.assertTrue(qa_check.is_covered(seg, "ch01_s002,https://x"))
        self.assertTrue(qa_check.is_covered(seg, "shot.png,site"))
        self.assertTrue(qa_check.is_covered(seg, "https://x.test/a"))
        self.assertFalse(qa_check.is_covered(seg, "something else"))
        self.assertFalse(qa_check.is_covered({"id": "z", "source_ref": ""}, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
