import asyncio
from argparse import Namespace
from fractions import Fraction
from importlib.util import find_spec
from io import BytesIO
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app
from esp32_collector.evaluation import run
from esp32_collector.evaluation_data import EvaluationCase
from esp32_collector.evaluation_score import score_records
from esp32_collector.protocol import AUDIO_RATE, AudioFrame, decode_packet
from esp32_collector.replay import checkpoint_samples, read_media, resolve_replay
from esp32_collector.window_adapter import create_app as create_window_app


NS = 1_000_000_000
WIDTH = 64
HEIGHT = 48
REPLAY_RUNTIME = find_spec("av") is not None and find_spec("PIL") is not None


def make_clip(path: Path, *, with_audio: bool) -> None:
    import av

    with av.open(str(path), "w") as output:
        video = output.add_stream("mpeg4", rate=10)
        video.width = WIDTH
        video.height = HEIGHT
        video.pix_fmt = "yuv420p"
        if with_audio:
            sound = output.add_stream("aac", rate=AUDIO_RATE)
            sound.layout = "mono"

        for index in range(3):
            frame = av.VideoFrame(WIDTH, HEIGHT, "yuv420p")
            frame.pts = index
            frame.time_base = Fraction(1, 10)
            for plane_index, plane in enumerate(frame.planes):
                value = 64 + index * 32 if plane_index == 0 else 128
                plane.update(bytes([value]) * plane.buffer_size)
            for packet in video.encode(frame):
                output.mux(packet)
        for packet in video.encode(None):
            output.mux(packet)

        if with_audio:
            total_samples = int(AUDIO_RATE * 1.05)
            for start in range(0, total_samples, 1024):
                count = min(1024, total_samples - start)
                frame = av.AudioFrame(format="s16", layout="mono", samples=count)
                frame.sample_rate = AUDIO_RATE
                frame.pts = start
                frame.time_base = Fraction(1, AUDIO_RATE)
                samples = [
                    int(1000 * math.sin(2 * math.pi * 440 * sample / AUDIO_RATE))
                    for sample in range(count)
                ]
                frame.planes[0].update(struct.pack(f"<{count}h", *samples))
                for packet in sound.encode(frame):
                    output.mux(packet)
            for packet in sound.encode(None):
                output.mux(packet)


class ReplayManifestTests(unittest.TestCase):
    def test_manifest_resolves_relative_paths_and_requires_an_exact_clip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "one" / "clip.mp4"
            second = root / "two" / "clip.mp4"
            first.parent.mkdir()
            second.parent.mkdir()
            first.write_bytes(b"")
            second.write_bytes(b"")

            single = root / "single.json"
            single.write_text('[{"rel_path": "one/clip.mp4"}]', encoding="utf-8")
            self.assertEqual(resolve_replay(single), first.resolve())

            manifest = root / "clips.json"
            manifest.write_text(
                '[{"rel_path": "one/clip.mp4"}, {"rel_path": "two/clip.mp4"}]',
                encoding="utf-8",
            )
            self.assertEqual(resolve_replay(manifest, "two/clip.mp4"), second.resolve())
            with self.assertRaises(ValueError):
                resolve_replay(manifest)
            with self.assertRaises(ValueError):
                resolve_replay(manifest, "clip.mp4")


