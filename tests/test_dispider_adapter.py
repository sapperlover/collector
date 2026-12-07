import asyncio
import threading
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app as create_collector
from esp32_collector.dispider_adapter import FRAME_BUFFER, Window, create_app as create_adapter
from esp32_collector.protocol import TextInput, encode_frame, encode_stream_end


JPEG = b"\xff\xd8mock jpeg\xff\xd9"


class DispiderAdapterTests(unittest.IsolatedAsyncioTestCase):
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
