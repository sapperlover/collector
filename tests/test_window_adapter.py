import asyncio
from argparse import Namespace
from importlib.util import find_spec
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.evaluation import run
from esp32_collector.evaluation_data import EvaluationCase
from esp32_collector.protocol import TextInput, encode_frame, encode_stream_end
from esp32_collector.replay import NS, ReplaySample
from esp32_collector.window_adapter import create_app


def jpeg(level):
    from PIL import Image

    with Image.new("RGB", (16, 16), (level,) * 3) as image, BytesIO() as data:
        image.save(data, format="JPEG")
        return data.getvalue()


@unittest.skipUnless(find_spec("PIL"), "Pillow is required to decode the window")
class WindowAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_question_snapshot_excludes_later_frames_even_while_an_answer_is_pending(self):
        started = threading.Event()
        release = threading.Event()

        def answer(images, question):
            if question == "First":
                started.set()
                if not release.wait(5):
                    raise TimeoutError("Test did not release first question")
            return ",".join(str(image.getpixel((0, 0))[0]) for image in images)

        async with TestClient(TestServer(create_app(answer))) as client:
            async with client.ws_connect("/ingest?window_frames=2&fps=1") as socket:
                try:
                    for frame_id, timestamp_s in enumerate((0, 0.2, 1, 2), 1):
                        await socket.send_bytes(encode_frame("clip", frame_id, round(timestamp_s * NS), None,
                                                            jpeg(frame_id * 20)))
                    await socket.send_str(TextInput("clip", "q1", "First").encode())
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    await socket.send_bytes(encode_frame("clip", 5, 3 * NS, None, jpeg(100)))
                    await socket.send_str(TextInput("clip", "q2", "Second").encode())
                finally:
                    release.set()

                messages = []
                while len(messages) < 2:
                    event = await socket.receive_json(timeout=3)
                    if event["type"] == "message":
                        messages.append(event)
                await socket.send_str(encode_stream_end("clip"))
                finished = await socket.receive_json(timeout=3)

            async with client.get("/health?window_frames=2&fps=1") as response:
                health = await response.json()

        self.assertEqual([(event["frame_start_id"], event["frame_end_id"], event["payload"]["request_id"],
                           event["payload"]["text"]) for event in messages],
                         [(3, 4, "q1", "60,80"), (4, 5, "q2", "80,100")])
        self.assertEqual(health["settings"]["window_frames"], 2)
        self.assertEqual(finished["payload"]["state"], "stream_finished")
        self.assertEqual(finished["payload"]["frames_received"], 5)
        self.assertEqual(finished["payload"]["frames_sampled"], 4)

    async def test_evaluation_sends_the_question_after_the_frame_at_its_cutoff(self):
        case = EvaluationCase("ovo-bench", "case", "clip", Path("clip.mp4"), "Question", (), stop_s=0.02)
        replay = (sample for sample in (ReplaySample("image", 0, jpeg(40)), ReplaySample("image", 20_000_000, jpeg(80))))

        def answer(images, question):
            self.assertEqual(question, case.prompt)
            self.assertEqual(len(images), 2)
            self.assertEqual(images[-1].getpixel((0, 0))[0], 80)
            return "A"

        async with TestServer(create_app(answer, window_frames=1)) as adapter:
            with TemporaryDirectory() as directory:
                options = Namespace(publish_url=str(adapter.make_url("/ingest").with_scheme("ws")), pipeline="window",
                                    window_frames=2, window_fps=100, replay_fps=50, max_video_side=16, jpeg_quality=60,
                                    resume=False, settle_seconds=3, audio_dir=None, view_port=None,
                                    output=Path(directory) / "record.jsonl")
                with patch("esp32_collector.evaluation.selected_cases", return_value=[case]), \
                        patch("esp32_collector.replay.read_media", return_value=replay) as read_media:
                    await run(options)
                result = json.loads(options.output.read_text())

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["adapter_settings"], {"window_frames": 2, "fps": 100.0})
        self.assertEqual(read_media.call_args.kwargs["jpeg_quality"], 60)
        self.assertEqual(read_media.call_args.kwargs["max_video_side"], 16)
        self.assertEqual(read_media.call_args.kwargs["replay_fps"], 50)
        self.assertEqual(result["commands"][0]["media_time_s"], case.stop_s)
        self.assertEqual(result["stats"]["adapter_frames_sampled"], 2)
        message = next(event for event in result["events"] if event["type"] == "message")
        self.assertEqual(message["frame_end_id"], 2)
        self.assertEqual(message["payload"]["text"], "A")
        self.assertGreaterEqual(message["submit_to_return_ms"], 0)
