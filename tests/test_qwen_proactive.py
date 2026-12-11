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

from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.evaluation import run
from esp32_collector.evaluation_data import EvaluationCase
from esp32_collector.evaluation_score import score_records
from esp32_collector.model_adapter import Frame
from esp32_collector.protocol import encode_frame, encode_stream_end
from esp32_collector.proassist_score import _frame_outputs
from esp32_collector.qwen_proactive import (
    PIPELINE_ID, ProactiveStream, create_app, parse_diff_reply, parse_plan,
)


def jpeg_bytes():
    from PIL import Image

    with Image.new("RGB", (16, 16), (120, 80, 40)) as image, BytesIO() as data:
        image.save(data, format="JPEG")
        return data.getvalue()


class ProactivePlanTests(unittest.TestCase):
    def test_planner_admits_fenced_json_and_bounds_check_interval(self):
        wait = parse_plan('```json\n{"action":"wait","next_check_s":99,"focus":"box"}\n```',
                          fallback=1.0, maximum=4.0)
        self.assertEqual((wait.next_check_s, wait.focus, wait.state), (4.0, "box", None))
        invalid_delay = parse_plan('{"action":"wait","next_check_s":NaN}', fallback=1.0, maximum=4.0)
        self.assertEqual(invalid_delay.next_check_s, 1.0)
        early = parse_plan('{"action":"wait","next_check_s":0.5}', fallback=1.0, minimum=2.0, maximum=4.0)
        self.assertEqual(early.next_check_s, 2.0)
        self.assertIsNone(parse_plan("Talk to the user", fallback=1.0, maximum=4.0))

    def test_diff_reply_accepts_fenced_json_and_plain_text(self):
        fenced = parse_diff_reply(
            '```json\n{"reply":"Use the handle.","next_check_s":9,"focus":"grip"}\n```',
            fallback_delay=2.0, minimum=0.5, maximum=4.0,
        )
        self.assertEqual((fenced.reply, fenced.next_check_s, fenced.focus, fenced.state),
                         ("Use the handle.", 4.0, "grip", None))
        plain = parse_diff_reply("Use the handle.", fallback_delay=3.0, minimum=0.5, maximum=4.0)
        self.assertEqual((plain.reply, plain.next_check_s, plain.focus, plain.state),
                         ("Use the handle.", 3.0, None, None))
        self.assertIsNone(parse_diff_reply('{"action":"wait"}', fallback_delay=2.0,
                                           minimum=0.5, maximum=4.0))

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
                return '{"action":"wait","next_check_s":0.5,"state":"Box on table"}'

        calls = []
        stream = ProactiveStream(None, kv_cache=Cache(), window_frames=3, fps=2, check_seconds=1, min_check_seconds=2,
                                 max_check_seconds=4, history_turns=3, min_assist_gap=1)
        with Image.new("RGB", (16, 16)) as image, BytesIO() as data:
            image.save(data, format="JPEG")
            jpeg = memoryview(data.getvalue())

        def push(index):
            elapsed = index * 0.5
            return stream.push(Frame("clip", index + 1, round(elapsed * 1e9), jpeg), elapsed)

        original = push(0)
        self.assertEqual(original.status_fields["kv_frames_prefilled"], 1)
        self.assertEqual(original.status_fields["next_check_s"], 2.0)
        self.assertIsNone(push(1))
        self.assertIsNone(push(2))
        stream.append_user_message("What is in it?")
        result = push(3)
        self.assertEqual((result.first_id, result.last_id), (4, 4))
        self.assertEqual((result.status_fields["kv_frames_prefilled"], result.status_fields["kv_rollovers"]), (4, 1))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["task_progress"], "Box on table")
        self.assertEqual(calls[-1]["pending_user_message"], "What is in it?")

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_probe_below_threshold_stays_silent_and_advances_check(self):
        class Cache:
            token_budget = 4096

            def __init__(self):
                self.probs = [0.2, 0.7]
                self.probe_calls = []
                self.reply_calls = []
                self.tokens = 0

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_frame(self, image, timestamp):
                self.frames_prefilled += 1
                self.tokens += 16
                return False

            def probe_yes_no(self, context, *, prompt):
                self.probe_calls.append((json.loads(context), prompt))
                return self.probs.pop(0)

            def generate_reply(self, context, *, prompt, max_new_tokens=None):
                self.reply_calls.append((context, prompt))
                return '{"reply":"Do not speak yet."}'

        cache = Cache()
        stream = ProactiveStream(
            None, kv_cache=cache, window_frames=3, fps=2, check_seconds=1, max_check_seconds=4,
            history_turns=3, min_assist_gap=1, speak_threshold=0.8, rearm_threshold=0.3,
        )
        jpeg = memoryview(jpeg_bytes())
        first = stream.push(Frame("clip", 1, 0, jpeg), 0.0)
        second = stream.push(Frame("clip", 2, 1_000_000_000, jpeg), 1.0)

        self.assertEqual(stream.decision_mode, "probe")
        self.assertEqual((first.score, second.score), (0.2, 0.7))
        self.assertFalse(first.triggered)
        self.assertFalse(second.triggered)
        self.assertEqual(second.status_fields["decision"], "wait")
        self.assertEqual(second.status_fields["decision_mode"], "probe")
        self.assertEqual(second.status_fields["next_check_s"], 1.0)
        self.assertEqual(stream.next_check_at, 2.0)
        self.assertEqual(cache.reply_calls, [])
        self.assertEqual(len(cache.probe_calls), 2)

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_hysteresis_and_refractory_gate_unsolicited_assistance(self):
        class Cache:
            token_budget = 4096

            def __init__(self):
                self.probs = [0.9, 0.95, 0.2, 0.9, 0.9, 0.9]
                self.replies = ["Open the lid.", "Lift the tool."]
                self.reply_calls = []
                self.tokens = 0

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_frame(self, image, timestamp):
                self.frames_prefilled += 1
                return False

            def probe_yes_no(self, context, *, prompt):
                return self.probs.pop(0)

            def generate_reply(self, context, *, prompt, max_new_tokens=None):
                self.reply_calls.append(context)
                return json.dumps({"reply": self.replies.pop(0)})

        cache = Cache()
        stream = ProactiveStream(
            None, kv_cache=cache, window_frames=4, fps=2, check_seconds=1, max_check_seconds=4,
            history_turns=4, min_assist_gap=5, speak_threshold=0.8, rearm_threshold=0.3,
        )
        jpeg = memoryview(jpeg_bytes())
        results = [
            stream.push(Frame("clip", index + 1, round(index * 1e9), jpeg), float(index))
            for index in range(6)
        ]

        self.assertEqual([(result.triggered, result.status_fields["decision"]) for result in results],
                         [(True, "assist"), (False, "wait"), (False, "wait"),
                          (False, "wait"), (False, "wait"), (True, "assist")])
        self.assertEqual([result.status_fields["armed"] for result in results],
                         [False, False, True, True, True, False])
        self.assertEqual([result.answer for result in results if result.answer],
                         ["Open the lid.", "Lift the tool."])
        self.assertEqual(len(cache.reply_calls), 2)

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_diff_reply_persists_omitted_fields(self):
        class Cache:
            token_budget = 4096
            tokens = 0

            def __init__(self):
                self.replies = [
                    '{"reply":"Open the lid.","next_check_s":2,"focus":"lid","state":"box closed"}',
                    '{"reply":"Look at the hinge."}',
                    '{"reply":"Take the tool.","next_check_s":1.5,"focus":"tool","state":"lid open"}',
                ]
                self.probs = [0.9, 0.9, 0.9]

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_frame(self, image, timestamp):
                self.frames_prefilled += 1
                return False

            def probe_yes_no(self, context, *, prompt):
                return self.probs.pop(0)

            def generate_reply(self, context, *, prompt, max_new_tokens=None):
                return self.replies.pop(0)

        cache = Cache()
        stream = ProactiveStream(
            None, kv_cache=cache, window_frames=4, fps=2, check_seconds=1, max_check_seconds=4,
            history_turns=4, min_assist_gap=2, speak_threshold=0.5, rearm_threshold=0.3,
        )
        jpeg = memoryview(jpeg_bytes())
        results = []
        for index, timestamp in enumerate((0.0, 2.0, 4.0), 1):
            stream.append_user_message(f"Question {index}")
            results.append(stream.push(Frame("clip", index, round(timestamp * 1e9), jpeg), timestamp))

        self.assertEqual((results[0].answer, results[0].status_fields["next_check_s"]),
                         ("Open the lid.", 2.0))
        self.assertEqual((stream.focus, stream.state, stream.current_check_seconds),
                         ("tool", "lid open", 1.5))
        self.assertEqual((results[1].answer, results[1].status_fields["next_check_s"]),
                         ("Look at the hinge.", 2.0))
        self.assertEqual((results[2].answer, results[2].status_fields["next_check_s"]),
                         ("Take the tool.", 1.5))

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_two_frame_clips_flush_partial_clips_and_trailing_question(self):
        class Cache:
            token_budget = 4096
            tokens = 0

            def __init__(self):
                self.probs = [0.1, 0.9, 0.9, 0.9]
                self.replies = ["Open the lid.", "Use the handle.", "Take the tool."]
                self.clip_sizes = []
                self.clip_timestamps = []

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_video_clip(self, images, timestamps):
                self.clip_sizes.append(len(images))
                self.clip_timestamps.append(list(timestamps))
                self.frames_prefilled += len(images)
                self.tokens += 16 * len(images)
                return False

            def probe_yes_no(self, context, *, prompt):
                return self.probs.pop(0)

            def generate_reply(self, context, *, prompt, max_new_tokens=None):
                return json.dumps({"reply": self.replies.pop(0)})

        cache = Cache()
        stream = ProactiveStream(
            None, kv_cache=cache, window_frames=6, fps=2, check_seconds=1, max_check_seconds=4,
            history_turns=4, min_assist_gap=0, speak_threshold=0.5, rearm_threshold=0.3,
            clip_frames=2,
        )
        jpeg = memoryview(jpeg_bytes())
        first = stream.push(Frame("clip", 1, 0, jpeg), 0.0)
        self.assertIsNone(stream.push(Frame("clip", 2, 500_000_000, jpeg), 0.5))
        paired = stream.push(Frame("clip", 3, 1_000_000_000, jpeg), 1.0)
        stream.append_user_message("What now?")
        requested = stream.push(Frame("clip", 4, 1_500_000_000, jpeg), 1.5)
        self.assertIsNone(stream.push(Frame("clip", 5, 2_200_000_000, jpeg), 2.2))
        stream.append_user_message("Help at the end")
        trailing = stream.flush()

        self.assertEqual((first.status_fields["decision"], paired.status_fields["decision"]),
                         ("wait", "assist"))
        self.assertEqual((requested.status_fields["decision"], requested.answer),
                         ("reply", "Use the handle."))
        self.assertEqual((trailing.status_fields["decision"], trailing.answer),
                         ("reply", "Take the tool."))
        self.assertEqual(cache.clip_sizes, [1, 2, 1, 1])
        self.assertEqual(cache.clip_timestamps[1], [0.5, 1.0])
        self.assertEqual(stream.pending_clip, [])
        self.assertIsNone(stream.pending_user)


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


