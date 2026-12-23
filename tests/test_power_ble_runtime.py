import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from power_benchmark import __main__ as bench, ble, compare, report


def sample(work=3, fixed=0, batch=1):
    cfg = dict(mode=10, seconds=3, period=1000, mic=0, quality=10, vga=3, ps=0,
               work=work, gate=1, off=3, pm=1, pipe=1, phy=2, interval=15, latency=7,
               btx=8, tx=78, fixed=fixed, batch=batch)
    rx = bench.Frames('', 31, fixed=fixed)
    if not work:
        for i in (1, 2, 3):
            rx.frame(i, bytes([i]) * fixed if fixed else b'\xff\xd8xx\xff\xd9')
    dev = dict(bench.R9_WIRE_DEFAULTS, **bench.R10_WIRE_DEFAULTS)
    dev.update(cfg)
    dev.update(id=31, revision=10, payload=0, depth=4, group=1, active=0, failure='',
               errors=0, missed=0, sleep_us=1500000, captured=0 if work == 3 else 3,
               sent=rx.count, payload_bytes=rx.total, bursts=math.ceil(rx.count / batch),
               mtu=247, ble_start_mtu=247, tx_phy=2, rx_phy=2, ble_start_tx_phy=2, ble_start_rx_phy=2,
               ble_start_units=12, interval_units=12, ble_start_latency=7, ble_latency=7,
               ble_start_level=8, ble_level=8, ble_power_rc=0, ble_timeout=400, ble_start_timeout=400,
               ble_updates=0, ble_rssi_start=127, ble_rssi_end=-53)
    return cfg, dev, rx


class BleRuntime(unittest.TestCase):
    def metrics(self, cfg, dev, rx):
        row = bench.summarize(cfg, dev, rx)
        self.assertEqual(row['issues'], [])
        row.update(time='', case=1, start_epoch_s=0,
                   power=dict(mean_current_a=.01, peak_current_a=.02, voltage_v=5, energy_j=.15))
        return report.metrics(row, None, None)

    def test_idle_qualified(self):
        data = self.metrics(*sample())
        self.assertEqual((data['work'], data['target_capture_fps'], data['received']),
                         ('ble-idle', None, 0))
        self.assertEqual((data['ble_latency'], data['ble_actual_ms'], data['ble_actual_dBm'],
                          data['ble_timeout_ms'], data['ble_rssi_start'], data['ble_rssi_end']),
                         (7, 15, 0, 4000, None, -53))
        self.assertIsNone(data['tx_dBm'])
        self.assertIsNone(data['J_per_received'])

    def test_acceptance_needs_readback(self):
        cfg, dev, rx = sample()
        for change, flag in [(dict(ble_start_units=24), 'ble_start_interval_mismatch'),
                             (dict(interval_units=24), 'ble_interval_mismatch'),
                             (dict(ble_latency=0), 'ble_latency_mismatch'),
                             (dict(ble_updates=1), 'ble_link_changed'),
                             (dict(ble_start_level=11), 'ble_power_mismatch'),
                             (dict(ble_power_rc=-1), 'ble_power_mismatch'),
                             (dict(ble_start_mtu=23), 'ble_link_changed'),
                             (dict(mtu=23), 'ble_mtu_mismatch'),
                             (dict(ble_start_units=0), 'ble_link_unconfirmed'),
                             (dict(captured=1), 'unexpected_capture'),
                             (dict(bsave=1), 'control_mismatch')]:
            with self.subTest(change=change):
                self.assertIn(flag, bench.summarize(cfg, dict(dev, **change), rx)['issues'])

    def test_fixed_packets(self):
        cfg, dev, rx = sample(work=0, fixed=16384)
        data = self.metrics(cfg, dev, rx)
        self.assertEqual((data['payload'], data['payload_bytes'], data['jpeg_bytes']),
                         ('fixed', 49152, None))
        self.assertIsNone(compare.parse_row(data))
        rx.frame(4, bytes([5])*16384)
        rx.frame(4, bytes([4])*512)
        rx.frame(5, bytes([5])*16384)
        self.assertEqual((rx.count, rx.invalid), (3, 3))
        self.assertIn('transfer_mismatch', bench.summarize(cfg, dev, rx)['issues'])

    def test_r11_controls_and_arrival_offsets(self):
        cfg, dev, rx = sample(work=0, fixed=8192)
        cfg.update(bnoeval=1, brel=1)
        dev.update(cfg, revision=11, ble_assess_available=True, ble_assess_init=0,
                   ble_releases=3, ble_busy_releases=2, ble_start_octets=251, ble_tx_octets=251)
        data = self.metrics(cfg, dev, rx)
        self.assertEqual((data['ble_no_assess'], data['ble_release_cpu'], data['ble_busy_releases']), (1,1,2))
        for changes, issue in ((dict(brel=0), 'control_mismatch'),
                               (dict(ble_releases=0), 'ble_release_unconfirmed'),
                               (dict(ble_assess_init=1), 'ble_assessment_unconfirmed'),
                               (dict(ble_tx_octets=0), 'ble_dle_unconfirmed')):
            self.assertIn(issue, bench.summarize(cfg, dev | changes, rx)['issues'])
        rx.arrivals = [10.26, 11.15, 12.22]
        timing = bench.ble_arrival_metrics(cfg, rx, 10)
        self.assertEqual(timing['ble_arrival_ms'], [260,150,220])
        self.assertEqual((timing['ble_arrival_p95_ms'], timing['ble_arrival_after_250']), (260,1))
        self.assertEqual(bench.ble_arrival_metrics(dict(cfg, batch=2), rx, 10), {})
        rx.last_seq = 4
        self.assertEqual(bench.ble_arrival_metrics(cfg, rx, 10), {})

    def test_short_final_batch_and_energy_denominator(self):
        cfg, dev, rx = sample(work=0, batch=2)
        self.assertEqual(self.metrics(cfg, dev, rx)['bursts'], 2)
        self.assertIn('burst_count', bench.summarize(cfg, dict(dev, bursts=1), rx)['issues'])
        cfg, dev, rx = sample(work=2)
        dev.update(wait_us=100, dma_us=99, capture_bytes=32, cached=0, cache_us=0)
        self.assertIsNone(self.metrics(cfg, dev, rx)['J_per_received'])

    @patch('power_benchmark.ble.subprocess.run')
    def test_central_scoped_to_peer(self, run):
        device = SimpleNamespace(address='AB:CD:EF:78:90:12',
                                 details={'path':'/org/bluez/hci1/dev_AB_CD_EF_78_90_12'})
        cfg = dict(interval=60, latency=3)
        run.return_value.returncode = 0
        run.return_value.stdout = '> LE 00:11:22:33:44:55 handle 2 state 1'
        with self.assertRaises(ValueError):
            ble.central_update(device, cfg, 'hci', math.inf)
        self.assertEqual(run.call_count, 1)
        run.return_value.stdout += '\n> LE AB:CD:EF:78:90:12 handle 66 state 1'
        ble.central_update(device, cfg, 'hci', math.inf)
        self.assertEqual(run.call_args.args[0], ['/usr/bin/hcitool', '-i', 'hci1', 'lecup',
                        '--handle', '66', '--min', '48', '--max', '48', '--latency', '3', '--timeout', '400'])
        with self.assertRaises(ValueError):
            ble.central_update(device, cfg, 'sudo', 0)
        self.assertEqual(run.call_count, 4)
