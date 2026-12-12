"""Tests for recap_common (timeline, hashing, text, srt) and the ffmpeg audio helpers."""

from __future__ import annotations

import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import ffmpeg_utils  # noqa: E402
import recap_common as rc  # noqa: E402
import render_audio  # noqa: E402

HAS_FFMPEG = shutil.which("ffmpeg") is not None


def shots_and_manifest(samples_by_chapter: list[list[int]]) -> tuple[dict, dict]:
    chapters, audio = [], {}
    for ci, sample_list in enumerate(samples_by_chapter, 1):
        segs = []
        for si, n in enumerate(sample_list, 1):
            sid = f"ch{ci:02d}_s{si:03d}"
            segs.append({"id": sid, "text": f"t{sid}"})
            audio[sid] = {"file": f"05_audio/{sid}.mp3", "samples": n, "duration": n / rc.SAMPLE_RATE}
        chapters.append({"id": f"ch{ci:02d}", "title": f"c{ci}", "segments": segs})
    return {"chapters": chapters}, {"segments": audio}


class TimelineTests(unittest.TestCase):
    def test_long_film_has_no_drift(self) -> None:
        rng = random.Random(3)
        chapters = [[rng.randint(40_000, 900_000) for _ in range(400)] for _ in range(6)]  # 2400 segments
        shots, manifest = shots_and_manifest(chapters)
        timeline = rc.build_timeline({**rc.DEFAULTS}, shots, manifest)
        want = 6 * 120_000 + sum(sum(c) + 12_000 * len(c) for c in chapters)
        self.assertEqual(timeline[-1].end_sample, want)  # exact integers, no float accumulation
        for fps in (24, 25, 30, 60):
            frames = sum(rc.frames_for(it, fps) for it in timeline)
            self.assertEqual(frames, rc.frame_at(want, fps), f"fps={fps}")
            running = 0
            for it in timeline[:200]:
                self.assertEqual(rc.frame_at(it.sample_span[0], fps), running)
                running += rc.frames_for(it, fps)

    def test_frame_at_ties_round_up_exactly(self) -> None:
        self.assertEqual(rc.frame_at(800, 30), 1)  # 0.5 frame -> up
        self.assertEqual(rc.frame_at(799, 30), 0)
        self.assertEqual(rc.frame_at(2400, 30), 2)

    def test_legacy_manifest_without_samples_uses_duration(self) -> None:
        shots, manifest = shots_and_manifest([[96_000]])
        del manifest["segments"]["ch01_s001"]["samples"]
        manifest["segments"]["ch01_s001"]["duration"] = 2.0
        item = rc.build_timeline({**rc.DEFAULTS}, shots, manifest)[1]
        self.assertEqual(item.end_sample - item.start_sample, 96_000 + 12_000)

    def test_missing_audio_and_duplicate_ids_raise(self) -> None:
        shots, manifest = shots_and_manifest([[1000, 1000]])
        del manifest["segments"]["ch01_s002"]
        with self.assertRaisesRegex(KeyError, "no audio"):
            rc.build_timeline({**rc.DEFAULTS}, shots, manifest)
        shots, manifest = shots_and_manifest([[1000]])
        shots["chapters"][0]["segments"].append(dict(shots["chapters"][0]["segments"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            rc.build_timeline({**rc.DEFAULTS}, shots, manifest)

    def test_defaults_subtitle_width_is_16(self) -> None:
        self.assertEqual(rc.DEFAULTS["subtitle_max_chars_per_line"], 16)


class HashAndTextTests(unittest.TestCase):
    def test_expected_hash_matches_formula_with_pronunciations(self) -> None:
        import hashlib
        cfg = {**rc.DEFAULTS, "voice": "v", "tts_rate": "+0%", "pronunciations": {"重慶": "崇慶"}}
        want = hashlib.sha1(("v" + "+0%" + "到崇慶去").encode("utf-8")).hexdigest()
        self.assertEqual(rc.expected_text_hash(cfg, "到重慶去"), want)

    def test_longest_pronunciation_key_wins(self) -> None:
        spoken, _ = rc.apply_pronunciations("重慶市", {"重慶": "A", "重慶市": "B"})
        self.assertEqual(spoken, "B")

    def test_audio_status_reports_missing_stale_and_nofile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "05_audio").mkdir()
            (root / "05_audio" / "ch01_s001.mp3").write_bytes(b"x")
            cfg = {**rc.DEFAULTS}
            shots = {"chapters": [{"id": "ch01", "title": "t", "segments": [
                {"id": "ch01_s001", "text": "甲"}, {"id": "ch01_s002", "text": "乙"},
                {"id": "ch01_s003", "text": "丙"}]}]}
            manifest = {"segments": {
                "ch01_s001": {"file": "05_audio/ch01_s001.mp3", "text_hash": "old"},
                "ch01_s003": {"file": "05_audio/ch01_s003.mp3", "text_hash": rc.expected_text_hash(cfg, "丙")},
            }}
            st = rc.audio_status(root, cfg, shots, manifest)
            self.assertEqual((st.missing, st.stale, st.nofile), (["ch01_s002"], ["ch01_s001"], ["ch01_s003"]))
            self.assertFalse(st.ok)

    def test_resolve_image_prefers_declared_then_falls_back_to_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "04_assets" / "images").mkdir(parents=True)
            seg = {"id": "ch01_s001", "image": "04_assets/images/shared.png"}
            self.assertIsNone(rc.resolve_image(root, seg))
            (root / "04_assets" / "images" / "ch01_s001.jpg").write_bytes(b"x")
            self.assertEqual(rc.resolve_image(root, seg).name, "ch01_s001.jpg")
            (root / "04_assets" / "images" / "shared.png").write_bytes(b"x")
            self.assertEqual(rc.resolve_image(root, seg).name, "shared.png")

    def test_sentence_helpers_are_shared(self) -> None:
        import build_subs
        import script_to_shots
        self.assertIs(script_to_shots.split_sentences, rc.split_sentences)
        self.assertIs(build_subs.split_clauses, rc.split_clauses)


class IoTests(unittest.TestCase):
    def test_parse_srt_handles_bom_crlf_and_multiline(self) -> None:
        text = (rc.BOM + "1\r\n00:00:01,000 --> 00:00:02,500\r\n第一行\r\n第二行\r\n\r\n"
                "2\r\n00:01:00,000 --> 00:01:01,000\r\nx\r\n")
        self.assertEqual(rc.parse_srt(text), [(1.0, 2.5, "第一行\n第二行"), (60.0, 61.0, "x")])

    def test_json_roundtrip_bom_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a" / "b.json"
            rc.save_json(path, {"k": "中文"})
            self.assertEqual(rc.load_json(path), {"k": "中文"})
            self.assertFalse(path.with_name("b.json.tmp").exists())
            path.write_bytes(bytes([0xEF, 0xBB, 0xBF]) + b"{}")  # Notepad-style BOM
            self.assertEqual(rc.load_json(path), {})


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not available")
class DecodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mp3 = self.tmp / "a.mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=300:duration=1.5:sample_rate=24000", "-ac", "1", str(self.mp3)],
                       check=True)

    def test_pcm_sample_count_is_48k_and_matches_segment_wav(self) -> None:
        n = ffmpeg_utils.pcm_sample_count(self.mp3)
        self.assertAlmostEqual(n / rc.SAMPLE_RATE, 1.5, delta=0.06)
        out = self.tmp / "o.wav"
        res = render_audio.segment_wav(self.mp3, n + 4800, out)
        self.assertEqual((res.decoded, res.trimmed), (n, 0))
        import wave
        with wave.open(str(out)) as wav:
            self.assertEqual((wav.getnframes(), wav.getframerate(), wav.getnchannels()),
                             (n + 4800, 48000, 2))

    def test_trimming_is_reported(self) -> None:
        n = ffmpeg_utils.pcm_sample_count(self.mp3)
        res = render_audio.segment_wav(self.mp3, n - 10_000, self.tmp / "o.wav")
        self.assertEqual(res.trimmed, 10_000)

    def test_undecodable_file_raises_clear_error(self) -> None:
        bad = self.tmp / "bad.mp3"
        bad.write_bytes(b"not audio at all")
        with self.assertRaises(ffmpeg_utils.FfmpegError):
            ffmpeg_utils.decode_pcm(bad)


if __name__ == "__main__":
    unittest.main()
