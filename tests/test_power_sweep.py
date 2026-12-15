from io import BytesIO
import json
import struct
import subprocess
import sys
import unittest
import zipfile

from power_benchmark import __main__ as bench
from power_benchmark.report import Recording, metrics


def cli(*args):
    return subprocess.run([sys.executable, '-m', 'power_benchmark', *args, '--dry-run'],
                          capture_output=True, text=True)


class SimpleBaselines(unittest.TestCase):
    def test_default_plan(self):
        result = cli('sweep', 'simple')
        self.assertEqual(result.returncode, 0, result.stderr)
        configs = json.loads(result.stdout)
        self.assertEqual(len(configs), 39)
        self.assertNotIn(11, [x['mode'] for x in configs])
        self.assertEqual([x['off'] for x in configs if x['mode'] == 0], [1, 2])
        self.assertEqual({x['cpu'] for x in configs if x['mode'] == 1}, {80, 160, 240})
        self.assertEqual({x['ps'] for x in configs if x['mode'] == 5}, {0, 1})
        for wifi, ble in zip(configs[-16::2], configs[-15::2]):
            self.assertEqual((wifi.pop('mode'), ble.pop('mode')), (7, 12))
            self.assertEqual((wifi.pop('ps'), ble.pop('ps')), (1, 0))
            self.assertEqual(wifi, ble)

    def test_grid(self):
        configs = json.loads(cli('sweep', 'grid', '--sizes', 'qvga,vga', '--qualities', '10,25',
                                 '--sensor-rates', '1,5', '--send-rates', '1,2',
                                 '--budgets', '0,64').stdout)
        self.assertEqual(len(configs), 2*2*3*2*2)
        self.assertTrue(all(c['sensor'] * c['period'] >= 1000000 for c in configs))

    def test_incompatible_controls_rejected(self):
        for options in [('B7','--sensor-fps','1','--send-fps','2'),
                        ('B8','--sensor-fps','5'), ('B13','--mic'),
                        ('B4','--max-kbps','64'), ('B4','--idle-mhz','80')]:
            with self.subTest(options=options):
                self.assertNotEqual(cli('run', *options).returncode, 0)

    def test_distinct_rates_and_budget(self):
        cfg = dict(mode=12, seconds=5, sensor=5000, period=500, kbps=64)
        device = dict(mode=12, id=5, captured=22, sent=2, jpeg_bytes=20000,
                      vsync=25, gate_ms=5000, errors=0, missed=0, failure='')
        frames = bench.Frames('',5)
        frames.total,frames.count = 20000,2
        row = bench.summarize(cfg,device,frames)
        self.assertEqual([row[k] for k in ('sensor_fps','read_fps','receive_fps')], [5,4.4,.4])
        self.assertEqual(row['issues'], [])
        device.update(vsync=140,ack_errors=1)
        cfg['kbps'] = 8
        self.assertTrue({'over_budget','sensor_rate_mismatch','close_ack_timeout'}
                        <= set(bench.summarize(cfg,device,frames)['issues']))

    def test_recording_windows_and_power(self):
        buf = BytesIO()
        with zipfile.ZipFile(buf, 'w') as a:
            a.writestr('metadata.json', json.dumps(dict(formatVersion=2,
                       metadata=dict(samplesPerSecond=10,startSystemTime=100000))))
            a.writestr('session.raw', b''.join(struct.pack('<fH',x,0)*10
                       for x in [0,1000,4000,1000,5000]))
        with zipfile.ZipFile(buf) as archive:
            recording = Recording(archive)
            cfg = dict(mode=7,seconds=3,vga=1,quality=10,ps=1,mic=0,tx=78,period=1000)
            result = metrics(dict(config=cfg,device={},time='',start_epoch_s=101,received=3),
                             recording,5)
            self.assertEqual(result['full_mW'],10)
            self.assertEqual(result['steady_mW'],20)
            self.assertAlmostEqual(result['J_per_received'],.01)
            with self.assertRaises(ValueError):
                recording.integrate(104,3)
            recording.raw.close()
