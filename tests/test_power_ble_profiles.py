import argparse
import unittest

from power_benchmark import profiles


OLD_CONFIG_KEYS = {
    'mode', 'seconds', 'period', 'mic', 'work', 'payload', 'depth', 'gate', 'pm',
    'ps', 'listen', 'gap', 'interval', 'pipe', 'phy', 'pull', 'xclk', 'pll', 'tx',
    'vga', 'quality', 'threshold', 'cpu', 'idle', 'off', 'sensor', 'kbps', 'active',
    'batch', 'group',
}
NEW_WIRE_KEYS = ('latency', 'btx', 'bsave', 'pace', 'fixed', 'bpool')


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
    return argparse.Namespace(**values)


def b10_args(**changes):
    values = dict(
        camera_off='retain', size='384x384', idle_mhz=80, pipeline=True,
        ble_gap_ms=0, ble_interval_ms=15, ble_phy=2,
        gate_xclk=True, auto_sleep=True, wifi_ps='off', listen_interval=None,
        wifi_pull=False, batch_frames=1, group_frames=1, work='full',
        payload='jpeg', max_kbps=0,
    )
    values.update(changes)
    return base_args(**values)


def b8_args(**changes):
    values = dict(
        camera_off='retain', size='384x384', idle_mhz=80, pipeline=True,
        gate_xclk=True, auto_sleep=True, wifi_ps='max', listen_interval=5,
        wifi_active_ms=8, tx_dbm=11, wifi_pull=True, ble_gap_ms=4,
        ble_interval_ms=0, batch_frames=1, group_frames=1, work='full',
        payload='jpeg', max_kbps=0,
    )
    values.update(changes)
    return base_args(**values)


