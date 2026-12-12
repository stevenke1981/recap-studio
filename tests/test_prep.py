"""Unit tests for script_to_shots / tts_batch / build_subs (stdlib unittest).

Run: python -m unittest discover -s D:\\recap-studio\\tests
TTS and ffprobe are mocked; no network is used.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_subs  # noqa: E402
import script_to_shots as sts  # noqa: E402
import tts_batch  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_project(root: Path, script: str, cfg: dict | None = None) -> Path:
    write(root / "project.json", json.dumps({"slug": "t", **(cfg or {})}, ensure_ascii=False))
    write(root / "02_script" / "script.md", script)
    return root


class SplittingTests(unittest.TestCase):
    def test_sentences_keep_punctuation_and_closing_quotes(self):
        self.assertEqual(sts.split_sentences("他說：「走吧。」然後離開！好嗎？"),
                         ["他說：「走吧。」", "然後離開！", "好嗎？"])

    def test_chunk_accumulates_without_cutting_sentence(self):
        text = "甲" * 10 + "。" + "乙" * 10 + "。" + "丙" * 10 + "。"  # 11 chars each
        self.assertEqual(sts.chunk_text(text, 25), ["甲" * 10 + "。" + "乙" * 10 + "。", "丙" * 10 + "。"])

    def test_sentence_longer_than_limit_is_cut_at_commas(self):
        text = "甲" * 10 + "，" + "乙" * 10 + "，" + "丙" * 10 + "。"
        chunks = sts.chunk_text(text, 25)
        self.assertEqual("".join(chunks), text)
        self.assertEqual(chunks, ["甲" * 10 + "，" + "乙" * 10 + "，", "丙" * 10 + "。"])

    def test_sentence_exactly_at_limit_is_not_cut(self):
        text = "甲" * 9 + "，" + "乙" * 9 + "。"
        self.assertEqual(sts.chunk_text(text, 20), [text])


class ParseScriptTests(unittest.TestCase):
    SCRIPT = (
        "# 片名\n\n## 第一章 開始\n<!-- image: 海邊 -->\n第一段一句。第二句。\n\n"
        "<!-- note: 不念 -->\n第二段。\n\n## 第二章 結束\n最後一段。\n"
    )

    def test_title_and_notes_are_not_narrated(self):
        chapters, _ = sts.parse_script(self.SCRIPT)
        spoken = "".join(p["text"] for c in chapters for p in c["paragraphs"])
        self.assertNotIn("片名", spoken)
        self.assertNotIn("不念", spoken)
        self.assertEqual([c["title"] for c in chapters], ["第一章 開始", "第二章 結束"])

    def test_image_comment_applies_to_next_paragraph_only(self):
        chapters, _ = sts.parse_script(self.SCRIPT)
        paras = chapters[0]["paragraphs"]
        self.assertEqual(paras[0]["image_prompt"], "海邊")
        self.assertEqual(paras[1]["image_prompt"], "")

    def test_image_comment_applies_to_first_segment_only(self):
        chapters, _ = sts.parse_script("## 章\n<!-- image: P -->\n" + "甲" * 40 + "。" + "乙" * 40 + "。\n")
        segs = sts.build_shots("t", chapters, 60)["chapters"][0]["segments"]
        self.assertEqual([s["image_prompt"] for s in segs], ["P", ""])

    def test_ids_defaults_and_motion_rotation(self):
        chapters, _ = sts.parse_script("## A\n" + "。\n\n".join("句" * 30 for _ in range(6)) + "。\n## B\n再來。\n")
        shots = sts.build_shots("demo", chapters, 40)
        segs = shots["chapters"][0]["segments"]
        self.assertEqual(segs[0]["id"], "ch01_s001")
        self.assertEqual(shots["chapters"][1]["segments"][0]["id"], "ch02_s001")
        self.assertEqual(segs[0]["image"], "04_assets/images/ch01_s001.png")
        self.assertEqual([s["motion"] for s in segs[:5]],
                         ["zoom_in", "zoom_out", "pan_left", "pan_right", "zoom_in"])
        self.assertTrue(all(s["source"] == "ai" and s["source_ref"] == "" for s in segs))

    def test_narration_before_first_heading_gets_warning(self):
        chapters, warnings = sts.parse_script("開場白。\n\n## 一\n正文。\n")
        self.assertEqual(chapters[0]["title"], "開場")
        self.assertTrue(warnings)


class GroupingTests(unittest.TestCase):
    SCRIPT = ("## 章一\n第一段。\n\n第二段。\n\n<!-- image: 新場景 -->\n第三段。\n\n第四段。\n\n"
              "## 章二\n第五段。\n\n<!-- image: 圖 -->\n第六段。\n")

    def _segments(self, group=True):
        chapters, _ = sts.parse_script(self.SCRIPT)
        shots = sts.build_shots("t", chapters, 60, group)
        return [s for c in shots["chapters"] for s in c["segments"]]

    def test_paragraphs_without_comment_share_previous_image(self):
        images = [s["image"] for s in self._segments()]
        self.assertEqual(images, ["04_assets/images/ch01_s001.png"] * 2 + ["04_assets/images/ch01_s003.png"] * 2
                         + ["04_assets/images/ch02_s001.png", "04_assets/images/ch02_s002.png"])

    def test_no_group_gives_every_segment_its_own_image(self):
        segs = self._segments(group=False)
        self.assertEqual([s["image"] for s in segs], [f"04_assets/images/{s['id']}.png" for s in segs])

    def test_long_commented_paragraph_shares_one_image_across_its_segments(self):
        chapters, _ = sts.parse_script("## 章\n<!-- image: P -->\n" + "甲" * 40 + "。" + "乙" * 40 + "。\n")
        segs = sts.build_shots("t", chapters, 60)["chapters"][0]["segments"]
        self.assertEqual(len({s["image"] for s in segs}), 1)
        self.assertEqual([s["image_prompt"] for s in segs], ["P", ""])

    def test_subheadings_with_hashes_are_not_narrated(self):
        chapters, warnings = sts.parse_script("## 章\n### 小節\n正文。\n#### 更小\n")
        spoken = "".join(p["text"] for c in chapters for p in c["paragraphs"])
        self.assertEqual(spoken, "正文。")
        self.assertEqual(warnings, [])

    def test_hash_without_space_warns_but_is_kept(self):
        chapters, warnings = sts.parse_script("## 章\n##忘了空格\n")
        self.assertTrue(warnings)
        self.assertIn("##忘了空格", chapters[0]["paragraphs"][0]["text"])

    def test_bom_script_still_ignores_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p"
            write(root / "project.json", "{}")
            (root / "02_script").mkdir()
            (root / "02_script" / "script.md").write_bytes("# 片名\n\n## 章\n正文。\n".encode("utf-8-sig"))
            shots, _, _ = sts.convert(root)
            self.assertEqual(shots["chapters"][0]["segments"][0]["text"], "正文。")


class ConvertTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        make_project(self.root, "## 章\n第一句。第二句。\n\n第三句。\n")
        self.shots_path = self.root / "03_storyboard" / "shots.json"

    def test_missing_script_raises_clear_error(self):
        (self.root / "02_script" / "script.md").unlink()
        with self.assertRaisesRegex(sts.ScriptError, "script not found"):
            sts.convert(self.root)

    def test_existing_fields_preserved_when_text_same(self):
        sts.convert(self.root)
        data = json.loads(self.shots_path.read_text(encoding="utf-8"))
        seg = data["chapters"][0]["segments"][0]
        seg.update(image="04_assets/images/custom.png", image_prompt="手寫", motion="static",
                   source="stock", source_ref="http://x")
        self.shots_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        shots, kept, _ = sts.convert(self.root)
        new = shots["chapters"][0]["segments"][0]
        self.assertEqual((new["image"], new["image_prompt"], new["motion"], new["source"], new["source_ref"]),
                         ("04_assets/images/custom.png", "手寫", "static", "stock", "http://x"))
        self.assertEqual(kept, 2)

    def test_changed_text_is_not_preserved_and_force_overwrites(self):
        sts.convert(self.root)
        data = json.loads(self.shots_path.read_text(encoding="utf-8"))
        data["chapters"][0]["segments"][0]["motion"] = "static"
        self.shots_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        write(self.root / "02_script" / "script.md", "## 章\n改過的句子。\n\n第三句。\n")
        shots, _, _ = sts.convert(self.root)
        self.assertNotEqual(shots["chapters"][0]["segments"][0]["motion"], "static")
        data["chapters"][0]["segments"][0]["motion"] = "static"
        write(self.root / "02_script" / "script.md", "## 章\n第一句。第二句。\n\n第三句。\n")
        self.shots_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        shots, kept, _ = sts.convert(self.root, force=True)
        self.assertEqual(kept, 0)
        self.assertEqual(shots["chapters"][0]["segments"][0]["motion"], "zoom_in")

    def test_summary_uses_250_chars_per_minute(self):
        shots, _, _ = sts.convert(self.root)
        info = sts.summarize(shots)
        self.assertEqual((info["chapters"], info["segments"]), (1, 2))
        self.assertAlmostEqual(info["minutes"], info["chars"] / 250)


class PronunciationTests(unittest.TestCase):
    def test_replacement_and_index_map(self):
        spoken, idx = tts_batch.apply_pronunciations("到重慶去。", {"重慶": "崇慶慶"})
        self.assertEqual(spoken, "到崇慶慶去。")
        self.assertEqual(len(idx), len("到重慶去。") + 1)
        self.assertEqual(idx[0], 0)
        self.assertEqual(idx[3], 4)  # '去' starts after the 3-char replacement
        self.assertEqual(idx[-1], len(spoken))

    def test_hash_depends_on_voice_rate_and_spoken_text(self):
        base = tts_batch.text_hash("v", "+0%", "你好")
        self.assertEqual(base, tts_batch.text_hash("v", "+0%", "你好"))
        self.assertNotEqual(base, tts_batch.text_hash("v2", "+0%", "你好"))
        self.assertNotEqual(base, tts_batch.text_hash("v", "+10%", "你好"))
        self.assertNotEqual(base, tts_batch.text_hash("v", "+0%", "你好嗎"))


class SubTimingTests(unittest.TestCase):
    def test_even_split_when_no_events(self):
        subs = tts_batch.make_subs("甲甲。乙乙乙乙。", "甲甲。乙乙乙乙。", list(range(9)), [], 6.0, 36)
        self.assertEqual([s["text"] for s in subs], ["甲甲。", "乙乙乙乙。"])
        self.assertAlmostEqual(subs[0]["end"], 2.25)
        self.assertAlmostEqual(subs[1]["end"], 6.0)

    def test_word_events_set_piece_times(self):
        text = "你好。再見。"
        events = [{"start": 0.1, "end": 0.5, "text": "你好"}, {"start": 1.0, "end": 1.6, "text": "再見"}]
        subs = tts_batch.make_subs(text, text, list(range(len(text) + 1)), events, 2.0, 36)
        self.assertAlmostEqual(subs[0]["start"], 0.1)
        self.assertAlmostEqual(subs[0]["end"], 0.5, delta=0.01)
        self.assertAlmostEqual(subs[1]["start"], 1.0, delta=0.01)
        self.assertAlmostEqual(subs[1]["end"], 1.6, delta=0.01)  # ends with the last spoken word

    def test_subtitle_text_keeps_original_when_pronunciation_replaced(self):
        text = "到重慶去。"
        spoken, idx = tts_batch.apply_pronunciations(text, {"重慶": "崇慶"})
        events = [{"start": 0.0, "end": 1.0, "text": "到崇慶去"}]
        subs = tts_batch.make_subs(text, spoken, idx, events, 1.0, 36)
        self.assertEqual(subs[0]["text"], "到重慶去。")

    def test_unmatched_events_fall_back_to_even_split(self):
        events = [{"start": 0.0, "end": 1.0, "text": "完全不同"}]
        subs = tts_batch.make_subs("甲。乙。", "甲。乙。", list(range(5)), events, 4.0, 36)
        self.assertAlmostEqual(subs[0]["end"], 2.0)


class ManifestCacheTests(unittest.TestCase):
    """run_tts with synthesize/probe_duration mocked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = make_project(
            Path(self._tmp.name) / "proj",
            "## 一\n第一句。\n\n第二句，含重慶。\n\n## 二\n第三句。\n",
            {"pronunciations": {"重慶": "崇慶"}},
        )
        sts.convert(self.root)
        self.calls: list[str] = []
        self.fail_texts: set[str] = set()

        async def fake_synth(text, voice, rate, boundary):
            self.calls.append(text)
            if any(f in text for f in self.fail_texts):
                raise RuntimeError("boom")
            return b"ID3fake", [{"start": 0.0, "end": 1.0, "text": text.rstrip("。")}]

        for target, repl in (("synthesize", fake_synth), ("measure_samples", lambda p: 120000)):
            patcher = mock.patch.object(tts_batch, target, repl)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tts(self, **kw):
        return asyncio.run(tts_batch.run_tts(self.root, backoff=0, **kw))

    def manifest(self):
        return json.loads((self.root / "05_audio" / "manifest.json").read_text(encoding="utf-8"))

    def test_generates_all_and_writes_manifest(self):
        res = self.run_tts()
        self.assertEqual(len(res["done"]), 3)
        seg = self.manifest()["segments"]["ch01_s001"]
        self.assertEqual((seg["file"], seg["duration"]), ("05_audio/ch01_s001.mp3", 2.5))
        self.assertTrue((self.root / seg["file"]).is_file())
        self.assertEqual(len(seg["text_hash"]), 40)
        self.assertEqual((seg["samples"], seg["boundary"]), (120000, "WordBoundary"))

    def test_second_run_is_fully_cached(self):
        self.run_tts()
        self.calls.clear()
        res = self.run_tts()
        self.assertEqual((self.calls, len(res["skipped"]), res["done"]), ([], 3, []))

    def test_pronunciation_sent_to_tts_but_not_to_subs(self):
        self.run_tts()
        self.assertTrue(any("崇慶" in c for c in self.calls))
        subs = self.manifest()["segments"]["ch01_s002"]["subs"]
        self.assertIn("重慶", "".join(s["text"] for s in subs))
        self.assertNotIn("崇慶", "".join(s["text"] for s in subs))

    def test_changing_pronunciation_regenerates_only_affected(self):
        self.run_tts()
        self.calls.clear()
        cfg = json.loads((self.root / "project.json").read_text(encoding="utf-8"))
        cfg["pronunciations"] = {"重慶": "蟲慶"}
        write(self.root / "project.json", json.dumps(cfg, ensure_ascii=False))
        res = self.run_tts()
        self.assertEqual(res["done"], ["ch01_s002"])

    def test_missing_mp3_triggers_regeneration(self):
        self.run_tts()
        (self.root / "05_audio" / "ch02_s001.mp3").unlink()
        self.assertEqual(self.run_tts()["done"], ["ch02_s001"])

    def test_changing_boundary_resynthesizes(self):
        self.run_tts()
        self.calls.clear()
        res = self.run_tts(boundary="SentenceBoundary")
        self.assertEqual(len(res["done"]), 3)
        self.assertEqual(self.manifest()["segments"]["ch01_s001"]["boundary"], "SentenceBoundary")
        self.calls.clear()
        self.assertEqual(self.run_tts(boundary="SentenceBoundary")["done"], [])

    def test_legacy_entries_are_only_remeasured(self):
        self.run_tts()
        data = self.manifest()
        for entry in data["segments"].values():
            del entry["samples"], entry["boundary"]  # shape written by older versions
            entry["duration"] = 2.4
        write(self.root / "05_audio" / "manifest.json", json.dumps(data))
        self.calls.clear()
        res = self.run_tts()
        self.assertEqual((self.calls, res["done"], len(res["remeasured"])), ([], [], 3))
        seg = self.manifest()["segments"]["ch01_s001"]
        self.assertEqual((seg["samples"], seg["duration"]), (120000, 2.5))

    def test_force_regenerates_everything(self):
        self.run_tts()
        self.assertEqual(len(self.run_tts(force=True)["done"]), 3)

    def test_only_restricts_to_chapter(self):
        res = self.run_tts(only="ch02")
        self.assertEqual(res["done"], ["ch02_s001"])
        self.assertNotIn("ch01_s001", self.manifest()["segments"])
        with self.assertRaisesRegex(tts_batch.TtsError, "unknown chapter"):
            self.run_tts(only="ch09")

    def test_failures_retry_then_reported_and_others_saved(self):
        self.fail_texts = {"第三句"}
        res = self.run_tts(retries=3)
        self.assertEqual(list(res["failed"]), ["ch02_s001"])
        self.assertEqual(sum("第三句" in c for c in self.calls), 4)  # 1 try + 3 retries
        self.assertIn("ch01_s001", self.manifest()["segments"])
        self.assertNotIn("ch02_s001", self.manifest()["segments"])

    def test_cli_exit_code_is_1_on_failure(self):
        self.fail_texts = {"第三句"}
        with mock.patch.object(tts_batch, "BACKOFF_BASE_SECONDS", 0), \
                mock.patch.object(tts_batch, "RETRIES", 0), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(tts_batch.main([str(self.root)]), 1)

    def test_unsupported_engine_is_rejected(self):
        write(self.root / "project.json", json.dumps({"slug": "t", "tts_engine": "other"}))
        with self.assertRaisesRegex(tts_batch.TtsError, "not supported"):
            self.run_tts()