@unittest.skipUnless(find_spec("PIL"), "requires Pillow")
class ProactiveProbeServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_replay_emits_planner_score_and_message_events(self):
        class Cache:
            token_budget = 4096
            tokens = 0

            def __init__(self):
                self.probs = [0.1, 0.9]
                self.clip_sizes = []

            def reset(self):
                self.frames_prefilled = self.rollovers = 0

            def append_video_clip(self, images, timestamps):
                self.clip_sizes.append(len(images))
                self.frames_prefilled += len(images)
                return False

            def probe_yes_no(self, context, *, prompt):
                return self.probs.pop(0)

            def generate_reply(self, context, *, prompt, max_new_tokens=None):
                return '{"reply":"Open the box."}'

        cache = Cache()
        app = create_app(
            None, kv_cache=cache, window_frames=4, fps=2, check_seconds=1, max_check_seconds=4,
            history_turns=4, min_assist_gap=1, decision_mode="probe", clip_frames=2,
            speak_threshold=0.5, rearm_threshold=0.3,
        )
        jpeg = jpeg_bytes()
        async with TestClient(TestServer(app)) as client:
            async with client.ws_connect("/ingest") as socket:
                for frame_id, timestamp_s in enumerate((0.0, 0.5, 1.0), 1):
                    await socket.send_bytes(encode_frame(
                        "clip", frame_id, round(timestamp_s * 1e9), None, jpeg,
                    ))
                await socket.send_str(encode_stream_end("clip"))
                events = []
                while True:
                    event = await socket.receive_json(timeout=3)
                    events.append(event)
                    if event["type"] == "status" and event["payload"].get("state") == "stream_finished":
                        break

            async with client.get("/health") as response:
                health = await response.json()

        scores = [event["payload"]["value"] for event in events
                  if event["type"] == "metric" and event["payload"]["name"] == "planner_score"]
        messages = [event for event in events if event["type"] == "message"]
        decisions = [event["payload"].get("decision") for event in events
                     if event["type"] == "status" and event["payload"].get("state") == "window_processed"]

        self.assertEqual(scores, [0.1, 0.9])
        self.assertEqual(decisions, ["wait", "assist"])
        self.assertEqual([(event["payload"]["text"], event["frame_start_id"], event["frame_end_id"])
                          for event in messages], [("Open the box.", 1, 3)])
        self.assertEqual(cache.clip_sizes, [1, 2])
        self.assertEqual((health["settings"]["decision_mode"], health["settings"]["clip_frames"]),
                         ("probe", 2))