class BleWireControls(unittest.TestCase):
    def test_defaults_leave_old_wire_dict_unchanged(self):
        for args, label in ((b10_args(), 'B10'), (b8_args(), 'B8')):
            with self.subTest(label=label):
                cfg = profiles.config(args, label)
                self.assertEqual(set(cfg), OLD_CONFIG_KEYS)

    def test_ble_idle_work_value_and_constraints(self):
        cfg = profiles.config(b10_args(work='ble-idle'), 'B10')
        self.assertEqual(cfg['work'], 3)
        self.assertEqual(
            (cfg['mode'], cfg['off'], cfg['gate'], cfg['pm'], cfg['cpu'], cfg['idle'],
             cfg['payload'], cfg['mic'], cfg['batch']),
            (10, 3, 1, 1, 240, 80, 0, 0, 1),
        )
        with self.assertRaises(ValueError):
            profiles.config(b8_args(work='ble-idle'), 'B8')
        for changes in (
                dict(camera_off='default'), dict(gate_xclk=False), dict(auto_sleep=False),
                dict(idle_mhz=240), dict(payload='flow', size='128x128', pll_div=1),
                dict(mic=True), dict(batch_frames=2), dict(fixed_bytes=512),
                dict(max_kbps=64)):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(work='ble-idle', **changes), 'B10')

    def test_interval_range_and_step(self):
        for interval in (0, 10, 15, 200):
            with self.subTest(interval=interval):
                cfg = profiles.config(b10_args(ble_interval_ms=interval), 'B10')
                self.assertEqual(cfg['interval'], interval)
        for interval in (-5, 5, 9, 11, 16, 17, 201, 205, 1000, True, 15.0, '15'):
            with self.subTest(interval=interval):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(ble_interval_ms=interval), 'B10')
        cfg = profiles.config(base_args(ble_gap_ms=0, ble_interval_ms=200), 'B12')
        self.assertEqual(cfg['interval'], 200)

    def test_latency_range_and_interval_product(self):
        cfg = profiles.config(b10_args(ble_latency=31, ble_interval_ms=60), 'B10')
        self.assertEqual(cfg['latency'], 31)
        self.assertEqual(cfg['interval'], 60)
        cfg = profiles.config(b10_args(ble_latency=0, ble_interval_ms=0), 'B10')
        self.assertNotIn('latency', cfg)
        for changes in (
                dict(ble_interval_ms=0, ble_latency=1),
                dict(ble_interval_ms=100, ble_latency=19),
                dict(ble_interval_ms=65, ble_latency=31),
                dict(ble_interval_ms=200, ble_latency=9)):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(**changes), 'B10')
        for latency in (-1, 32, True, 1.0, '1'):
            with self.subTest(latency=latency):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(ble_latency=latency), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b8_args(ble_gap_ms=0, ble_latency=1), 'B8')

    def test_ble_tx_dbm_mapping(self):
        for dbm, btx in zip((-12, -9, -6, -3, 0, 3, 6, 9), range(4, 12)):
            with self.subTest(dbm=dbm):
                cfg = profiles.config(b10_args(ble_tx_dbm=dbm), 'B10')
                self.assertEqual(cfg['btx'], btx)
        cfg = profiles.config(b10_args(ble_tx_dbm=None), 'B10')
        self.assertNotIn('btx', cfg)
        for dbm in (-15, -13, -11, -1, 1, 2, 10, True, 3.0, '3'):
            with self.subTest(dbm=dbm):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(ble_tx_dbm=dbm), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b8_args(ble_tx_dbm=0), 'B8')

    def test_send_sleep_and_pace(self):
        cfg = profiles.config(b10_args(ble_send_sleep=True), 'B10')
        self.assertEqual(cfg['bsave'], 1)
        cfg = profiles.config(b10_args(ble_send_sleep=False), 'B10')
        self.assertNotIn('bsave', cfg)
        for value in (2, 'true', 1.0):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(ble_send_sleep=value), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b8_args(ble_send_sleep=True), 'B8')
        for pace in (2, 4, 8, 16):
            with self.subTest(pace=pace):
                cfg = profiles.config(b10_args(ble_pace=pace), 'B10')
                self.assertEqual(cfg['pace'], pace)
        cfg = profiles.config(b10_args(ble_pace=0), 'B10')
        self.assertNotIn('pace', cfg)
        for pace in (1, 3, 6, 32, True, '4'):
            with self.subTest(pace=pace):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(ble_pace=pace), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b10_args(ble_pace=4, ble_gap_ms=4), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b8_args(ble_gap_ms=0, ble_pace=4), 'B8')

    def test_fixed_bytes_controls(self):
        for size in (512, 1024, 2048, 4096, 8192, 16384):
            with self.subTest(size=size):
                cfg = profiles.config(b10_args(fixed_bytes=size), 'B10')
                self.assertEqual(cfg['fixed'], size)
                self.assertEqual((cfg['off'], cfg['work'], cfg['pipe'], cfg['payload'],
                                  cfg['kbps']), (3, 0, 1, 0, 0))
                for key in ('waitlow', 'exposure', 'cache', 'stride', 'replay'):
                    self.assertNotIn(key, cfg)
        cfg = profiles.config(b8_args(fixed_bytes=512), 'B8')
        self.assertEqual(cfg['fixed'], 512)
        cfg = profiles.config(b10_args(fixed_bytes=0), 'B10')
        self.assertNotIn('fixed', cfg)
        for size in (-512, 256, 511, 16385, True, 512.0, '512'):
            with self.subTest(size=size):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(fixed_bytes=size), 'B10')
        invalid = [
            (b10_args(camera_off='default', fixed_bytes=512), 'B10'),
            (b10_args(work='connected', fixed_bytes=512), 'B10'),
            (b10_args(pipeline=False, fixed_bytes=512), 'B10'),
            (b10_args(size='128x128', payload='flow', fixed_bytes=512), 'B10'),
            (b10_args(max_kbps=64, fixed_bytes=512), 'B10'),
            (b8_args(fixed_bytes=512, wait_low=True), 'B8'),
            (b8_args(fixed_bytes=512, exposure='lock'), 'B8'),
            (b8_args(fixed_bytes=512, cache_kib=1024), 'B8'),
            (b8_args(fixed_bytes=512, send_every=2), 'B8'),
            (b8_args(fixed_bytes=512, cache_kib=1024, send_every=2, replay_every=2), 'B8'),
            (base_args(camera_off='retain', size='384x384', idle_mhz=80, gate_xclk=True,
                       auto_sleep=True, fixed_bytes=512), 'B15'),
        ]
        for args, label in invalid:
            with self.subTest(label=label, args=args):
                with self.assertRaises(ValueError):
                    profiles.config(args, label)
        cfg = profiles.config(b8_args(fixed_bytes=512, wait_low=False, exposure='auto',
                                      cache_kib=0, send_every=1, replay_every=0), 'B8')
        self.assertEqual(cfg['fixed'], 512)

    def test_b10_batch_and_b8_compatibility(self):
        for batch in (2, 4):
            with self.subTest(batch=batch):
                cfg = profiles.config(b10_args(batch_frames=batch), 'B10')
                self.assertEqual(cfg['batch'], batch)
                self.assertEqual((cfg['ps'], cfg['pipe'], cfg['off'], cfg['work'],
                                  cfg['payload'], cfg['kbps']), (0, 1, 3, 0, 0, 0))
        for changes in (
                dict(pipeline=False), dict(max_kbps=64), dict(work='connected'),
                dict(camera_off='default'), dict(payload='flow', size='128x128'),
                dict(batch_frames=5, queue_depth=4)):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    profiles.config(b10_args(**(dict(batch_frames=2) | changes)), 'B10')
        cfg = profiles.config(b8_args(batch_frames=2, wifi_ps='min', listen_interval=None),
                              'B8')
        self.assertEqual((cfg['batch'], cfg['ps']), (2, 1))
        cfg = profiles.config(b8_args(size='128x128', payload='flow', batch_frames=4,
                                      wifi_ps='min', listen_interval=None), 'B8')
        self.assertEqual((cfg['batch'], cfg['payload']), (4, 2))
        with self.assertRaises(ValueError):
            profiles.config(b8_args(batch_frames=2, wifi_ps='off', listen_interval=None,
                                    wifi_sleep=False), 'B8')


