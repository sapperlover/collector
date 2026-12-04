import asyncio
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app as create_collector
from esp32_collector.model_adapter import InferenceResult
from esp32_collector.proassist_adapter import create_app as create_adapter
from esp32_collector.protocol import TextInput, encode_audio, encode_frame


class ProAssistAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_updates_prompt_before_frame_and_ignores_audio(self):
        class Model:
            prompt = "initial"

            def push(self, frame, timestamp_s):
                return InferenceResult(
                    frame.frame_id, frame.frame_id, timestamp_s, None, True, 1.0, self.prompt,
                )

            def set_prompt(self, text):
                self.prompt = text

            def reset(self):
                pass

        async with TestClient(TestServer(create_adapter(Model()))) as client:
            async with client.ws_connect("/ingest") as socket:
                await socket.send_str(TextInput("camera", "prompt-1", "新任务").encode())
                await socket.send_bytes(encode_audio("camera", 1, 0, b"\0\0" * 320))
                await socket.send_bytes(encode_frame("camera", 1, 0, None, b"\xff\xd8test"))
                ready, applied, _, _, answer = [await socket.receive_json(timeout=2) for _ in range(5)]
                self.assertEqual(applied["payload"]["request_id"], "prompt-1")
                self.assertEqual(applied["payload"]["state"], "input_applied")
                self.assertNotEqual(applied["session_id"], ready["session_id"])
                self.assertEqual(answer["payload"]["text"], "新任务")
                self.assertEqual(answer["frame_id"], 1)

    async def test_generated_message_round_trip_and_context_reset(self):
        start_capture = asyncio.Event()

        async def capture(_request):
            await start_capture.wait()
            return web.Response(body=b"\xff\xd8mock jpeg\xff\xd9", content_type="image/jpeg")

        class Model:
            def push(self, frame, timestamp_s):
                return InferenceResult(
                    frame.frame_id, frame.frame_id, timestamp_s,
                    0.1, True, 10.0, "The user picked up a cup.", reset_required=True,
                )

            def reset(self):
                pass

        camera = web.Application()
        camera.router.add_get("/capture", capture)
        async with TestServer(camera) as device, TestServer(create_adapter(Model())) as cloud:
            settings = Settings(
                str(device.make_url("/capture")), fps=30,
                publish_url=str(cloud.make_url("/ingest").with_scheme("ws")),
            )
            async with TestClient(TestServer(create_collector(settings))) as collector:
                async with collector.ws_connect("/events") as receiver:
                    start_capture.set()
                    events = [await receiver.receive_json(timeout=2) for _ in range(7)]
                    ready, processed, latency, probability, answer, reset, next_frame = events
                    self.assertEqual(ready["payload"], {"state": "ready", "mode": "full"})
                    self.assertEqual(processed["payload"]["state"], "frame_processed")
                    self.assertEqual(latency["payload"]["name"], "frame_inference")
                    self.assertEqual(probability["payload"]["name"], "not_talk_probability")
                    self.assertEqual(answer["type"], "message")
                    self.assertEqual(answer["payload"]["text"], "The user picked up a cup.")
                    self.assertEqual(answer["pipeline_id"], "proassist")
                    self.assertGreaterEqual(answer["capture_to_return_ms"], 0)
                    self.assertTrue(all(event["frame_id"] == answer["frame_id"] for event in events[1:5]))
                    self.assertEqual(reset["payload"]["state"], "session_reset")
                    self.assertNotEqual(reset["session_id"], answer["session_id"])
                    self.assertEqual(reset["session_id"], next_frame["session_id"])
                    self.assertEqual(next_frame["payload"]["timestamp_s"], 0.0)
