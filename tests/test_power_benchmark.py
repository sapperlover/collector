import asyncio
import json
import subprocess
import sys
import unittest

from power_benchmark import __main__ as bench
from power_benchmark.ble import Reassembler

JPEG = b'\xff\xd8test\xff\xd9'


class BenchTests(unittest.TestCase):
    def test_all_profiles_offline(self):
        raw = subprocess.check_output([sys.executable, '-m', 'power_benchmark', 'run',
                                       'all', '--dry-run', '--fps', '2'])
        modes = json.loads(raw)
        self.assertEqual([x['mode'] for x in modes], list(range(12)))
        self.assertEqual(modes[9]['period'], 10000)
        self.assertEqual(modes[8]['period'], 500)
        self.assertTrue(all(not m['mic'] and not m['ps'] for m in modes))

    def test_ble_recovery_after_missing_chunk(self):
        frames = bench.Frames('127.0.0.1', 42)
        chunks = Reassembler(frames.frame)
        chunks.feed(None, bench.HEADER.pack(1, 0, len(JPEG)) + JPEG[:2])
        chunks.feed(None, bench.HEADER.pack(1, 3, len(JPEG)) + JPEG[3:])
        self.assertEqual(frames.count, 0)
        for offset in range(0, len(JPEG), 4):
            chunks.feed(None, bench.HEADER.pack(2, offset, len(JPEG)) + JPEG[offset:offset+4])
        self.assertEqual((frames.count, frames.total), (1, len(JPEG)))

    def test_invalid_zero_traffic(self):
        frames = bench.Frames('127.0.0.1', 1)
        device = dict(mode=9, id=1, captured=1, sent=1, jpeg_bytes=8,
                      errors=0, missed=0, failure='')
        result = bench.summarize(dict(mode=9, seconds=12), device, frames)
        self.assertIn('transfer_mismatch', result['issues'])
        self.assertIn('no_frames_received', result['issues'])


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_wake_ack_and_filter(self):
        frames = bench.Frames('127.0.0.1', 42)
        async with await asyncio.start_server(frames.accept, frames.host, 0) as server:
            for run_id in (2, 42):
                reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                writer.write(bench.HEADER.pack(run_id, 1, len(JPEG)) + JPEG +
                             bench.HEADER.pack(run_id, 0, 0))
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.read(1), 2),
                                 b'\x06' if run_id == 42 else b'')
                writer.close()
                await writer.wait_closed()
        self.assertEqual((frames.count, frames.invalid), (1, 1))
