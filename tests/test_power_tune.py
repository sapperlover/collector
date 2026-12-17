import asyncio
from io import BytesIO
from itertools import product
import json
import struct
import time
import unittest

from PIL import Image

from power_benchmark import __main__ as bench
from power_benchmark.report import metrics
from tests.test_power_eco import cli


class TuneTests(unittest.TestCase):
    def test_plans(self):
        plan = json.loads(cli('sweep', 'tune').stdout)
        core = json.loads(cli('sweep', 'tune-core').stdout)
        self.assertEqual(len(plan), 36)
        self.assertEqual(len({tuple(c.items()) for c in plan}), len(plan))
        self.assertEqual(plan[:16], core)
        self.assertEqual({(c['mode'], c['vga'], c['period']) for c in core},
                         set(product((8, 10), range(4), (250, 1000))))
        for c in plan:
            self.assertEqual((c['off'], c['idle'], c['cpu'], c['mic']), (3, 80, 240, 0))
            if c['mode'] == 8:
                self.assertEqual((c['pull'], c['phy']), (1, 0))
                self.assertIn(c['ps'], (1, 2, 3))
            else:
                self.assertEqual((c['ps'], c['pull'], c['interval'], c['gap']), (0, 0, 15, 0))

    def test_reject_incompatible(self):
        for args in [('B10', '--wifi-pull'), ('B8', '--ble-phy', '2'),
                     ('B7', '--size', '384x384'), ('B8', '--pipeline'),
                     ('B8', '--pipeline', '--camera-off', 'retain', '--max-kbps', '100')]:
            self.assertNotEqual(cli('run', *args).returncode, 0)

    def test_dimensions_decode_and_issues(self):
        config = json.loads(cli('sweep', 'tune-core').stdout)[1]
        frames = bench.Frames('', 1, (384, 384))
        for seq, size in enumerate([(320, 320), (384, 384)], 1):
            buf = BytesIO()
            Image.new('RGB', size).save(buf, format='JPEG')
            frames.frame(seq, buf.getvalue())
        frames.frame(3, b'\xff\xd8garbage\xff\xd9')
        self.assertEqual((frames.count, frames.bad_jpeg), (1, 2))
        dev = dict(mode=10, id=1, captured=2, sent=1, jpeg_bytes=frames.total, errors=0,
                   missed=0, failure='', tx_phy=1, queue_drops=1, interval_units=12)
        row = bench.summarize(config, dev, frames)
        self.assertTrue({'queue_drop', 'ble_phy_mismatch', 'jpeg_decode_or_size'} <= set(row['issues']))
        report = metrics(dict(row, time='', start_epoch_s=1, late_frames=1), None, None)
        self.assertEqual((report['size'], report['ble_phy'], report['tx_phy'],
                          report['late_frames'], report['queue_drops']), ('384X384', 2, 1, 1, 1))


class PullTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_session_and_multiple_acks(self):
        host = '127.0.0.1'
        frames = bench.Frames(host, 42)
        done = asyncio.get_running_loop().create_future()

        async def board(reader, writer):
            try:
                key, = struct.unpack('<I', await reader.readexactly(4))
                self.assertEqual(key, 42)
                for seq in (1, 2):
                    writer.write(bench.HEADER.pack(key, seq, 4) + b'\xff\xd8\xff\xd9' +
                                 bench.HEADER.pack(key, 0, 0))
                    await writer.drain()
                    self.assertEqual(await asyncio.wait_for(reader.readexactly(1), 2), b'\x06')
                done.set_result(True)
            except Exception as exc:
                done.set_exception(exc)
            finally:
                writer.close()
        async with await asyncio.start_server(board, host, 0) as server:
            await asyncio.wait_for(frames.pull(server.sockets[0].getsockname()[1],
                                               time.monotonic() + 2), 3)
            await asyncio.wait_for(done, 2)
        self.assertEqual((frames.count, frames.invalid), (2, 0))
