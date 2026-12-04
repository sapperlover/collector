import asyncio
import base64
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app as create_collector
from esp32_collector.openglass_adapter import AudioTimeline, create_app as create_adapter, main
from esp32_collector.protocol import AudioFrame, decode_packet


JPEG = b"\xff\xd8mock jpeg\xff\xd9"


class OpenGlassCliTests(unittest.TestCase):
    def test_piper_runtime_and_model_can_use_custom_paths(self):
        with TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            runtime = home / "custom runtime"
            runtime.mkdir()
            (runtime / "text_microphone.py").write_text(
                "class PiperSynthesizer:\n"
                "    def __init__(self, path):\n"
                "        self.__class__.model_path = path\n",
                encoding="utf-8",
            )
            args = ["esp32-openglass", "--openglass-runtime", "~/custom runtime",
                    "--piper-model", "~/custom voice.onnx"]
            with (
                patch.dict(os.environ, HOME=str(home), USERPROFILE=str(home)),
                patch.dict(sys.modules),
                patch.object(sys, "argv", args),
                patch.object(sys, "path", sys.path.copy()),
                patch("esp32_collector.openglass_adapter.logging.basicConfig"),
                patch("esp32_collector.openglass_adapter.web.run_app") as run_app,
            ):
                sys.modules.pop("text_microphone", None)
                main()
                module = sys.modules["text_microphone"]
                self.assertEqual(Path(module.__file__), runtime / "text_microphone.py")
                self.assertEqual(module.PiperSynthesizer.model_path, home / "custom voice.onnx")
                self.assertEqual(run_app.call_args.kwargs["port"], 8141)


class OpenGlassAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_audio_timeline_inserts_gaps_without_moving_later_samples(self):
        timeline = AudioTimeline()
        first = AudioFrame("camera", 1, 0, memoryview(b"\x01\x00" * 320))
        third = AudioFrame("camera", 3, 40_000_000, memoryview(b"\x03\x00" * 320))
        timeline.append(first)
        timeline.append(third)
        self.assertEqual(timeline.read(0, 960), bytes(first.pcm) + bytes(640) + bytes(third.pcm))
        self.assertEqual(timeline.read(960, 1280), bytes(640))

    async def test_collector_to_native_gateway_and_back(self):
        received_live = asyncio.Event()
        microphone_pcm = struct.pack("<320h", *([8192] * 320))
        gateway_pcm = struct.pack("<4f", 0.0, 0.25, -0.25, 0.0)
        sent_frames = {}

        async def capture(_request):
            return web.Response(body=JPEG, content_type="image/jpeg")

        async def microphone(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)

            async def send():
                for sequence in range(1, 250):
                    header = struct.pack("<IIHH", sequence, sequence * 20, 320, 0)
                    await socket.send_bytes(header + microphone_pcm)
                    await asyncio.sleep(0.02)

            sender = asyncio.create_task(send())
            try:
                async for _ in socket:
                    pass
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            return socket

        async def native(request):
            self.assertEqual(request.query["mode"], "video")
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.send_json({"type": "session.queue_done"})
            setup = await socket.receive_json(timeout=4)
            self.assertEqual(setup["type"], "session.init")
            self.assertTrue(setup["payload"]["config"]["generate_audio"])
            backend_id = "test-native-session"
            await socket.send_json({"type": "session.created", "session_id": backend_id})
            answered = False
            text_chunks = 0
            async for message in socket:
                request = message.json()
                if request["type"] == "session.close":
                    break
                self.assertEqual(request["type"], "input.append")
                payload = request["input"]
                trace = payload["trace"]
                index = trace["chunk_id"]
                response_id = f"{backend_id}_resp_{index}"
                self.assertEqual(trace["audio_bytes"], 64000)
                self.assertGreater(trace["audio_end_ns"], trace["audio_start_ns"])
                metrics = {"wall_clock_ms": 42, "prefill_ms": 6, "generate_ms": 20,
                           "kv_cache_length": 64 + index, "vision_tokens": 64}
                samples = struct.unpack("<16000f", base64.b64decode(payload["audio"]))
                if payload.get("video_frames"):
                    self.assertEqual(base64.b64decode(payload["video_frames"][0]), JPEG)
                    sent_frames[index] = trace["frame_id"]
                    if 0.25 in samples:
                        received_live.set()
                if 0.5 in samples and not answered:
                    part = ("测试", "成功")[text_chunks]
                    await socket.send_json({"type": "response.output.delta", "kind": "text", "text": part,
                                            "response_id": response_id, "metrics": metrics})
                    await socket.send_json({"type": "response.done", "text": part,
                                            "response_id": response_id, "metrics": metrics})
                    text_chunks += 1
                    if text_chunks == 2:
                        await socket.send_json({"type": "response.output.delta", "kind": "audio",
                                                "audio": base64.b64encode(gateway_pcm).decode(),
                                                "response_id": response_id})
                        answered = True
                else:
                    await socket.send_json({"type": "response.output.delta", "kind": "listen",
                                            "response_id": response_id, "metrics": metrics})
            return socket

        device = web.Application()
        device.router.add_get("/capture", capture)
        device.router.add_get("/ws_audio_v2", microphone)
        gateway = web.Application()
        gateway.router.add_get("/v1/realtime", native)
        async with TestServer(device) as camera, TestServer(gateway) as backend:
            gateway_url = backend.make_url("/v1/realtime?mode=video").with_scheme("ws")
            adapter = create_adapter(gateway_url, synthesize=lambda _text: b"\x00\x40" * 32000)
            async with TestServer(adapter) as upstream:
                settings = Settings(
                    str(camera.make_url("/capture")),
                    fps=10,
                    publish_url=str(upstream.make_url("/ingest").with_scheme("ws")),
                    audio_url=str(camera.make_url("/ws_audio_v2").with_scheme("ws")),
                )
                async with TestClient(TestServer(create_collector(settings))) as collector:
                    async with collector.ws_connect("/events?metrics=0") as events, collector.ws_connect("/audio") as audio:
                        await asyncio.wait_for(received_live.wait(), 4)
                        async with collector.post("/input", json={"request_id": "typed", "text": "你好"}) as response:
                            self.assertEqual(response.status, 202)
                        result = None
                        applied = False
                        processed = []
                        for _ in range(14):
                            event = await events.receive_json(timeout=4)
                            if event["payload"].get("state") == "chunk_processed" and "frame_id" in event:
                                processed.append(event)
                            if event["payload"].get("request_id") == "typed":
                                if event["payload"].get("state") == "input_applied":
                                    applied = True
                                if event["payload"].get("state") == "answer_complete":
                                    self.assertGreaterEqual(event["submit_to_return_ms"], 0)
                                    break
                            if event["type"] == "message":
                                result = event
                        self.assertTrue(applied)
                        self.assertIsNotNone(result)
                        self.assertEqual(result["pipeline_id"], "openglass")
                        self.assertEqual(result["payload"]["text"], "测试成功")
                        self.assertEqual(result["payload"]["request_id"], "typed")
                        self.assertTrue(processed)
                        for event in processed:
                            self.assertEqual(event["frame_id"], sent_frames[event["payload"]["chunk_id"]])
                            self.assertGreaterEqual(event["capture_to_return_ms"], event["upload_to_return_ms"])
                        packet = await audio.receive_bytes(timeout=4)
                        media = AudioFrame.from_media(*decode_packet(packet), output=True)
                        self.assertEqual(media.pcm, gateway_pcm)
                        async with collector.get("/event-summary") as response:
                            summary = await response.json()
                        series = {(row["stage"], row["name"]): row for row in summary["metrics"]}
                        self.assertEqual(series["model", "chunk_inference"]["latest"], 42)
                        self.assertIn(("uplink", "live_audio"), series)
                        self.assertIn(("gateway", "first_model_event"), series)
                        self.assertIn(("local", "transport_roundtrip_estimate"), series)
                        self.assertIn(("local", "submit_to_first_text"), series)
                        self.assertIn(("local", "submit_to_answer"), series)
