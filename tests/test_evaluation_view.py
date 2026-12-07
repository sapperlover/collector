import asyncio
from pathlib import Path
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from esp32_collector.evaluation import run_case
from esp32_collector.evaluation_data import EvaluationCase
from esp32_collector.evaluation_view import EvaluationView
from esp32_collector.protocol import decode_packet
from esp32_collector.replay import ReplaySample


class EvaluationViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_view_observes_the_active_case_without_another_model_connection(self):
        resume_replay = asyncio.Event()
        connections = 0

        async def frames(*_args, **_kwargs):
            yield ReplaySample("image", 0, b"\xff\xd8test")
            await resume_replay.wait()

        async def ingest(request):
            nonlocal connections
            connections += 1
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            async for message in socket:
                if message.type == aiohttp.WSMsgType.BINARY:
                    header, _ = decode_packet(message.data)
                    event = {"version": 1, "stream_id": header["stream_id"], "pipeline_id": "dispider",
                             "session_id": "test", "frame_id": header["frame_id"]}
                    await socket.send_json(dict(event, type="metric", payload={
                        "stage": "model", "name": "window_inference", "value": 5, "unit": "ms",
                    }))
                    await socket.send_json(dict(event, type="message", payload={"text": "A"}))
                elif message.json()["type"] == "input.end":
                    await socket.send_json(dict(event, type="status", payload={"state": "stream_finished"}))
                    break
            return socket

        adapter = web.Application()
        adapter.router.add_get("/ingest", ingest)
        case = EvaluationCase("ovo-bench", "question-1", "clip", Path("clip.mp4"), "Example prompt", ())
        viewer = EvaluationView()
        async with TestServer(adapter) as remote, aiohttp.ClientSession() as client:
            async with viewer.running(0) as page:
                base = page.removesuffix("/event-view")
                async with client.get(page) as response:
                    self.assertIn('data-mode="evaluation"', await response.text())
                async with client.post(base + "/input") as response:
                    self.assertEqual(response.status, 404)

                with patch("esp32_collector.evaluation.replay_samples", frames):
                    task = asyncio.create_task(run_case(client, case, str(remote.make_url("/ingest").with_scheme("ws")),
                                                        "dispider", settle_s=2, viewer=viewer))
                    try:
                        async with client.ws_connect(base + "/events?metrics=0") as socket:
                            answer = await socket.receive_json(timeout=2)
                            self.assertEqual(answer["payload"]["text"], "A")
                            self.assertFalse(task.done())
                            async with client.get(base + "/event-summary") as response:
                                summary = await response.json()
                            self.assertEqual(summary["evaluation"], {"case_id": case.id, "state": "running"})
                            metrics = {row["name"]: row["latest"] for row in summary["metrics"]}
                            self.assertEqual(metrics["window_inference"], 5)
                    finally:
                        resume_replay.set()
                        result = await asyncio.wait_for(task, timeout=3)
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual([event["type"] for event in result["events"]], ["metric", "message", "status"])
        self.assertEqual(connections, 1)
