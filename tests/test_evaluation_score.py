import unittest

from esp32_collector.evaluation_score import score_records


class OfflineScoringTests(unittest.TestCase):
    def test_scoring_uses_media_time_and_counts_missing_outputs(self):
        def message(frame, text):
            return {"type": "message", "frame_id": frame, "payload": {"text": text}, "capture_to_return_ms": frame}

        record = {
            "dataset": "proassist", "id": "test", "pipeline": "proassist", "status": "completed",
            "frame_times_ns": [1_000_000_000, 2_000_000_000, 3_000_000_000],
            "events": [message(1, "pick up a cup"), message(3, "take a break")],
            "targets": [
                {"id": "first", "task": "dialogue", "kind": "text", "expected": "pick up the cup",
                 "start_s": 0.0, "end_s": 1.5},
                {"id": "second", "task": "dialogue", "kind": "text", "expected": "set it down",
                 "start_s": 1.5, "end_s": 2.5},
            ],
        }
        report = score_records([record])
        self.assertEqual(report["predictions"][0]["score"], 0.75)
        self.assertIsNone(report["predictions"][1]["answer"])
        self.assertEqual(report["quality"][0]["coverage"], 0.5)
        self.assertEqual(report["quality"][0]["token_f1"], 0.375)
        self.assertEqual(report["telemetry"][0]["p95"], 3)
