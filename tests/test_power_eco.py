import json
import subprocess
import sys
import unittest

from power_benchmark import __main__ as bench
from power_benchmark.report import metrics


def cli(*args):
    return subprocess.run(
        [sys.executable, '-m', 'power_benchmark', *args, '--dry-run'],
        capture_output=True, text=True,
    )


class PowerEcoCli(unittest.TestCase):
    def config(self, *args):
        result = cli('run', *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        [config] = json.loads(result.stdout)
        return config

    def test_run_overrides(self):
        cfg = self.config('B4', '--xclk-mhz', '16', '--sensor-fps', '4')
        self.assertEqual((cfg['xclk'], cfg['sensor']), (16, 4000))
        cfg = self.config('B8', '--camera-off', 'retain', '--wifi-ps', 'max',
                          '--listen-interval', '5')
        self.assertEqual((cfg['off'], cfg['ps'], cfg['listen']), (3, 2, 5))
        cfg = self.config('B12', '--ble-gap-ms', '0', '--ble-interval-ms', '15')
        self.assertEqual((cfg['gap'], cfg['interval']), (0, 15))

    def test_eco_suite(self):
        result = cli('sweep', 'eco')
        self.assertEqual(result.returncode, 0, result.stderr)
        modes = {cfg['mode'] for cfg in json.loads(result.stdout)}
        self.assertTrue({4, 7, 8, 10, 12} <= modes)
        self.assertNotIn(11, modes)
        plan = json.loads(result.stdout)
        self.assertEqual(len(plan), 37)
        self.assertEqual({row['ps'] for row in plan if row['mode'] == 7}, {0, 1, 2, 3})
        self.assertTrue({15, 16} <= modes)

    def test_grid_separates_link_options(self):
        plan = json.loads(cli('sweep', 'grid', '--wifi-ps', 'max', '--listen-interval', '6',
                              '--ble-gap-ms', '0', '--ble-interval-ms', '15').stdout)
        for row in plan:
            self.assertEqual((row['ps'], row['listen'], row['gap'], row['interval']),
                             (2, 6, 4, 0) if row['mode'] == 7 else (0, 0, 0, 15))

    def test_empty_ble_control_and_report(self):
        cfg = self.config('B16', '--sensor-fps', '4', '--ble-interval-ms', '15',
                          '--size', '128x128', '--seconds', '4')
        dev = dict(mode=16, id=1, captured=16, sent=0, jpeg_bytes=0, vsync=16, gate_ms=4000,
                   errors=0, missed=0, failure='', interval_units=12)
        frames = bench.Frames('', 1)
        row = bench.summarize(cfg, dev, frames)
        self.assertEqual(row['issues'], [])
        result = metrics(dict(row, time='', start_epoch_s=1), None, None)
        self.assertEqual((result['link'], result['size'], result['ble_actual_ms']), ('BLE', '128X128', 15))
        dev['interval_units'] = 24
        self.assertIn('ble_interval_mismatch', bench.summarize(cfg, dev, frames)['issues'])

    def test_missed_capture_without_radio(self):
        cfg = self.config('B15', '--camera-off', 'retain', '--fps', '4', '--seconds', '4')
        dev = dict(mode=15, id=1, captured=15, sent=0, jpeg_bytes=0, errors=0, missed=0, failure='')
        self.assertEqual(bench.summarize(cfg, dev, bench.Frames('', 1))['issues'], ['below_capture_target'])

    def test_invalid_controls_rejected(self):
        for options in [
            ('B4', '--xclk-mhz', '12'),
            ('B2', '--wifi-ps', 'burst'),
            ('B11', '--size', '128x128'),
            ('B7', '--ble-gap-ms', '0'),
            ('B4', '--camera-off', 'retain'),
            ('B12', '--wifi-ps', 'max'),
            ('B7', '--listen-interval', '5'),
        ]:
            with self.subTest(options=options):
                result = cli('run', *options)
                self.assertNotEqual(result.returncode, 0, result.stdout)


if __name__ == '__main__':
    unittest.main()
