import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app
from esp32_collector.events import MAX_PENDING_EVENTS, ReturnEvents
from esp32_collector.protocol import decode_frame


JPEG = b"\xff\xd8test image\xff\xd9"


def make_event(event_type, payload, stream_id="camera", **fields):
    return {
        "version": 1,
        "type": event_type,
        "stream_id": stream_id,
        "pipeline_id": "dispider",
        "session_id": "experiment-1",
        "payload": payload,
        **fields,
    }


class ReturnEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_returns_events_over_frame_socket(self):
        ready = asyncio.Event()

        async def snapshot(_request):
            await ready.wait()
            return web.Response(body=JPEG, content_type="image/jpeg")

        async def sink(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            sent = False
            async for message in socket:
                if sent or message.type != WSMsgType.BINARY:
                    continue
                header, _ = decode_frame(message.data)
                stream = header["stream_id"]
                frame = header["frame_id"]
                await socket.send_str("{invalid JSON")
                await socket.send_json(make_event("status", {"state": "ready"}, stream))
                await socket.send_json(make_event(
                    "message", {"text": "拿起了杯子"}, stream, frame_start_id=frame, frame_end_id=frame
                ))
                await socket.send_json(make_event(
                    "metric",
                    {"stage": "model", "name": "inference", "value": 125, "unit": "ms"},
                    stream,
                    frame_id=frame,
                ))
                sent = True
            return socket

        mock = web.Application()
        mock.router.add_get("/capture", snapshot)
        mock.router.add_get("/ingest", sink)
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "logs" / "events.jsonl"
            async with TestServer(mock) as device:
                settings = Settings(
                    str(device.make_url("/capture")),
                    fps=30,
                    publish_url=str(device.make_url("/ingest").with_scheme("ws")),
                    events_log=log_path,
                )
                async with TestClient(TestServer(create_app(settings))) as client:
                    async with client.get("/event-view") as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn("模型回接", await response.text())
                    async with (
                        client.ws_connect("/events") as events,
                        client.ws_connect("/events?metrics=0") as viewer,
                    ):
                        ready.set()
                        actual = [await events.receive_json(timeout=2) for _ in range(3)]
                        self.assertEqual([event["type"] for event in actual], ["status", "message", "metric"])
                        self.assertEqual([await viewer.receive_json(timeout=2) for _ in range(2)], actual[:2])
                        with self.assertRaises(asyncio.TimeoutError):
                            await viewer.receive_json(timeout=0.05)
                        self.assertEqual(actual[1]["payload"]["text"], "拿起了杯子")
                        self.assertGreaterEqual(actual[1]["capture_to_return_ms"], 0)
                        self.assertEqual(actual[1]["frame_end_id"], actual[2]["frame_id"])
                        async with client.get("/event-summary") as response:
                            summary = await response.json()
                        self.assertEqual(summary["invalid"], 1)
                        self.assertEqual(summary["accepted"], 3)
                        rows = {metric["name"]: metric for metric in summary["metrics"]}
                        self.assertEqual(rows["inference"]["p95"], 125)
                        self.assertEqual(rows["capture_to_return"]["p50"], actual[1]["capture_to_return_ms"])
            self.assertEqual([json.loads(line) for line in log_path.read_text().splitlines()], actual)

    async def test_blocked_log_worker_does_not_delay_live_events(self):
        started = threading.Event()
        release = threading.Event()

        def blocked_write(_path, _lines):
            started.set()
            release.wait(timeout=2)

        events = ReturnEvents(lambda _stream, _frame: None, Path("unused"))
        with patch.object(ReturnEvents, "_append_log", side_effect=blocked_write):
            async with events.running():
                with events.subscribe() as live:
                    first = make_event("message", {"text": "first"})
                    events.submit(json.dumps(first), 1)
                    try:
                        self.assertTrue(await asyncio.to_thread(started.wait, 1))
                        second = make_event("message", {"text": "second"})
                        events.submit(json.dumps(second), 2)
                        self.assertEqual(json.loads(await asyncio.wait_for(live.get(), 1))["payload"], first["payload"])
                        self.assertEqual(json.loads(await asyncio.wait_for(live.get(), 1))["payload"], second["payload"])
                        self.assertFalse(release.is_set())
                    finally:
                        release.set()

    async def test_input_and_subscriber_queues_are_bounded(self):
        events = ReturnEvents(lambda _stream, _frame: None)
        text = json.dumps(make_event("status", {"state": "ready"}))
        for index in range(MAX_PENDING_EVENTS + 3):
            events.submit(text, index)
        self.assertEqual(events.ingest_dropped, 3)
        with events.subscribe() as slow:
            async with events.running():
                await events.inbox.join()
                self.assertEqual(slow.qsize(), 32)
                self.assertEqual(events.subscriber_dropped, MAX_PENDING_EVENTS - slow.qsize())