class SrtTests(unittest.TestCase):
    CFG = {"chapter_card_seconds": 2.5, "segment_gap_seconds": 0.25, "subtitle_max_chars_per_line": 8}

    def test_wrap_lines_and_trailing_punctuation(self):
        self.assertEqual(build_subs.wrap_lines("甲甲甲甲，乙乙乙乙，丙丙丙丙。", 8), ["甲甲甲甲，", "乙乙乙乙，", "丙丙丙丙。"])
        self.assertEqual(build_subs.strip_line_end("你好，"), "你好")
        self.assertEqual(build_subs.strip_line_end("他說走吧。」"), "他說走吧」")
        self.assertEqual(build_subs.strip_line_end("真的嗎？"), "真的嗎？")

    def test_two_lines_max_and_proportional_split(self):
        text = "甲甲甲甲，乙乙乙乙，丙丙丙丙，丁丁丁丁。"
        cues = build_subs.split_cue(10.0, 18.0, text, 8)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0][2], "甲甲甲甲\n乙乙乙乙")
        self.assertEqual(cues[1][2], "丙丙丙丙\n丁丁丁丁")
        self.assertAlmostEqual(cues[0][0], 10.0)
        self.assertAlmostEqual(cues[0][1], 14.0)
        self.assertAlmostEqual(cues[1][1], 18.0)
        self.assertTrue(all(c[2].count("\n") <= 1 for c in cues))

    def test_unpunctuated_long_text_is_hard_split_evenly(self):
        lines = build_subs.wrap_lines("甲" * 12, 8)
        self.assertEqual([len(x) for x in lines], [6, 6])

    def test_srt_times_follow_timeline_with_card_and_gap(self):
        shots = {"chapters": [{"id": "ch01", "title": "一", "segments": [
            {"id": "ch01_s001", "text": "你好。"}, {"id": "ch01_s002", "text": "再見。"}]}]}
        manifest = {"segments": {
            "ch01_s001": {"duration": 2.0, "subs": [{"start": 0.0, "end": 2.0, "text": "你好。"}]},
            "ch01_s002": {"duration": 3.0, "subs": []}}}
        cues = build_subs.build_cues({**build_subs.load_project(Path("nonexistent")), **self.CFG}, shots, manifest)
        self.assertEqual([(round(c[0], 3), round(c[1], 3), c[2]) for c in cues],
                         [(2.5, 4.5, "你好"), (4.75, 7.75, "再見")])
        srt = build_subs.render_srt(cues)
        self.assertTrue(srt.startswith("1\n00:00:02,500 --> 00:00:04,500\n你好\n\n2\n00:00:04,750 --> 00:00:07,750\n再見\n"))

    def test_build_writes_utf8_srt_and_errors_when_audio_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_project(Path(tmp) / "p", "## 章\n你好。\n")
            sts.convert(root)
            with self.assertRaisesRegex(KeyError, "no audio"):
                build_subs.build(root)
            write(root / "05_audio" / "manifest.json", json.dumps(
                {"segments": {"ch01_s001": {"file": "x", "duration": 1.5, "text_hash": "h", "subs": []}}}))
            out, count, last = build_subs.build(root)
            self.assertEqual(count, 1)
            self.assertIn("你好", out.read_text(encoding="utf-8"))
            self.assertAlmostEqual(last, 4.0)


if __name__ == "__main__":
    unittest.main()
