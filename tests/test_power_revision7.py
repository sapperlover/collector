import csv
import json
from pathlib import Path
import tempfile
import unittest

from power_benchmark import __main__ as bench, breakdown, flow
from power_benchmark.report import metrics
from tests.test_power_eco import cli


def plan(*args):
    proc = cli('sweep', *args)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


def reports(name):
    for case, cfg in enumerate(plan(name, '--seconds', '4'), 1):
        n = 0 if cfg['mode'] == 1 or cfg['work'] == 1 else 4000 // cfg['period']
        sent = n - int(cfg['payload'] >= 2) if cfg['mode'] in (8, 10) and not cfg['work'] else 0
        dev = dict(build='test', revision=7, captured=n, flows=n-1 if cfg['payload'] == 2 else 0,
                   tx_phy=cfg['phy'], interval_units=cfg['interval']*4//5)
        power = dict(voltage_v=5, mean_current_a=case/1000, peak_current_a=.2, energy_j=case*.02)
        yield metrics(dict(config=cfg, case=case, suite=name, time='', start_epoch_s=1,
                           device=dev, received=sent, power=power), None, None)


class RevisionSeven(unittest.TestCase):
    def test_plans(self):
        optimize = plan('optimize')
        self.assertEqual(len(optimize), 20)
        self.assertEqual({row['depth'] for row in optimize[14:]}, {4, 12})
        sleep = plan('sleep')
        self.assertEqual(len(sleep), 12)
        for a, b in zip(sleep[::2], sleep[1::2]):
            self.assertEqual(dict(a, pm=1), b)
            self.assertEqual((a['gate'], a['pm']), (1, 0))
        self.assertEqual(plan('sleep', '--start-case', '3', '--end-case', '4'), sleep[2:4])
        for options in [('--queue-depth', '12'), ('--payload', 'flow'), ('--auto-sleep',),
                        ('--work', 'standby', '--idle-mhz', '80')]:
            self.assertNotEqual(cli('run', 'B8', '--camera-off', 'retain', *options).returncode, 0)

    def test_report_to_breakdown(self):
        data = list(reports('breakdown'))
        self.assertEqual(len(data), 15)
        def read():
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'summary.csv'
                with path.open('w', newline='') as f:
                    writer = csv.DictWriter(f, fieldnames=data[0].keys())
                    writer.writeheader()
                    writer.writerows(data)
                return breakdown.compute(*breakdown.load_report(path))
        data.append(dict(data[0], issues='timeout'))
        result = read()
        self.assertFalse(result['problems'], result['problems'])
        for group in result['groups']:
            self.assertAlmostEqual(sum(group['cells'][k]['pct'] for k in breakdown.COMPONENTS), 100)
        data[11]['build'] = 'another'
        self.assertIsNone(read()['groups'][0]['cells']['transmission']['mW'])

    def test_flow_deltas(self):
        data = list(reports('flow'))
        self.assertEqual(len(data), 15)
        results = list(flow.differences(data))
        self.assertEqual(len(results), 12)
        self.assertFalse(any(row['issue'] for row in results), results)
        self.assertAlmostEqual(results[0]['delta_mJ_per_pair'], 5*4/15, places=4)
        self.assertEqual(results[-1]['delta_mW'], 25)
        data[-1]['issues'] = 'late_frames'
        self.assertIsNone(list(flow.differences(data))[-1]['delta_mW'])

    def test_received_motion(self):
        cfg = plan('flow', '--seconds', '4')[8]
        frames = bench.Frames('', 7, payload=2, save_flow=True)
        packet = bytes([4, 0]) + bytes([128, 128])*255
        for seq in range(2, 17):
            frames.frame(seq, packet)
        dev = dict(cfg, revision=7, id=7, captured=16, sent=15, flows=15,
                   payload_bytes=15*512, valid_vectors=15, errors=0, missed=0, failure='')
        row = bench.summarize(cfg, dev, frames)
        self.assertEqual(row['issues'], [])
        self.assertEqual(row['flow_mean_px'], 1)
        self.assertEqual(row['flow_fields'][0]['xy_q4'][1], (-128, -128))
        frames.frame(16, packet)
        frames.frame(17, bytes([128, 0])+packet[2:])
        self.assertEqual(frames.invalid, 2)
        for payload, size in [(3, 512), (4, 1024)]:
            f = bench.Frames('', 1, payload=payload)
            f.frame(1, bytes(size))
            f.frame(2, bytes(size))
            f.frame(3, bytes(size-1))
            f.frame(3, bytes([1])*size)
            self.assertEqual((f.count, f.total, f.invalid), (1, size, 3))
