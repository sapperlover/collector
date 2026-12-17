import json
from types import SimpleNamespace
import subprocess
import sys
import unittest

from power_benchmark import placement, profiles


OLD_CONFIG_KEYS = (
    'mode', 'seconds', 'period', 'mic', 'work', 'payload', 'depth', 'gate', 'pm',
    'ps', 'listen', 'gap', 'interval', 'pipe', 'phy', 'pull', 'xclk', 'pll', 'tx',
    'vga', 'quality', 'threshold', 'cpu', 'idle', 'off', 'sensor', 'kbps', 'active',
    'batch', 'group',
)


def cli_plan(name, *args):
    proc = subprocess.run(
        [sys.executable, '-m', 'power_benchmark', 'sweep', name, *args, '--dry-run'],
        capture_output=True, text=True)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


def base_args(**changes):
    values = dict(
        seconds=60, fps=1.0, sensor_fps=0.0, max_kbps=0, cpu_mhz=240, idle_mhz=None,
        camera_off='default', size='vga', quality=10, threshold=12, wifi_sleep=False,
        wifi_ps=None, listen_interval=None, xclk_mhz=20, pll_div=1, ble_gap_ms=4,
        pipeline=False, queue_depth=4, wifi_active_ms=0, batch_frames=1, group_frames=1,
        work='full', payload='jpeg', gate_xclk=False, auto_sleep=False, ble_phy=0,
        ble_interval_ms=0, mic=False, tx_dbm=19.5, wifi_pull=False, wake_seconds=10,
    )
    values.update(changes)
    return SimpleNamespace(**values)


