import unittest

from power_benchmark import __main__ as bench, placement, profiles, report
from tests.test_power_ble_profiles import base_args


class MicrophoneTests(unittest.TestCase):
    def test_matched_sweeps(self):
        for suite, total in [('miccheck', 14), ('micwifi', 16), ('micble', 8)]:
            plan = profiles.suite(base_args(), suite)
            self.assertEqual(len(plan), total)
            for cfg in plan:
                self.assertEqual(tuple(cfg[k] for k in ('cpu', 'idle', 'gate', 'pm', 'vga', 'quality')),
                                 (240, 80, 1, 1, 3, 10))
                self.assertFalse(cfg.get('apb') and cfg['mic'])
                self.assertIn('麦克风', placement.describe(cfg))
            if suite == 'miccheck':
                self.assertEqual([x.get('apb', 0) for x in plan[:6]], [0, 1, 0, 0, 1, 0])
                self.assertEqual([x['mic'] for x in plan[:6]], [0, 0, 1, 1, 0, 0])
                self.assertTrue(all(x['work'] == 4 for x in plan[:6]))
                plan = plan[6:]
            elif suite == 'micwifi':
                self.assertEqual(plan[0], profiles.suite(base_args(), 'placement')[4])
                self.assertEqual([x['fixed'] for x in plan[-4:]], [8192, 16192, 16192, 8192])
                self.assertTrue(all(x['mic'] for x in plan[-4:]))
                self.assertEqual(plan[8], dict(plan[0], batch=4))
                plan = plan[:12]
            else:
                self.assertEqual((plan[0]['interval'], plan[0]['latency'], plan[0]['btx']), (15, 15, 9))
            for a, b, c, d in zip(*[iter(plan)]*4):
                self.assertEqual((a['mic'], b['mic']), (0, 1))
                self.assertEqual((dict(a, mic=1), a, b), (b, d, c))

    def test_reject_invalid_controls(self):
        for extra in [dict(apb_lock=True, mic=True), dict(apb_lock=True, auto_sleep=False),
                      dict(work='pm-idle', auto_sleep=False), dict(work='pm-idle', group_frames=2)]:
            cfg = dict(camera_off='retain', auto_sleep=True, gate_xclk=True, idle_mhz=80)
            with self.assertRaises(ValueError):
                profiles.config(base_args(**(cfg | extra)), 'B15')

    def test_idle_telemetry(self):
        for cfg in profiles.suite(base_args(), 'miccheck')[:3]:
            dev = dict(bench.R9_WIRE_DEFAULTS, **bench.R10_WIRE_DEFAULTS, **bench.R11_WIRE_DEFAULTS)
            dev.update(apb=0, revision=12, captured=0, sent=0, missed=0, payload_bytes=0,
                       errors=0, failure='', id=1, mic_samples=960000, mic_errors=0,
                       mic_overflows=0, mic_changing=2999, sleep_us=0)
            dev.update(cfg)
            rx = bench.Frames('', 1)
            if not cfg.get('apb') and not cfg['mic']:
                self.assertIn('sleep_unconfirmed', bench.summarize(cfg, dev, rx)['issues'])
                dev['sleep_us'] = 59500000
            else:
                self.assertIn('sleep_during_apb_lock',
                              bench.summarize(cfg, dev | dict(sleep_us=4000), rx)['issues'])
            row = bench.summarize(cfg, dev, rx)
            self.assertEqual(row['issues'], [])
            row.update(time='', start_epoch_s=0)
            data = report.metrics(row, None, None)
            self.assertIsNone(data['target_capture_fps'])
            self.assertEqual(data['apb_lock'], cfg.get('apb', 0))
            if cfg['mic']:
                self.assertEqual(data['mic_rate_hz'], 16000)
                for k, value, flag in [('mic_samples', 930000, 'mic_sample_count'),
                                       ('mic_overflows', 1, 'mic_read_or_overflow'),
                                       ('mic_errors', 1, 'mic_read_or_overflow'),
                                       ('mic_changing', 0, 'mic_flat'), ('mic', 0, 'control_mismatch')]:
                    self.assertIn(flag, bench.summarize(cfg, dev | {k: value}, rx)['issues'])
