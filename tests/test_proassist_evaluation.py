import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from esp32_collector.evaluation_data import load_cases
from esp32_collector.proassist_score import _frame_outputs, _metrics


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
        gen = SimpleNamespace(gen="Prediction", frame_idx_in_stream=1)
        ref = SimpleNamespace(ref="Reference", frame_idx_in_stream=2)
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
