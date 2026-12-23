import unittest

import numpy as np

from power_benchmark.ble_tail import HZ, analyze, dense_pairs


class TailMetrics(unittest.TestCase):
    def test_pulses_use_specified_interval_and_ignore_small_events(self):
        for interval in (15, 30, 60, 120):
            x = np.full(7500, 16.)
            for i in (0, 1, 2):
                start = 10 + i * interval * 10
                x[start:start+80] = 170 if i < 2 else 30
            self.assertEqual(dense_pairs(x, interval), 1)
            self.assertEqual(dense_pairs(x, interval+5), 0)
        self.assertIsNone(dense_pairs(np.full(7500, 120.), 15))
        self.assertEqual(dense_pairs(np.zeros(7500), 15), 0)

    def test_alignment_and_host_offsets(self):
        row = dict(config=dict(seconds=6, interval=30, latency=7), start_epoch_s=1,
                   device=dict(interval_units=24, ble_latency=7), ble_arrival_ms=[500, 255, 245, 100, 100, 500])
        x = np.full(6 * HZ, 16.)
        for t, offset in enumerate((0, 100, -100, 0, 0, 0)):
            edge = t * HZ + offset
            x[edge:edge+360] = 500
            if t == 2:
                for start in (edge+3000, edge+3300):
                    x[start:start+80] = 180
        result = analyze(row, x.reshape(6, HZ))
        self.assertEqual((result['cycles'], result['dense_cycles'], result['dense_pct']), (4, 1, 25))
        self.assertAlmostEqual(result['full_mW'], x.mean())
        self.assertEqual(result['arrival_in_tail'], 1)
        self.assertEqual(result['issues'], 'arrival_in_tail')
        x[3*HZ:3*HZ+360] = 16
        result = analyze(row, x.reshape(6, HZ))
        self.assertEqual(result['cycles'], 2)
        self.assertIn('capture_alignment', result['issues'])

    def test_no_capture_and_failed_case(self):
        row = dict(config=dict(seconds=4), device={}, issues=['ble_not_ready'])
        self.assertIn('missing_start', analyze(row, [])['issues'])
        row.update(start_epoch_s=42)
        result = analyze(row, np.zeros((4, HZ)))
        self.assertEqual(result['cycles'], 0)
        self.assertIn('ble_not_ready', result['issues'])
        self.assertNotIn('dense_pct', result)
