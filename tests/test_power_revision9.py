import io
import json
import struct
import unittest
import zipfile

from power_benchmark import __main__ as bench, compare, placement, report
from tests.test_power_camera_suites import cli_plan


class CameraProtocol(unittest.TestCase):
    def test_combo_plan(self):
        plan = cli_plan('camcombo')
        self.assertEqual(len(plan), 9)
        self.assertEqual(plan[1:5], plan[5:][::-1])
        self.assertEqual([placement.expected_received(r) for r in plan[:5]], [240, 480, 480, 60, 102])
        self.assertEqual(plan[2], dict(plan[1], exposure=2, waitlow=1))
        self.assertEqual(plan[4], dict(plan[3], replay=10))

    def test_backfill(self):
        # 3 live frames. On the second, also send #1..3 from the first interval.
        config = cli_plan('history')[5]
        config.update(replay=2, seconds=3)
        jpeg = b'\xff\xd8xx\xff\xd9'
        rx = bench.Frames('', 42, stride=4, replay=2)
        flag = bench.REPLAY_FLAG
        for seq in (4, 8, flag | 1, flag | 2, flag | 3, 12):
            rx.frame(seq, jpeg)
        dev = dict(bench.R9_WIRE_DEFAULTS, id=42, mode=8, captured=12, sent=6, payload_bytes=36,
                   failure='', errors=0, missed=0, revision=9, active=8, batch=1, group=1,
                   work=0, payload=0, depth=4, gate=1, pm=1, sleep_us=10000, bursts=3,
                   cache=1024, cached=10, oldest=3, cache_used=140, replayed=3, stride=4, replay=2)
        r = bench.summarize(config, dev, rx)
        self.assertEqual(r['issues'], [])
        self.assertEqual((r['live_received'], r['history_received']), (3, 3))
        r.update(time='', start_epoch_s=0, case=1, power=dict(mean_current_a=.01, peak_current_a=.02,
                                                            voltage_v=5, energy_j=.15))
        data = report.metrics(r, None, None)
        self.assertEqual((data['target_capture_fps'], data['target_send_fps']), (4, 1))
        self.assertEqual(compare.parse_row({k: str(v) if v is not None else '' for k,v in data.items()})[2][8], '6/6')
        for change, problem in ((dict(cache_miss=1), 'history_invalid'),
                                (dict(replayed=2), 'replay_count'), (dict(bursts=6), 'burst_count')):
            self.assertIn(problem, bench.summarize(config, dict(dev, **change), rx)['issues'])

    def test_reject_unscheduled_or_out_of_order(self):
        rx = bench.Frames('', 1, stride=4, replay=2)
        for seq in [1, 4, bench.REPLAY_FLAG | 1, 8, bench.REPLAY_FLAG | 2, 12]:
            rx.frame(seq, b'\xff\xd8\xff\xd9')
        self.assertEqual((rx.count, rx.invalid, rx.next_history), (2, 4, 1))

    def test_center_40(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('metadata.json', json.dumps(dict(formatVersion=2,
                             metadata=dict(samplesPerSecond=10, startSystemTime=0))))
            archive.writestr('session.raw', b''.join(struct.pack('<fH', ua, 0) * 10
                             for ua in [1000]*10 + [4000]*40 + [1000]*10))
        with zipfile.ZipFile(buf) as archive:
            recording = report.Recording(archive)
            cfg = dict(mode=15, seconds=60, vga=3, quality=10, ps=0, mic=0, tx=44, period=125)
            result = report.metrics(dict(config=cfg, device={}, time='', start_epoch_s=0,
                                         received=0), recording, 5)
            self.assertEqual((result['full_mW'], result['center40_mW']), (15, 20))
            recording.raw.close()
