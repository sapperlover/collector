import asyncio
from fractions import Fraction
from importlib.util import find_spec
from io import BytesIO
import math
from pathlib import Path
import struct
import tempfile
import unittest

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import Settings, create_app
from esp32_collector.protocol import AUDIO_RATE, AudioFrame, decode_packet
from esp32_collector.replay import resolve_replay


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


if __name__ == "__main__":
    unittest.main()