class BleSuitePlans(unittest.TestCase):
    def test_registry_and_old_counts(self):
        self.assertEqual(profiles.BLE_SUITES, ('bleidle', 'blelink', 'bletx', 'blebytes', 'blebatch',
                                               'blewake', 'blegap', 'blepm', 'bleverify'))
        self.assertEqual(profiles.WORK[3], 'ble-idle')
        self.assertEqual(profiles.SUITES[-len(profiles.BLE_SUITES):], profiles.BLE_SUITES)
        counts = {'simple': 39, 'eco': 37, 'tune': 36, 'tune-core': 16,
                  'breakdown': 15, 'flow': 15, 'optimize': 20, 'sleep': 12,
                  'camcpu': 17, 'camexp': 17, 'history': 25, 'batch': 18}
        args = base_args()
        for name, count in counts.items():
            with self.subTest(suite=name):
                self.assertEqual(len(profiles.suite(args, name)), count)

    def test_old_fixed_suites_ignore_r10_candidate_controls(self):
        plain = base_args()
        custom = base_args(ble_latency=7, ble_tx_dbm=3, ble_send_sleep=True,
                           ble_pace=8, fixed_bytes=1024)
        for name in ('breakdown', 'optimize', 'flow', 'sleep', 'radio', 'placement',
                     'scaling', 'batch', 'camcpu', 'camexp', 'history', 'eco', 'tune',
                     'simple', 'links'):
            with self.subTest(suite=name):
                self.assertEqual(profiles.suite(custom, name), profiles.suite(plain, name))
        interval_custom = base_args(ble_interval_ms=30)
        for name in ('breakdown', 'optimize', 'batch', 'camcpu', 'history', 'eco', 'tune'):
            with self.subTest(interval_suite=name):
                self.assertEqual(profiles.suite(interval_custom, name),
                                 profiles.suite(plain, name))

    def test_bleidle_sweep(self):
        rows = profiles.suite(base_args(), 'bleidle')
        expected = [(15, 0), (15, 1), (15, 3), (15, 7), (15, 15), (15, 31),
                    (30, 0), (60, 0), (100, 0), (200, 0), (15, 0)]
        self.assertEqual(len(rows), len(expected))
        self.assertEqual([(r['interval'], r.get('latency', 0)) for r in rows], expected)
        for (interval, latency), row in zip(expected, rows):
            self.assertEqual(
                (row['mode'], row['work'], row['off'], row['gate'], row['pm'],
                 row['cpu'], row['idle'], row['vga'], row['quality'], row['gap'],
                 row['phy'], row['interval'], row['pipe'], row['depth'], row['payload'],
                 row['batch'], row['mic'], row['kbps']),
                (10, 3, 3, 1, 1, 240, 80, 3, 10, 0, 2, interval, 1, 4, 0, 1, 0, 0),
            )
            if latency:
                self.assertEqual(row['latency'], latency)
            else:
                self.assertNotIn('latency', row)
            for key in ('btx', 'bsave', 'pace', 'fixed'):
                self.assertNotIn(key, row)
        custom = profiles.suite(base_args(ble_latency=7, ble_interval_ms=30, ble_tx_dbm=3,
                                          ble_send_sleep=True, ble_pace=8,
                                          fixed_bytes=1024), 'bleidle')
        self.assertEqual(custom, rows)

    def test_blelink_pairs(self):
        self.assertEqual(profiles.suite(base_args(), 'blelink')[2]['latency'], 7)
        args = base_args(ble_latency=7, ble_interval_ms=30)
        rows = profiles.suite(args, 'blelink')
        self.assertEqual(len(rows), 10)
        for block, fps in zip((rows[:5], rows[5:]), (1, 4)):
            with self.subTest(fps=fps):
                period = 1000 // fps
                offline, connected0, connected_cand, full0, full_cand = block
                self.assertEqual(
                    (offline['mode'], offline['period'], offline['work'], offline['pipe'],
                     offline['ps'], offline['gate'], offline['pm'], offline['off'],
                     offline['vga'], offline['quality'], offline['cpu'], offline['idle']),
                    (15, period, 0, 0, 0, 1, 1, 3, 3, 10, 240, 80),
                )
                for row in block[1:]:
                    self.assertEqual(
                        (row['mode'], row['period'], row['off'], row['gate'], row['pm'],
                         row['cpu'], row['idle'], row['vga'], row['quality'], row['gap'],
                         row['phy'], row['pipe'], row['depth'], row['payload'], row['batch']),
                        (10, period, 3, 1, 1, 240, 80, 3, 10, 0, 2, 1, 4, 0, 1),
                    )
                    for key in ('bsave', 'btx', 'pace', 'fixed'):
                        self.assertNotIn(key, row)
                self.assertEqual(
                    (connected0['work'], connected_cand['work'],
                     full0['work'], full_cand['work']),
                    (2, 2, 0, 0),
                )
                self.assertEqual((connected0['interval'], full0['interval']), (15, 15))
                self.assertEqual((connected_cand['interval'], full_cand['interval']), (30, 30))
                for row in (connected0, full0):
                    self.assertNotIn('latency', row)
                for row in (connected_cand, full_cand):
                    self.assertEqual(row['latency'], 7)
        ignored = profiles.suite(base_args(ble_latency=7, ble_interval_ms=30, ble_tx_dbm=3,
                                           ble_send_sleep=True, ble_pace=8), 'blelink')
        self.assertEqual(ignored, rows)

    def test_bletx_variants(self):
        rows = profiles.suite(base_args(ble_latency=7, ble_interval_ms=30,
                                        ble_send_sleep=True, ble_tx_dbm=6, ble_pace=2),
                              'bletx')
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[10], dict(rows[0], bpool=1))
        self.assertEqual(rows[11], dict(rows[1], bpool=1))
        rows = rows[:10]
        for row in rows:
            self.assertEqual(
                (row['mode'], row['period'], row['work'], row['pipe'], row['off'],
                 row['gate'], row['pm'], row['cpu'], row['idle'], row['vga'],
                 row['quality'], row['gap'], row['phy'], row['interval'], row['depth'],
                 row['payload'], row['batch']),
                (10, 250, 0, 1, 3, 1, 1, 240, 80, 3, 10, 0, 2, 30, 4, 0, 1),
            )
            self.assertEqual(row['latency'], 7)
            self.assertNotIn('fixed', row)
        self.assertEqual([r.get('bsave') for r in rows],
                         [None, 1, None, None, None, None, None, None, None, None])
        self.assertEqual([r.get('pace') for r in rows],
                         [None, None, 4, 8, 16, None, None, None, None, None])
        self.assertEqual([r.get('btx') for r in rows],
                         [None, None, None, None, None, 11, 9, 8, 6, 4])
        for row in rows:
            for key in ('bsave', 'pace', 'btx'):
                if row.get(key) is None:
                    self.assertNotIn(key, row)
        plain = profiles.suite(base_args(), 'bletx')
        self.assertEqual([r.get('btx') for r in plain[:10]],
                         [None, None, None, None, None, 11, 9, 8, 6, 4])
        self.assertEqual({row['interval'] for row in plain}, {15})
        self.assertFalse(any('latency' in row for row in plain))

    def test_blebytes_variants(self):
        sizes = (512, 1024, 2048, 4096, 8192, 16384)
        rows = profiles.suite(base_args(ble_latency=7, ble_interval_ms=30,
                                        ble_send_sleep=True, ble_tx_dbm=3, ble_pace=8),
                              'blebytes')
        self.assertEqual(len(rows), 14)
        for row in rows[:7]:
            self.assertEqual(
                (row['mode'], row['period'], row['off'], row['gate'], row['pm'],
                 row['cpu'], row['idle'], row['vga'], row['quality'], row['gap'],
                 row['phy'], row['interval'], row['pipe'], row['depth'], row['payload'],
                 row['batch'], row['ps'], row['pull'], row['active'], row['latency'],
                 row['btx'], row['bsave'], row['pace']),
                (10, 1000, 3, 1, 1, 240, 80, 3, 10, 0, 2, 30, 1, 4, 0, 1, 0, 0, 0, 7,
                 9, 1, 8),
            )
            for key in ('waitlow', 'exposure', 'cache', 'stride', 'replay'):
                self.assertNotIn(key, row)
        self.assertEqual([r['work'] for r in rows[:7]], [2] + [0] * 6)
        self.assertNotIn('fixed', rows[0])
        self.assertEqual([r['fixed'] for r in rows[1:7]], list(sizes))
        for row in rows[7:]:
            self.assertEqual(
                (row['mode'], row['period'], row['off'], row['gate'], row['pm'],
                 row['cpu'], row['idle'], row['vga'], row['quality'], row['gap'],
                 row['interval'], row['pipe'], row['depth'], row['payload'], row['batch'],
                 row['ps'], row['listen'], row['active'], row['pull'], row['tx']),
                (8, 1000, 3, 1, 1, 240, 80, 3, 10, 4, 0, 1, 4, 0, 1, 2, 5, 8, 1, 44),
            )
            for key in NEW_WIRE_KEYS:
                if key == 'fixed':
                    continue
                self.assertNotIn(key, row)
        self.assertEqual([r['work'] for r in rows[7:]], [2] + [0] * 6)
        self.assertNotIn('fixed', rows[7])
        self.assertEqual([r['fixed'] for r in rows[8:]], list(sizes))

    def test_blebatch_mirrored_batches(self):
        pooled = profiles.suite(base_args(ble_large_mbuf=True), 'blebatch')
        self.assertTrue(all(c.get('bpool') == 1 for c in pooled))
        rows = profiles.suite(base_args(ble_latency=7, ble_interval_ms=30,
                                        ble_send_sleep=True, ble_tx_dbm=3, ble_pace=8),
                              'blebatch')
        self.assertEqual(len(rows), 10)
        expected = [(1, 1000, 1), (1, 1000, 2), (1, 1000, 2), (1, 1000, 1),
                    (4, 250, 1), (4, 250, 2), (4, 250, 4), (4, 250, 4), (4, 250, 2),
                    (4, 250, 1)]
        self.assertEqual([(1000 // r['period'], r['period'], r['batch']) for r in rows],
                         expected)
        for row in rows:
            self.assertEqual(
                (row['mode'], row['work'], row['pipe'], row['off'], row['gate'],
                 row['pm'], row['cpu'], row['idle'], row['vga'], row['quality'],
                 row['gap'], row['phy'], row['interval'], row['depth'], row['payload'],
                 row['ps'], row['active'], row['latency'], row['btx'], row['bsave'],
                 row['pace']),
                (10, 0, 1, 3, 1, 1, 240, 80, 3, 10, 0, 2, 30, 4, 0, 0, 0, 7, 9, 1, 8),
            )
        self.assertEqual([r['batch'] for r in rows],
                         [1, 2, 2, 1, 1, 2, 4, 4, 2, 1])
        self.assertEqual([r['period'] for r in rows],
                         [1000, 1000, 1000, 1000, 250, 250, 250, 250, 250, 250])

    def test_ble_suites_require_mic_off(self):
        for name in profiles.BLE_SUITES:
            with self.subTest(suite=name):
                with self.assertRaises(ValueError):
                    profiles.suite(base_args(mic=True), name)

    def test_release_limited_to_pm_camera_pipeline(self):
        cfg = profiles.config(b10_args(ble_release_cpu=True, ble_no_assess=True), 'B10')
        self.assertEqual((cfg['brel'], cfg['bnoeval']), (1, 1))
        for change in (dict(auto_sleep=False), dict(pipeline=False), dict(work='connected'),
                       dict(batch_frames=2), dict(payload='flow', size='128x128')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                profiles.config(b10_args(ble_release_cpu=True, **change), 'B10')
        with self.assertRaises(ValueError):
            profiles.config(b8_args(ble_no_assess=True), 'B8')

    def test_wake_controls(self):
        rows = profiles.suite(base_args(), 'blewake')
        ref = profiles.suite(base_args(ble_latency=15, ble_tx_dbm=3), 'blebytes')[5]
        self.assertEqual(rows[:4], [ref, dict(ref, bnoeval=1), dict(ref, bnoeval=1), ref])
        self.assertEqual([r.get('fixed') for r in rows[4:]], [None, None, 512, 512])
        self.assertEqual([r['work'] for r in rows[4:]], [2, 2, 0, 0])
        self.assertEqual(rows[5], dict(rows[4], bnoeval=1))
        self.assertEqual(rows[6], dict(rows[7], bnoeval=1))
        gaps = profiles.suite(base_args(ble_no_assess=True), 'blegap')
        self.assertEqual([r['interval'] for r in gaps], [15,30,60,120,120,60,30,15,15])
        self.assertEqual({r['interval']*(r['latency']+1) for r in gaps}, {240})
        self.assertEqual([r['fixed'] for r in gaps], [8192]*4+[512]*4+[8192])
        self.assertEqual(gaps[0], gaps[-1])
        self.assertTrue(all(r['bnoeval'] == 1 for r in gaps))

    def test_pm_factorial_and_real_jpeg(self):
        args = base_args(ble_no_assess=True, ble_interval_ms=30, ble_latency=7)
        rows = profiles.suite(args, 'blepm')
        self.assertEqual([(r.get('brel', 0), r.get('bsave', 0)) for r in rows],
                         [(0,0), (1,0), (1,1), (0,1), (0,0)])
        self.assertTrue(all(r['interval']==30 and r['latency']==7 and r['fixed']==8192 for r in rows))
        with self.assertRaises(ValueError):
            profiles.suite(base_args(), 'bleverify')
        args.ble_release_cpu = args.ble_send_sleep = True
        rows = profiles.suite(args, 'bleverify')
        self.assertEqual([r['period'] for r in rows], [1000]*4+[250]*4)
        for i in (0, 4):
            a,b,c,d = rows[i:i+4]
            self.assertEqual((a,b), (d,c))
            self.assertFalse('fixed' in a or 'brel' in a or 'bnoeval' in a)
            self.assertEqual(b, dict(a, interval=30, latency=7, brel=1, bsave=1, bnoeval=1))


if __name__ == '__main__':
    unittest.main()
