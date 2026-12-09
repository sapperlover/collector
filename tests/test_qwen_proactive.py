from argparse import Namespace
from base64 import b64encode
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestServer

from esp32_collector.evaluation import run
from esp32_collector.evaluation_data import EvaluationCase
from esp32_collector.evaluation_score import score_records
from esp32_collector.model_adapter import Frame
from esp32_collector.proassist_score import _frame_outputs
from esp32_collector.qwen_proactive import PIPELINE_ID, ProactiveStream, create_app, parse_plan


class ProactivePlanTests(unittest.TestCase):
    def test_planner_admits_fenced_json_and_bounds_check_interval(self):
        wait = parse_plan('```json\n{"action":"wait","next_check_s":99,"focus":"box"}\n```',
                          fallback=1.0, maximum=4.0)
        self.assertEqual((wait.next_check_s, wait.focus, wait.state), (4.0, "box", None))
        invalid_delay = parse_plan('{"action":"wait","next_check_s":NaN}', fallback=1.0, maximum=4.0)
        self.assertEqual(invalid_delay.next_check_s, 1.0)
        self.assertIsNone(parse_plan("Talk to the user", fallback=1.0, maximum=4.0))

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_prefill_runs_once_per_frame_even_when_plan_is_skipped(self):
        from PIL import Image

        class Cache:
            tokens = 0

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_frame(self, image, timestamp):
                self.frames_prefilled += 1
                rollover = timestamp == 1.5
                self.rollovers += rollover
                self.tokens = 16 if rollover else self.frames_prefilled * 16
                return rollover

            def plan(self, context):
                calls.append(json.loads(context))
                return '{"action":"wait","next_check_s":4,"state":"Box on table"}'

        calls = []
        stream = ProactiveStream(None, kv_cache=Cache(), window_frames=3, fps=2, check_seconds=1,
                                 max_check_seconds=4, history_turns=3, min_assist_gap=1)
        with Image.new("RGB", (16, 16)) as image, BytesIO() as data:
            image.save(data, format="JPEG")
            jpeg = memoryview(data.getvalue())

        def push(index):
            elapsed = index * 0.5
            return stream.push(Frame("clip", index + 1, round(elapsed * 1e9), jpeg), elapsed)

        original = push(0)
        self.assertEqual(original.status_fields["kv_frames_prefilled"], 1)
        self.assertIsNone(push(1))
        self.assertIsNone(push(2))
        stream.append_user_message("What is in it?")
        result = push(3)
        self.assertEqual((result.first_id, result.last_id), (4, 4))
        self.assertEqual((result.status_fields["kv_frames_prefilled"], result.status_fields["kv_rollovers"]), (4, 1))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["task_progress"], "Box on table")
        self.assertEqual(calls[-1]["pending_user_message"], "What is in it?")


@unittest.skipUnless(find_spec("pyarrow") and find_spec("PIL"), "requires the evaluation extra")
class ProactiveReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_proassist_replay_records_proactive_and_requested_turns(self):
        import pyarrow as pa
        from PIL import Image

        calls = []

        def answer(images, prompt):
            context = json.loads(prompt.split("\n")[-1])
            calls.append(context)
            self.assertEqual(len(images), len(context["frame_times_s"]))
            plans = {
                0.0: {"action": "assist", "reply": "Open the box.", "next_check_s": 4,
                      "state": "Box on table", "focus": "Watch the lid"},
                0.5: {"action": "reply", "reply": "Use the handle.", "next_check_s": 1},
                1.5: {"action": "assist", "reply": "Set the lid aside.", "next_check_s": 4},
                2.0: {"action": "reply", "reply": "Take out the tool."},
            }
            return json.dumps(plans[context["frame_times_s"][-1]])

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = root / "clip.arrow"
            with Image.new("RGB", (16, 16)) as image, BytesIO() as data:
                image.save(data, format="JPEG")
                jpeg = b64encode(data.getvalue()).decode()
            batch = pa.record_batch([pa.array([jpeg] * 5)], names=["frame"])
            with pa.OSFile(str(media), "wb") as target, pa.ipc.new_stream(target, batch.schema) as writer:
                writer.write_batch(batch)

            references = ((0.0, "Open the box."), (0.5, "Use the handle."),
                          (1.5, "Set the lid aside."), (2.0, "Take out the tool."))
            targets = tuple(
                {"id": str(i), "task": "assistant-response", "kind": "text", "expected": text,
                 "start_s": time, "end_s": time, "reference_time_s": time}
                for i, (time, text) in enumerate(references)
            )
            case = EvaluationCase(
                "proassist", "proassist:clip:0", "clip", media, "", targets, stop_s=2.0,
                prompts=((0.5, "How do I open it?"), (2.0, "What should I take out?")),
                subset="holoassist", split="test",
            )
            output = root / "records.jsonl"
            async with TestServer(create_app(answer, min_assist_gap=0.5)) as adapter:
                args = Namespace(
                    pipeline=PIPELINE_ID, publish_url=str(adapter.make_url("/ingest").with_scheme("ws")),
                    output=output, resume=False, view_port=None, audio_dir=None, settle_seconds=2,
                )
                with patch("esp32_collector.evaluation.selected_cases", return_value=[case]):
                    await run(args)
            row = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["stats"]["adapter_windows"], 4)
        self.assertEqual([call["frame_times_s"][-1] for call in calls], [0.0, 0.5, 1.5, 2.0])
        self.assertEqual(calls[-1]["task_progress"], "Box on table")
        self.assertEqual(calls[-1]["next_focus"], "Watch the lid")
        self.assertEqual([turn["role"] for turn in calls[-1]["dialogue"]],
                         ["assistant", "user", "assistant", "assistant", "user"])
        messages = [event for event in row["events"] if event["type"] == "message"]
        self.assertEqual([event["payload"].get("request_id") for event in messages], [None, "1", None, "2"])
        self.assertTrue(all("capture_to_return_ms" in event for event in messages))
        self.assertIn("submit_to_return_ms", messages[1])
        self.assertNotIn("submit_to_return_ms", messages[2])
        frames = _frame_outputs(row, SimpleNamespace)
        self.assertEqual([(frame.gen, frame.ref) for frame in frames if frame.ref],
                         [(text, text) for _, text in references])
        self.assertEqual(score_records([row])["quality"][0]["coverage"], 1.0)