class CameraSuitePlans(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.batch = cli_plan('batch')
        cls.camcpu = cli_plan('camcpu')
        cls.camexp = cli_plan('camexp')
        cls.history = cli_plan('history')

    def test_reference_row_reuses_batch_b8(self):
        reference = self.batch[0]
        self.assertEqual(self.camcpu[0], reference)
        self.assertEqual(self.camexp[0], reference)
        self.assertEqual(self.history[0], reference)
        self.assertEqual(
            (reference['mode'], reference['period'], reference['cpu'], reference['idle'],
             reference['gate'], reference['pm'], reference['ps'], reference['listen'],
             reference['active'], reference['pipe'], reference['pull'], reference['depth'],
             reference['batch'], reference['group'], reference['work'], reference['off'],
             reference['vga'], reference['quality']),
            (8, 250, 240, 80, 1, 1, 2, 5, 8, 1, 1, 4, 1, 1, 0, 3, 3, 10),
        )
        for key in ('waitlow', 'exposure', 'cache', 'stride', 'replay'):
            self.assertNotIn(key, reference)

    def test_camcpu_order_and_controls(self):
        rows = self.camcpu
        self.assertEqual(len(rows), 17)
        b15_steps = ((240, 0), (160, 0), (240, 1), (240, 1), (160, 0), (240, 0))
        for fps, start in ((4, 1), (8, 9)):
            period = 1000 // fps
            for offset, (cpu, waitlow) in enumerate(b15_steps):
                row = rows[start + offset]
                self.assertEqual(
                    (row['mode'], row['period'], row['cpu'], row.get('waitlow', 0),
                     row['work'], row['pipe'], row['ps'], row['listen'], row['active'],
                     row['depth'], row['batch'], row['group'], row['gate'], row['pm'],
                     row['off'], row['vga'], row['quality']),
                    (15, period, cpu, waitlow, 0, 0, 0, 0, 0, 4, 1, 1, 1, 1, 3, 3, 10),
                )
                for key in ('exposure', 'cache', 'stride', 'replay'):
                    self.assertNotIn(key, row)
            for offset, waitlow in enumerate((0, 1)):
                row = rows[start + 6 + offset]
                self.assertEqual(
                    (row['mode'], row['period'], row['cpu'], row.get('waitlow', 0),
                     row['batch'], row['depth'], row['work'], row['pipe'], row['pull'],
                     row['ps'], row['listen'], row['active'], row['group']),
                    (8, period, 240, waitlow, fps, max(4, fps), 0, 1, 1, 2, 5, 8, 1),
                )

    def test_camexp_order_and_exposures(self):
        rows = self.camexp
        self.assertEqual(len(rows), 17)
        exposures = (0, 1, 2, 3, 3, 2, 1, 0)
        for fps, start in ((4, 1), (8, 9)):
            period = 1000 // fps
            for offset, exposure in enumerate(exposures):
                row = rows[start + offset]
                self.assertEqual(
                    (row['mode'], row['period'], row.get('exposure', 0), row['cpu'],
                     row['idle'], row['gate'], row['pm'], row['off'], row['vga'],
                     row['quality'], row['work'], row['depth'], row['batch'], row['group']),
                    (15, period, exposure, 240, 80, 1, 1, 3, 3, 10, 0, 4, 1, 1),
                )
                if exposure:
                    self.assertEqual(row['exposure'], exposure)
                else:
                    self.assertNotIn('exposure', row)
                for key in ('waitlow', 'cache', 'stride', 'replay'):
                    self.assertNotIn(key, row)

    def test_history_order_and_cache_replay_controls(self):
        rows = self.history
        self.assertEqual(len(rows), 25)
        for fps, start in ((4, 1), (8, 13)):
            period = 1000 // fps
            variants = [
                dict(work=2, batch=1, cache=0, stride=1, replay=0),
                dict(work=2, batch=1, cache=1024, stride=1, replay=0),
                dict(work=0, batch=1, cache=0, stride=fps, replay=0),
                dict(work=0, batch=1, cache=1024, stride=fps, replay=0),
                dict(work=0, batch=1, cache=1024, stride=fps, replay=10),
                dict(work=0, batch=fps, cache=0, stride=1, replay=0),
            ]
            for offset, expected in enumerate(variants + variants[::-1]):
                row = rows[start + offset]
                self.assertEqual(
                    (row['mode'], row['period'], row['work'], row['batch'],
                     row.get('cache', 0), row.get('stride', 1), row.get('replay', 0),
                     row['depth'], row['cpu'], row['idle'], row['pipe'], row['pull'],
                     row['ps'], row['listen'], row['active'], row['gate'], row['pm'],
                     row['off'], row['vga'], row['quality'], row['group']),
                    (8, period, expected['work'], expected['batch'], expected['cache'],
                     expected['stride'], expected['replay'], fps, 240, 80, 1, 1, 2, 5,
                     8, 1, 1, 3, 3, 10, 1),
                )
                self.assertEqual('cache' in row, expected['cache'] != 0)
                self.assertEqual('stride' in row, expected['stride'] != 1)
                self.assertEqual('replay' in row, expected['replay'] != 0)
            replay_row = rows[start + 4]
            self.assertEqual(list(replay_row)[-3:], ['cache', 'stride', 'replay'])


class CameraControls(unittest.TestCase):
    def test_old_config_dict_stays_identical(self):
        options = dict(camera_off='retain', wifi_sleep=True, pipeline=True,
                       cpu_mhz=160, idle_mhz=80, gate_xclk=True, auto_sleep=True)
        old = profiles.config(base_args(**options), 'B8')
        self.assertEqual(tuple(old), OLD_CONFIG_KEYS)
        with_defaults = profiles.config(base_args(
            **options, wait_low=False, exposure='auto', cache_kib=0,
            send_every=1, replay_every=0), 'B8')
        self.assertEqual(tuple(with_defaults), OLD_CONFIG_KEYS)
        self.assertEqual(with_defaults, old)

    def test_wire_keys_only_when_non_default(self):
        cfg = profiles.config(base_args(
            camera_off='retain', wifi_sleep=True, pipeline=True, fps=4, seconds=60,
            cpu_mhz=240, idle_mhz=80, gate_xclk=True, auto_sleep=True,
            wait_low=True, exposure='short', cache_kib=1024, send_every=4, replay_every=10,
        ), 'B8')
        self.assertEqual(list(cfg), list(OLD_CONFIG_KEYS) +
                         ['waitlow', 'exposure', 'cache', 'stride', 'replay'])
        self.assertEqual(
            (cfg['waitlow'], cfg['exposure'], cfg['cache'], cfg['stride'], cfg['replay']),
            (1, 3, 1024, 4, 10),
        )
        self.assertTrue(all(isinstance(cfg[key], int) for key in
                            ('waitlow', 'exposure', 'cache', 'stride', 'replay')))

    def test_valid_camera_and_history_controls(self):
        cfg = profiles.config(base_args(camera_off='retain', cache_kib=1024), 'B15')
        self.assertEqual(cfg['cache'], 1024)
        cfg = profiles.config(base_args(camera_off='retain', work='connected', cache_kib=1024), 'B8')
        self.assertEqual((cfg['work'], cfg['cache']), (2, 1024))
        cfg = profiles.config(base_args(
            camera_off='retain', wifi_sleep=True, pipeline=True, fps=4, seconds=60,
            cpu_mhz=240, idle_mhz=80, gate_xclk=True, auto_sleep=True,
            wait_low=True, exposure='warm', cache_kib=128, send_every=2, replay_every=2,
            queue_depth=4), 'B8')
        self.assertEqual(
            (cfg['waitlow'], cfg['exposure'], cfg['cache'], cfg['stride'], cfg['replay']),
            (1, 1, 128, 2, 2),
        )

    def test_invalid_camera_and_history_controls(self):
        invalid = [
            dict(exposure='warm'),
            dict(exposure='warm', camera_off='retain', payload='flow', size='128x128'),
            dict(exposure='warm', camera_off='retain', work='standby'),
            dict(exposure='warm', camera_off='retain', work='connected', group_frames=4),
            dict(exposure='warm', camera_off='retain', max_kbps=100),
            dict(wait_low=True, camera_off='retain'),
            dict(wait_low=True, camera_off='retain', wifi_sleep=True, auto_sleep=True,
                 gate_xclk=True, idle_mhz=160),
            dict(camera_off='retain', cache_kib=64),
            dict(camera_off='retain', cache_kib=4097),
            dict(camera_off='retain', send_every=17),
            dict(camera_off='retain', send_every=4, wifi_sleep=True),
            dict(camera_off='retain', send_every=4, wifi_sleep=True, pipeline=True,
                 batch_frames=2, queue_depth=2, fps=4),
            dict(camera_off='retain', send_every=4, wifi_sleep=True, pipeline=True,
                 work='connected', fps=4),
            dict(camera_off='retain', send_every=4, wifi_sleep=True, pipeline=True,
                 fps=1, seconds=3),
            dict(camera_off='retain', replay_every=10, send_every=4, wifi_sleep=True,
                 pipeline=True, fps=4, queue_depth=4),
            dict(camera_off='retain', replay_every=10, cache_kib=1024, wifi_sleep=True,
                 pipeline=True, fps=4, queue_depth=4),
            dict(camera_off='retain', replay_every=10, send_every=4, cache_kib=1024,
                 wifi_sleep=True, pipeline=True, fps=4, queue_depth=2),
            dict(camera_off='retain', replay_every=1, send_every=4, cache_kib=1024,
                 wifi_sleep=True, pipeline=True, fps=4, queue_depth=4),
        ]
        for options in invalid:
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    profiles.config(base_args(**options), 'B8')
        with self.assertRaises(ValueError):
            profiles.config(base_args(camera_off='retain', send_every=4, wifi_sleep=True,
                                      pipeline=True, fps=4), 'B15')
        with self.assertRaises(ValueError):
            profiles.config(base_args(camera_off='retain', exposure='warm'), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(base_args(exposure='warm'), 'B8')
        with self.assertRaises(ValueError):
            profiles.config(base_args(exposure='bogus', camera_off='retain'), 'B8')

    def test_fixed_suites_ignore_user_new_controls(self):
        plain = base_args(seconds=60)
        custom = base_args(
            seconds=60, wait_low=True, exposure='short', cache_kib=1024,
            send_every=4, replay_every=10,
        )
        for name in ('camcpu', 'camexp', 'history', 'batch'):
            with self.subTest(suite=name):
                self.assertEqual(profiles.suite(custom, name), profiles.suite(plain, name))


class PlacementR9(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.history = cli_plan('history')
        cls.camexp = cli_plan('camexp')
        cls.camcpu = cli_plan('camcpu')

    def test_expected_received_formula(self):
        self.assertEqual(placement.expected_received(dict(seconds=60, period=250)), 240)
        self.assertEqual(placement.expected_received(dict(seconds=60, period=250, stride=4)), 60)
        self.assertEqual(
            placement.expected_received(dict(seconds=60, period=250, stride=4, replay=10)), 78)
        self.assertEqual(
            placement.expected_received(dict(seconds=60, period=125, stride=8, replay=10)), 102)
        self.assertEqual(
            placement.expected_received(dict(seconds=2, period=333, stride=2, replay=0)), 3)
        self.assertEqual(
            placement.expected_received(dict(seconds=2, period=333, stride=2, replay=2)), 4)
        self.assertEqual(
            placement.expected_received(dict(seconds=3, period=1000, stride=2, replay=2)), 1)
        self.assertEqual(placement.expected_received(self.history[0]), 240)
        self.assertEqual(placement.expected_received(self.history[3]), 60)
        self.assertEqual(placement.expected_received(self.history[5]), 78)
        self.assertEqual(placement.expected_received(self.history[17]), 102)

    def test_case_summary_uses_expected_received(self):
        cfg = self.history[17]
        row = {'device': {'sleep_us': 30_000_000}, 'received': 102,
               'max_gap_ms': 1300, 'issues': []}
        self.assertEqual(placement.case_summary(cfg, row),
                         '实收 102/102，轻睡 50.0%，最大收包间隔 1300 ms，异常 无')
        self.assertIn('实收 90/102', placement.case_summary(cfg, dict(row, received=90)))
        short = dict(cfg, period=333, seconds=2, stride=2, replay=2)
        self.assertIn('实收 4/4', placement.case_summary(short, dict(row, received=4)))

    def test_describe_shows_r9_settings(self):
        replay = placement.describe(self.history[5])
        for token in ('CPU240/80', '等帧降频关', '曝光auto', '缓存1024 KiB',
                      '上传步长4', '补帧10'):
            self.assertIn(token, replay)
        reference = placement.describe(self.history[0])
        for token in ('无缓存', '上传步长1', '补帧关', '等帧降频关'):
            self.assertIn(token, reference)
        for exposure, name in enumerate(('auto', 'warm', 'lock', 'short')):
            rows = [row for row in self.camexp if row.get('exposure', 0) == exposure]
            self.assertIn(f'曝光{name}', placement.describe(rows[0]))
        cpu160 = next(row for row in self.camcpu if row['mode'] == 15 and row['cpu'] == 160)
        self.assertIn('CPU160/80', placement.describe(cpu160))
        waitlow = self.camcpu[8]
        self.assertIn('等帧降频开', placement.describe(waitlow))
        self.assertIn('4 张/批', placement.describe(waitlow))
        self.assertIn('8 张/批', placement.describe(self.camcpu[16]))

    def test_placement_cli_supports_new_suites(self):
        for name, count in (('camcpu', 17), ('camexp', 17), ('history', 25)):
            self.assertIn(name, placement.POSITION_HINTS)
            proc = subprocess.run(
                [sys.executable, '-m', 'power_benchmark.placement',
                 '--suite', name, '--dry-run'], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = proc.stdout.splitlines()
            self.assertEqual(len(lines), count)
            self.assertIn('B8 full', lines[0])


if __name__ == '__main__':
    unittest.main()
