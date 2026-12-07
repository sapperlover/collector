from base64 import b64encode
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

from esp32_collector.arrow_replay import arrow_images
from esp32_collector.replay import read_media, replay_samples


@unittest.skipUnless(find_spec("pyarrow"), "requires the evaluation extra")
class ArrowReplayTests(unittest.IsolatedAsyncioTestCase):
    def test_arrow_clip_uses_frame_index_and_keeps_jpeg_bytes(self):
        import pyarrow as pa

        jpeg = b"\xff\xd8example jpeg\xff\xd9"
        encoded = b64encode(jpeg)
        offsets = struct.pack("<6i", *(index * len(encoded) for index in range(6)))
        frames = pa.Array.from_buffers(pa.string(), 5, [None, pa.py_buffer(offsets), pa.py_buffer(encoded * 5)])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.arrow"
            batch = pa.RecordBatch.from_arrays([frames], ["frame"])
            with pa.OSFile(str(path), "wb") as target, pa.ipc.new_stream(target, batch.schema) as writer:
                writer.write_batch(batch.slice(0, 2))
                writer.write_batch(batch.slice(2))
            self.assertEqual(list(arrow_images(path, 1024, start_ns=600_000_000, stop_ns=1_600_000_000)),
                             [(1_000_000_000, jpeg), (1_500_000_000, jpeg)])

    async def test_sampling_video_does_not_sample_user_turns(self):
        import pyarrow as pa

        jpeg = b"\xff\xd8example jpeg\xff\xd9"
        batch = pa.record_batch([pa.array([b64encode(jpeg).decode()] * 3)], names=["frame"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.arrow"
            with pa.OSFile(str(path), "wb") as target, pa.ipc.new_stream(target, batch.schema) as writer:
                writer.write_batch(batch)
            samples = [sample async for sample in replay_samples(
                path, include_audio=False, max_frame_bytes=1024, replay_fps=1,
                timed_prompts=((0.5, "Follow up"),),
            )]
        self.assertEqual([(sample.kind, sample.timestamp_ns) for sample in samples],
                         [("image", 0), ("text", 500_000_000), ("image", 1_000_000_000)])

    @unittest.skipUnless(find_spec("PIL"), "requires Pillow")
    def test_explicit_jpeg_quality_changes_bytes_without_resizing(self):
        import pyarrow as pa
        from PIL import Image

        with Image.effect_noise((96, 72), 50) as picture, BytesIO() as data:
            picture.save(data, format="JPEG", quality=90)
            jpeg = data.getvalue()
        batch = pa.record_batch([pa.array([b64encode(jpeg).decode()])], names=["frame"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.arrow"
            with pa.OSFile(str(path), "wb") as target, pa.ipc.new_stream(target, batch.schema) as writer:
                writer.write_batch(batch)
            original, = read_media(path, False, 64_000, max_video_side=100)
            low_quality, = read_media(path, False, 64_000, jpeg_quality=20)
        self.assertEqual(original.body, jpeg)
        self.assertLess(len(low_quality.body), len(jpeg))
        with Image.open(BytesIO(low_quality.body)) as picture:
            self.assertEqual(picture.size, (96, 72))
