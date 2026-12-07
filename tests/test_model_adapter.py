import asyncio
import threading
import unittest

from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.model_adapter import InferenceResult, create_stream_app
from esp32_collector.protocol import TextInput, encode_frame, encode_stream_end


class ModelAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_followup_keeps_the_session_and_only_applies_to_subsequent_frames(self):
        started = threading.Event()
        release = threading.Event()

        class Model:
            def reset(self):
                self.prompt = ""

            def append_user_message(self, text):
                self.prompt = text

            def push(self, frame, timestamp_s):
                if frame.frame_id == 1:
                    started.set()
                    if not release.wait(2):
                        raise TimeoutError("Test did not release first frame")
                return InferenceResult(frame.frame_id, frame.frame_id, timestamp_s, None, True, 1, self.prompt)

        app = create_stream_app(Model(), pipeline_id="proassist", frame_buffer=3, work_unit="frame",
                                count_field="frames_processed", score_name="score", score_unit="probability")
        async with TestClient(TestServer(app)) as client:
            async with client.ws_connect("/ingest") as socket:
                jpeg = b"\xff\xd8mock\xff\xd9"
                await socket.send_str(TextInput("case", "before", "First").encode())
                await socket.send_bytes(encode_frame("case", 1, 0, None, jpeg))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 1))
                    await socket.send_bytes(encode_frame("case", 2, 1_000_000_000, None, jpeg))
                    await socket.send_str(TextInput("case", "after", "Second").encode())
                    await socket.send_bytes(encode_frame("case", 3, 2_000_000_000, None, jpeg))
                    await socket.send_str(encode_stream_end("case"))
                finally:
                    release.set()
                events = []
                while True:
                    event = await socket.receive_json(timeout=2)
                    events.append(event)
                    if event["payload"].get("state") == "stream_finished":
                        break

        messages = [event for event in events if event["type"] == "message"]
        self.assertEqual(len({event["session_id"] for event in events}), 1)
        self.assertEqual([event["payload"]["request_id"] for event in messages], ["before", "before", "after"])
        self.assertEqual([event["payload"]["timestamp_s"] for event in messages], [0, 1, 2])
        self.assertEqual([event["payload"]["text"] for event in messages], ["First", "First", "Second"])
        self.assertEqual(events[-1]["payload"]["scope"], "stream")
        self.assertEqual(events[-1]["payload"]["frames_received"], 3)
        self.assertEqual(events[-1]["payload"]["frames_dropped"], 0)
        self.assertEqual(events[-1]["payload"]["frames_processed"], 3)
        self.assertGreater(events[-1]["payload"]["adapter_stream_ms"], 0)
