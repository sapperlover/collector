import asyncio
from dataclasses import dataclass, replace
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app as create_collector
from esp32_collector.dispider_adapter import FRAME_BUFFER, Window, create_app as create_adapter, load_model
from esp32_collector.protocol import TextInput, encode_frame, encode_stream_end


JPEG = b"\xff\xd8mock jpeg\xff\xd9"


class DispiderAdapterTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_follow_up_rebuilds_decision_with_retained_visual_and_dialogue_history(self):
        class UpstreamAdapter:
            threshold = 0
            verify_cache_with_oracle = False

            def __init__(self, runtime, question, *, enable_decision_kv_cache):
                self.runtime = runtime
                self.question = question
                self.enable_decision_kv_cache = enable_decision_kv_cache
                self.clips = ()
                self.decisions = []
                self._committed_trigger_positions = ()

            def push_frames(self, frames, timestamps):
                frame_id = frames[0].frame_id
                self.selected_frames = (frame_id, frame_id)
                triggered = self.should_respond(frame_id, window=timestamps[0], history=())
                if triggered:
                    return [SimpleNamespace(answer=self.runtime.react(self.clips, question=self.question))]
                return []

            def should_respond(self, perception, *, window, history):
                self.clips += (perception,)
                result = self.runtime.decide(
                    self.clips, question=self.question, committed_trigger_positions=self._committed_trigger_positions,
                    use_cache=self.enable_decision_kv_cache, verify_with_oracle=False,
                )
                triggered = result.score > self.threshold
                if triggered:
                    self._committed_trigger_positions += (len(self.clips),)
                self.decisions.append(SimpleNamespace(timestamp_s=window, score=result.score, triggered=triggered))
                return triggered

        class UpstreamSession:
            def __init__(self, adapter, *_components, **_settings):
                self.push_frames = adapter.push_frames

        runtime = SimpleNamespace(
            cache_capability=SimpleNamespace(supported=True), reset=Mock(),
            decide=Mock(side_effect=[SimpleNamespace(score=score) for score in (1, -1, 1)]),
            react=Mock(side_effect=["The cup is red.", "The red cup is on the table."]),
        )
        from_pretrained = Mock(return_value=runtime)
        upstream = SimpleNamespace(
            DispiderClipState=object, DispiderStreamingAdapter=UpstreamAdapter, StreamingSession=UpstreamSession,
            ReleasedPerceptionDecisionReactionBackend=SimpleNamespace(from_pretrained=from_pretrained),
        )
        torch = SimpleNamespace(inference_mode=lambda: lambda fn: fn)
        with patch.dict(sys.modules, {"dispider.streaming": upstream, "torch": torch}):
            model = load_model(Path("checkpoint"), "default", "cpu", 16, True)
        from_pretrained.assert_called_once_with("checkpoint", device="cpu", generation_kwargs={"max_new_tokens": 256})

        model.append_user_message("Which color is the cup?")
        self.assertEqual(model.push(SimpleNamespace(frame_id=1), 15.5).answer, "The cup is red.")
        model.append_user_message("Where is it now?")
        reply = model.push(SimpleNamespace(frame_id=2), 31.5)
        self.assertEqual(reply.timestamp_s, 31.5)
        self.assertEqual(reply.answer, "The red cup is on the table.")
        self.assertEqual([call.args[0] for call in runtime.decide.call_args_list], [(1,), (1,), (1, 2)])
        self.assertEqual(runtime.decide.call_args.kwargs["committed_trigger_positions"], ())
        runtime.reset.assert_called_once()
        self.assertEqual(runtime.react.call_count, 2)
        self.assertEqual(runtime.react.call_args.args[0], (1, 2))
        self.assertIn("User: Which color is the cup?\nAssistant: The cup is red.",
                      runtime.react.call_args.kwargs["question"])
        self.assertTrue(runtime.react.call_args.kwargs["question"].endswith("User: Where is it now?"))

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    async def test_ovo_bench_generates_once_at_end_using_all_windows(self):
        from PIL import Image

        @dataclass(frozen=True)
        class SampledWindow:
            start_s: float
            end_s: float
            timestamp_s: float
            frames: tuple
            complete: bool

        class UpstreamSession:
            def __init__(self, adapter, *_components, window_seconds, frames_per_window):
                self.adapter = adapter
                self.window_seconds = window_seconds
                self.frames_per_window = frames_per_window
                self.pending = None
                self.closed = False

            def push_frames(self, frames, timestamps):
                if self.pending is not None:
                    self.process(complete=True)
                timestamp = timestamps[0]
                self.pending = SampledWindow(timestamp, timestamp + self.window_seconds, timestamp, frames, False)
                return []

            def process(self, *, complete):
                window = replace(self.pending, complete=complete)
                perception = self.adapter.perceive(window)
                if self.adapter.should_respond(perception, window=window, history=()):
                    raise AssertionError("Evaluation must wait for end of stream")

            def flush(self):
                self.process(complete=False)
                self.closed = True
                return []

            def reset(self):
                self.pending = None
                self.closed = False
                self.adapter.reset()

        class UpstreamAdapter:
            def __init__(self, runtime, question):
                self.runtime, self.question = runtime, question

            def reset(self):
                pass

        # A separate scheduler drives two windows while the real adapter handles JPEGs and Reaction.
        class ClipState:
            def __init__(self, position, start_s, end_s, timestamp_s, payload):
                self.position, self.payload = position, payload
                self.timestamp_s = timestamp_s

        runtime = SimpleNamespace(perceive_clip=lambda window: window.complete, react=Mock(return_value="B"))
        from_pretrained = Mock(return_value=runtime)
        upstream = SimpleNamespace(
            DispiderClipState=ClipState, DispiderStreamingAdapter=UpstreamAdapter, StreamingSession=UpstreamSession,
            ReleasedPerceptionDecisionReactionBackend=SimpleNamespace(from_pretrained=from_pretrained),
        )
        torch = SimpleNamespace(inference_mode=lambda: lambda fn: fn)
        with patch.dict(sys.modules, {"dispider.streaming": upstream, "torch": torch}):
            model = load_model(Path("checkpoint"), "default", "cpu", 16, True, mode="ovo-bench")
        from_pretrained.assert_called_once_with("checkpoint", device="cpu", generation_kwargs={"max_new_tokens": 1024})

        buffer = BytesIO()
        Image.new("RGB", (4, 4)).save(buffer, format="JPEG")
        async with TestClient(TestServer(create_adapter(model, max_windows=1, mode="ovo-bench"))) as client:
            async with client.ws_connect("/ingest") as socket:
                await socket.send_str(TextInput("stream", "question", "Which option?").encode())
                await socket.send_bytes(encode_frame("stream", 1, 0, None, buffer.getvalue()))
                await socket.send_bytes(encode_frame("stream", 2, 16_000_000_000, None, buffer.getvalue()))
                events = [await socket.receive_json(timeout=2) for _ in range(4)]
                self.assertFalse(events[2]["payload"]["triggered"])
                runtime.react.assert_not_called()
                await socket.send_str(encode_stream_end("stream"))
                events = [await socket.receive_json(timeout=2) for _ in range(4)]
                self.assertEqual(events[-2]["payload"]["text"], "B")
                self.assertEqual(events[-2]["payload"]["request_id"], "question")
                self.assertEqual(events[-2]["frame_end_id"], 2)
                self.assertEqual(events[-1]["payload"]["state"], "stream_finished")
        runtime.react.assert_called_once()
        (clips,), options = runtime.react.call_args
        self.assertEqual([(clip.position, clip.payload) for clip in clips], [(1, True), (2, False)])
        self.assertEqual(options, {"question": "Which option?", "committed_trigger_positions": ()})

    async def test_replay_end_flushes_partial_window_and_returns_request_id(self):
        class Model:
            def set_prompt(self, text):
                self.prompt = text

            def push(self, frame, timestamp_s):
                self.frame_id = frame.frame_id

            def flush(self):
                return Window(self.frame_id, self.frame_id, 0, 0.5, True, 1.0, self.prompt)

            def reset(self):
                pass

        async with TestClient(TestServer(create_adapter(Model(), max_windows=0))) as client:
            async with client.ws_connect("/ingest") as socket:
                await socket.send_str(TextInput("stream", "question", "A").encode())
                await socket.send_bytes(encode_frame("stream", 1, 0, None, JPEG))
                await socket.send_str(encode_stream_end("stream"))
                events = [await socket.receive_json(timeout=2) for _ in range(7)]
                answer = events[-2]
                self.assertEqual(answer["type"], "message")
                self.assertEqual(answer["payload"]["text"], "A")
                self.assertEqual(answer["payload"]["request_id"], "question")
                self.assertEqual(events[-1]["payload"]["state"], "stream_finished")

    async def test_camera_frames_round_trip_to_return_events(self):
        gate = asyncio.Event()

        async def capture(_request):
            await gate.wait()
            return web.Response(body=JPEG, content_type="image/jpeg")

        class Model:
            def push(self, frame, timestamp_s):
                self.seen = frame
                if frame.frame_id != 2:
                    return None
                return Window(1, 2, timestamp_s, 0.5, True, 10.0, "Archery")

            def reset(self):
                self.seen = None

        camera = web.Application()
        camera.router.add_get("/capture", capture)
        async with TestServer(camera) as device, TestServer(create_adapter(Model())) as remote:
            settings = Settings(str(device.make_url("/capture")), fps=30,
                                publish_url=str(remote.make_url("/ingest").with_scheme("ws")))
            async with TestClient(TestServer(create_collector(settings))) as collector:
                async with collector.ws_connect("/events") as receiver:
                    for _ in range(100):
                        async with collector.get("/health") as response:
                            if (await response.json())["forward_connected"]:
                                break
                        await asyncio.sleep(.01)
                    else:
                        self.fail("Collector did not connect to the adapter")
                    gate.set()
                    events = [await receiver.receive_json(timeout=2) for _ in range(5)]
                    self.assertEqual([event["type"] for event in events],
                                     ["status", "status", "metric", "metric", "message"])
                    self.assertEqual(events[1]["payload"]["state"], "window_processed")
                    self.assertEqual(events[-1]["payload"]["text"], "Archery")
                    self.assertEqual(events[-1]["pipeline_id"], "dispider")
                    self.assertEqual((events[-1]["frame_start_id"], events[-1]["frame_end_id"]), (1, 2))
                    self.assertGreaterEqual(events[-1]["capture_to_return_ms"], 0)

    async def test_receive_continues_while_model_is_busy(self):
        entered = threading.Event()
        release = threading.Event()

        class Model:
            def push(self, frame, _timestamp_s):
                if frame.frame_id == 1:
                    entered.set()
                    release.wait(timeout=4)

            def reset(self):
                pass

        async with TestClient(TestServer(create_adapter(Model()))) as client:
            async with client.ws_connect("/ingest") as socket:
                try:
                    await socket.send_bytes(encode_frame("stream", 1, 100, None, JPEG))
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    for frame_id in range(2, FRAME_BUFFER + 5):
                        await socket.send_bytes(encode_frame("stream", frame_id, 100 * frame_id, None, JPEG))
                    await socket.send_bytes(encode_frame("stream", 3, 300, None, JPEG))
                    for _ in range(100):
                        async with client.get("/health") as response:
                            status = await response.json()
                        if status["frames_invalid"] == 1:
                            break
                        await asyncio.sleep(.01)
                    self.assertEqual(status["frames_received"], FRAME_BUFFER + 4)
                    self.assertEqual(status["frames_dropped"], 3)
                    self.assertEqual(status["frames_invalid"], 1)
                    self.assertFalse(release.is_set())
                finally:
                    release.set()
