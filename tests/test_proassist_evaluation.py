from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from esp32_collector.evaluation_data import EvaluationCase, load_cases
from esp32_collector.proassist_score import _frame_outputs, _match_source_times, _metrics, _source_outputs
from esp32_collector.proassist_source import SOURCE_TIMELINE, use_source_videos


class ProAssistSplitTests(unittest.TestCase):
    def test_test_split_uses_filtered_dialogues_and_pre_turn_reference_frame(self):
        def write(path, value):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value), encoding="utf-8")

        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "curated_manifest.json"
            subset = root / "processed_data" / "wtag"
            records = [
                {"subset": "wtag", "split": split, "video_uid": split, "frame_rel_path": f"{split}.arrow"}
                for split in ("val", "test", "train")
            ]
            write(manifest, records)
            write(subset / "val_test_split.json", {"val": ["val"], "test": ["test"]})
            write(subset / "curated_dialogs.json", [])
            write(subset / "generated_dialogs" / "test_filtered.json", [{
                "video_uid": "test",
                "parsed_video_anns": {"video_start_time": 5.2},
                "conversations": [{"conversation": [
                    {"role": "user", "time": 5.2, "content": "Task"},
                    {"role": "assistant", "time": 5.2, "content": "Reference"},
                ]}],
            }])
            with patch("esp32_collector.evaluation_data._arrow_frame_count", return_value=16) as frame_count:
                cases = list(load_cases("proassist", manifest, split="test"))
            frame_count.assert_called_once_with(root / "test.arrow")

        case, = cases
        self.assertEqual((case.id, case.split, case.subset), ("proassist:test:0", "test", "wtag"))
        self.assertEqual((case.start_s, case.stop_s, case.prompt), (5.0, 5.5, ""))
        self.assertEqual(case.prompts, ((5.5, "Task"),))
        target, = case.targets
        self.assertEqual((target["reference_time_s"], target["expected"]), (5.5, "Reference"))

    def test_source_video_remaps_case_prompts_and_reference_windows(self):
        case = EvaluationCase(
            "proassist", "proassist:clip:0", "clip", Path("clip.arrow"), "", (
                {"reference_time_s": 1.0, "expected": "First", "labels": "relevant"},
                {"reference_time_s": 1.5, "expected": "Second"},
            ),
            start_s=0.5, stop_s=1.5, prompts=((0.5, "Start"), (1.0, "Continue")),
            subset="holoassist", split="test",
        )
        video = Path("clip.mp4")
        with patch("esp32_collector.proassist_source._source_times", return_value=[0, 0.46, 0.93, 1.4]) as times:
            aligned, = use_source_videos([case], {"clip": video})
        times.assert_called_once_with(video, case.media)
        self.assertEqual((aligned.media, aligned.media_timeline, aligned.split), (video, SOURCE_TIMELINE, "test"))
        self.assertEqual((aligned.start_s, aligned.stop_s), (0.46, 1.4))
        self.assertEqual(aligned.prompts, ((0.46, "Start"), (0.93, "Continue")))
        first, second = aligned.targets
        self.assertEqual((first["reference_time_s"], second["reference_time_s"]), (0.93, 1.4))
        self.assertEqual(first["labels"], "relevant")
        self.assertAlmostEqual(first["end_s"], 1.165)
        self.assertEqual(first["end_s"], second["start_s"])


class ProAssistScoreTests(unittest.TestCase):
    def test_prediction_and_reference_found_on_frame_timeline(self):
        record = {
            "id": "sample", "start_s": 1.0, "stop_s": 2.0,
            "targets": [{"reference_time_s": 2.0, "expected": "Reference"}],
            "events": [{"type": "message", "frame_id": 2, "payload": {"text": "Prediction"}}],
            "frame_times_ns": [1_000_000_000, 1_500_000_000, 2_000_000_000],
        }
        frames = _frame_outputs(record, SimpleNamespace)
        self.assertEqual([(f.gen, f.ref) for f in frames], [("", ""), ("Prediction", ""), ("", "Reference")])
        self.assertEqual([f.timestamp_in_stream for f in frames], [0.5, 1.0, 1.5])

    def test_official_matching_aggregate_penalizes_mismatches_and_extra_events(self):
        gen = SimpleNamespace(gen="Prediction", timestamp_in_stream=1.0)
        ref = SimpleNamespace(ref="Reference", timestamp_in_stream=1.5)
        matches = [SimpleNamespace(matched=[(gen, ref), (gen, ref)], semantic_scores=[0.8, 0.5],
                                   missed=[ref], redundant=[gen])]

        def nlg(refs, hyps):
            self.assertEqual(refs, {"0": ["Reference"]})
            self.assertEqual(hyps, {"0": "Prediction"})
            return {"METEOR": 0.4}

        report = _metrics(matches, nlg)
        self.assertEqual(report["num_matched"], 1)
        self.assertEqual(report["num_mismatched"], 1)
        self.assertAlmostEqual(report["F1"], 1 / 3)
        self.assertAlmostEqual(report["missing_rate"], 1 / 3)
        self.assertAlmostEqual(report["redundant_rate"], 1 / 3)
        self.assertEqual(report["jaccard_index"], 0.25)
        self.assertEqual(report["time_diff"], 0.5)
        self.assertAlmostEqual(report["semantic_score"], 0.65)
        self.assertEqual(report["METEOR_w"], 0.1)

    @unittest.skipUnless(find_spec("scipy"), "requires ProAssist's scoring dependencies")
    def test_source_scoring_keeps_multiple_utterances_within_half_a_second(self):
        record = {
            "id": "sample", "start_s": 4.1,
            "targets": [{"reference_time_s": 4.2, "expected": "One"},
                        {"reference_time_s": 4.44, "expected": "Two"}],
            "events": [{"type": "message", "frame_id": i, "payload": {"text": value}}
                       for i, value in enumerate(("One", "Two", "Late"), 1)],
            "frame_times_ns": [4_250_000_000, 4_425_000_000, 8_000_000_000],
        }
        refs, gens = _source_outputs(record, SimpleNamespace)
        match = _match_source_times(
            refs, gens, (-1.5, 2.5), lambda texts: [0.1 if gen == ref else 0.9 for gen, ref in texts],
            lambda matched, missed, redundant, costs, scores: SimpleNamespace(
                matched=matched, missed=missed, redundant=redundant, semantic_scores=scores,
            ),
        )
        report = _metrics([match], lambda _refs, _hyps: {})
        self.assertEqual((report["num_matched"], report["num_missed"], report["num_redundant"]), (2, 0, 1))
        self.assertAlmostEqual(report["time_diff"], 0.0325)