@unittest.skipUnless(REPLAY_RUNTIME, "replay extra (av and Pillow) is not installed")
class ReplayStreamTests(unittest.IsolatedAsyncioTestCase):
    async def wait_for_finished(self, client, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            async with client.get("/health") as response:
                self.assertEqual(response.status, 200)
                status = await response.json()
            if status.get("replay_state") == "finished":
                return status
            if status.get("replay_state") == "error":
                self.fail(status.get("replay_error"))
            if loop.time() >= deadline:
                self.fail(f"Replay did not finish: {status}")
            await asyncio.sleep(0.02)

    async def exercise_replay(self, clip: Path, *, expect_audio: bool):
        packets = []
        enough_media = asyncio.Event()

        async def ingest(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            images = audio = 0
            async for message in socket:
                if message.type != WSMsgType.BINARY:
                    continue
                header, body = decode_packet(message.data)
                packets.append((header, bytes(body)))
                if header.get("kind", "image") == "audio":
                    audio += 1
                else:
                    images += 1
                if images >= 3 and audio >= (2 if expect_audio else 0):
                    enough_media.set()
            return socket

        remote = web.Application()
        remote.router.add_get("/ingest", ingest)
        async with TestServer(remote) as backend:
            settings = Settings(
                replay_path=clip,
                publish_url=str(backend.make_url("/ingest").with_scheme("ws")),
            )
            async with TestClient(TestServer(create_app(settings))) as collector:
                status = await self.wait_for_finished(collector)
                await asyncio.wait_for(enough_media.wait(), 1)
                await asyncio.sleep(0.05)

                async with collector.get("/health") as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual((await response.json())["replay_state"], "finished")
                async with collector.get("/event-view") as response:
                    self.assertEqual(response.status, 200)

        image_packets = [(header, body) for header, body in packets
                         if header.get("kind", "image") == "image"]
        audio_packets = [(header, body) for header, body in packets
                         if header.get("kind") == "audio"]
        self.assertEqual(len(image_packets), 3)
        self.assertEqual([header["frame_id"] for header, _ in image_packets], [1, 2, 3])
        self.assertEqual({header["stream_id"] for header, _ in packets}, {status["stream_id"]})

        from PIL import Image

        first_timestamp = image_packets[0][0]["timestamp_ns"]
        for index, (header, body) in enumerate(image_packets):
            self.assertAlmostEqual(
                header["timestamp_ns"] - first_timestamp,
                index * 100_000_000,
                delta=2_000_000,
            )
            with Image.open(BytesIO(body)) as picture:
                picture.load()
                self.assertEqual(picture.format, "JPEG")
                self.assertEqual(picture.size, (WIDTH, HEIGHT))

        if not expect_audio:
            self.assertFalse(audio_packets)
            return

        self.assertGreaterEqual(len(audio_packets), 2)
        self.assertEqual(
            [header["audio_seq"] for header, _ in audio_packets],
            list(range(1, len(audio_packets) + 1)),
        )
        expected_timestamp = first_timestamp
        pcm = bytearray()
        for header, body in audio_packets:
            self.assertEqual(header["encoding"], "s16le")
            self.assertEqual(header["sample_rate"], AUDIO_RATE)
            self.assertEqual(header["channels"], 1)
            AudioFrame.from_media(header, memoryview(body))
            self.assertAlmostEqual(header["timestamp_ns"], expected_timestamp, delta=1_000_000)
            expected_timestamp += round(len(body) // 2 * NS / AUDIO_RATE)
            pcm.extend(body)
        self.assertTrue(any(pcm))

    async def test_mp4_audio_video_replay_preserves_pts_and_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "clip.mp4"
            make_clip(clip, with_audio=True)
            await self.exercise_replay(clip, expect_audio=True)

    async def test_video_only_replay_finishes_and_keeps_serving(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "video.mp4"
            make_clip(clip, with_audio=False)
            await self.exercise_replay(clip, expect_audio=False)

    async def test_checkpoint_replay_uses_the_same_frame_and_sends_only_the_window(self):
        images_seen = []

        def answer(images, question):
            self.assertEqual(question, "Question")
            images_seen.append([image.tobytes() for image in images])
            return "A"

        async with TestServer(create_window_app(answer, window_frames=1, fps=20)) as server:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                clip = root / "clip.mp4"
                make_clip(clip, with_audio=False)
                case = EvaluationCase("ovo-bench", "case", "clip", clip, "Question", (),
                                      start_s=0.025, stop_s=0.2)
                options = Namespace(publish_url=str(server.make_url("/ingest").with_scheme("ws")), pipeline="window",
                                    replay_fps=8, max_video_side=32, jpeg_quality=60, resume=False,
                                    settle_seconds=3, audio_dir=None, view_port=None)
                records = []
                with patch("esp32_collector.evaluation.selected_cases", return_value=[case]):
                    for mode in ("realtime", "checkpoint"):
                        options.replay_mode = mode
                        options.output = root / f"{mode}.jsonl"
                        await run(options)
                        records.append(json.loads(options.output.read_text()))

        realtime, checkpoint = records
        self.assertEqual([record["status"] for record in records], ["completed", "completed"])
        self.assertEqual(realtime["frame_times_ns"], [100_000_000, 200_000_000])
        self.assertEqual(checkpoint["frame_times_ns"], [200_000_000])
        self.assertEqual(images_seen[0], images_seen[1])
        self.assertEqual(checkpoint["commands"][0]["media_time_s"], case.stop_s)
        self.assertEqual(checkpoint["stats"]["adapter_frames_sampled"], 1)
        report = score_records([checkpoint])
        self.assertEqual(report["transport"][0]["replay_mode"], "checkpoint")
        self.assertNotIn("upload_fps", report["transport"][0])
        self.assertNotIn("upload_schedule_delay_ms", {row["name"] for row in report["telemetry"]})

    async def test_grouped_ovo_replay_sends_one_stream_and_scores_shared_checkpoints(self):
        windows = []

        def answer(images, question):
            windows.append((question, len(images), images[-1].size))
            return question

        async with TestServer(create_window_app(answer, window_frames=4, fps=10)) as server:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                clip = root / "clip.mp4"
                make_clip(clip, with_audio=False)
                cases = [
                    EvaluationCase("ovo-bench", label, "clip", clip, label, ({
                        "id": label, "task": "OCR", "kind": "choice", "expected": label,
                        "start_s": 0, "end_s": cutoff,
                    },), stop_s=cutoff)
                    for label, cutoff in (("C", 0.2), ("A", 0.1), ("B", 0.1))
                ]
                options = Namespace(publish_url=str(server.make_url("/ingest").with_scheme("ws")), pipeline="window",
                                    replay_fps=10, jpeg_quality=100, resume=True, group_by_video=True,
                                    settle_seconds=3, audio_dir=None, view_port=None, output=root / "records.jsonl")
                with patch("esp32_collector.evaluation.selected_cases", return_value=cases):
                    await run(options)
                    await run(options)
                result = json.loads(options.output.read_text())

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["frame_times_ns"], [0, 100_000_000, 200_000_000])
        self.assertEqual([command["media_time_s"] for command in result["commands"]], [0.1, 0.1, 0.2])
        self.assertEqual(windows, [("A", 2, (WIDTH, HEIGHT)), ("B", 2, (WIDTH, HEIGHT)), ("C", 3, (WIDTH, HEIGHT))])
        predictions = score_records([result])["predictions"]
        self.assertEqual([(row["case_id"], row["score"]) for row in predictions], [("A", 1), ("B", 1), ("C", 1)])

    async def test_checkpoint_replay_widens_seek_when_fewer_frames_are_available(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "clip.mp4"
            make_clip(clip, with_audio=False)
            expected = list(read_media(clip, False, 4 * 1024 * 1024, 25_000_000, 200_000_000,
                                       replay_fps=20, jpeg_quality=55))
            selected = [sample async for sample in checkpoint_samples(
                clip, max_frame_bytes=4 * 1024 * 1024, start_s=0.025, stop_s=0.2,
                window_frames=10, window_fps=100, replay_fps=20, jpeg_quality=55,
            )]
        self.assertEqual(selected, expected)

    async def test_checkpoint_replay_keeps_the_first_frame_of_each_model_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "clip.mp4"
            make_clip(clip, with_audio=False)
            selected = [sample.timestamp_ns async for sample in checkpoint_samples(
                clip, max_frame_bytes=4 * 1024 * 1024, start_s=0, stop_s=0.3,
                window_frames=2, window_fps=20 / 3, replay_fps=10,
            )]
        self.assertEqual(selected, [0, 200_000_000])

    async def test_last_frame_replay_uses_the_native_frame_before_the_cutoff(self):
        with tempfile.TemporaryDirectory() as directory:
            clip = Path(directory) / "clip.mp4"
            make_clip(clip, with_audio=False)
            selected = [sample async for sample in checkpoint_samples(
                clip, max_frame_bytes=4 * 1024 * 1024, start_s=0, stop_s=0.19,
                window_frames=1, window_fps=None,
            )]
            expected = list(read_media(clip, False, 4 * 1024 * 1024, stop_ns=190_000_000))
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0], expected[-1])
        self.assertEqual(selected[0].timestamp_ns, 100_000_000)


if __name__ == "__main__":
    unittest.main()
