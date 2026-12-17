import argparse
from contextlib import redirect_stdout
import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from power_benchmark import __main__ as bench, compare
from power_benchmark.report import metrics


def cli(*args):
    return subprocess.run([sys.executable, '-m', 'power_benchmark', *args, '--dry-run'],
                          capture_output=True, text=True)


def plan(name, *args):
    proc = cli('sweep', name, *args)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


def run_config(*args):
    proc = cli('run', *args)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)[0]


class RevisionEightPlans(unittest.TestCase):
    def test_radio_suite(self):
        rows = plan('radio')
        self.assertEqual(len(rows), 30)
        for row in rows:
            self.assertEqual(
                (row['vga'], row['quality'], row['gate'], row['off'],
                 row['cpu'], row['idle'], row['xclk'], row['pll'], row['sensor'],
                 row['kbps'], row['payload'], row['depth']),
                (3, 10, 1, 3, 240, 80, 20, 1, 0, 0, 0, 8 if row['mode'] == 8 else 4),
            )
        self.assertTrue(all(row['pm'] for row in rows[:24]))
        for control, index in zip(rows[24:], (2, 5, 11, 14, 17, 23)):
            self.assertEqual(control, dict(rows[index], pm=0))
        expected = [
            (15, 0, 0, 0, 0, 1, 1),
            (8, 2, 1, 0, 50, 1, 1),
            (8, 0, 1, 0, 50, 1, 1),
            (8, 0, 1, 0, 25, 1, 1),
            (8, 0, 1, 0, 15, 1, 1),
            (8, 0, 1, 0, 8, 1, 1),
            (8, 0, 2, 5, 50, 1, 1),
            (8, 0, 2, 5, 8, 1, 1),
            (8, 0, 1, 0, 8, 2, 1),
            (8, 0, 1, 0, 8, 4, 1),
            (8, 0, 1, 0, 8, 4, 4),
            (10, 0, 0, 0, 0, 1, 1),
        ]
        for block, period in ((rows[:12], 1000), (rows[12:24], 250)):
            with self.subTest(period=period):
                self.assertEqual({row['period'] for row in block}, {period})
                actual = [(row['mode'], row['work'], row['ps'], row['listen'], row['active'],
                           row['batch'], row['group']) for row in block]
                self.assertEqual(actual, expected)
                for row in block:
                    if row['mode'] == 8:
                        self.assertEqual((row['pipe'], row['pull']), (1, 1))
                    elif row['mode'] == 10:
                        self.assertEqual((row['pipe'], row['pull'], row['phy'], row['gap'],
                                          row['interval']), (1, 0, 2, 0, 15))
                    else:
                        self.assertEqual((row['pipe'], row['pull']), (0, 0))

    def test_clustered_suite(self):
        rows = plan('clustered')
        self.assertEqual(len(rows), 8)
        expected = []
        for vga, payload in ((3, 0), (2, 2)):
            expected.extend([
                (15, vga, payload, 0, 0, 1, 1, 0, 0),
                (15, vga, payload, 0, 0, 1, 4, 0, 0),
                (8, vga, payload, 1, 8, 4, 1, 1, 1),
                (8, vga, payload, 1, 8, 4, 4, 1, 1),
            ])
        actual = [(row['mode'], row['vga'], row['payload'], row['ps'], row['active'],
                   row['batch'], row['group'], row['pull'], row['pipe']) for row in rows]
        self.assertEqual(actual, expected)
        for row in rows:
            self.assertEqual(row['depth'], 8 if row['mode'] == 8 else 4)
            self.assertEqual(
                (row['period'], row['gate'], row['pm'], row['off'], row['cpu'], row['idle'],
                 row['xclk'], row['pll'], row['sensor'], row['kbps'], row['work']),
                (250, 1, 1, 3, 240, 80, 20, 1, 0, 0, 0),
            )

    def test_old_suites_unchanged(self):
        counts = {'simple': 39, 'eco': 37, 'tune': 36, 'tune-core': 16,
                  'breakdown': 15, 'flow': 15, 'optimize': 20, 'sleep': 12}
        for name, count in counts.items():
            with self.subTest(suite=name):
                rows = plan(name)
                self.assertEqual(len(rows), count)
                self.assertTrue(all((row['active'], row['batch'], row['group']) == (0, 1, 1)
                                    for row in rows))


class RevisionEightControls(unittest.TestCase):
    def test_valid_controls(self):
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-sleep',
                         '--wifi-active-ms', '8')
        self.assertEqual((cfg['active'], cfg['batch'], cfg['group']), (8, 1, 1))
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-ps', 'max',
                         '--listen-interval', '5', '--wifi-active-ms', '60')
        self.assertEqual((cfg['active'], cfg['ps'], cfg['listen']), (60, 2, 5))
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-ps', 'max', '--pipeline',
                         '--batch-frames', '4', '--size', '128x128', '--payload', 'flow')
        self.assertEqual((cfg['active'], cfg['batch'], cfg['group'], cfg['payload']),
                         (0, 4, 1, 2))
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-sleep', '--pipeline',
                         '--batch-frames', '2', '--queue-depth', '2')
        self.assertEqual(cfg['batch'], 2)
        cfg = run_config('B15', '--camera-off', 'retain', '--group-frames', '4')
        self.assertEqual((cfg['active'], cfg['batch'], cfg['group']), (0, 1, 4))
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-sleep', '--pipeline',
                         '--wifi-active-ms', '8', '--batch-frames', '4', '--group-frames', '4')
        self.assertEqual((cfg['active'], cfg['batch'], cfg['group']), (8, 4, 4))
        cfg = run_config('B8', '--camera-off', 'retain', '--wifi-ps', 'min',
                         '--work', 'connected', '--group-frames', '4')
        self.assertEqual((cfg['work'], cfg['group']), (2, 4))

    def test_invalid_controls(self):
        invalid = [
            ('B8', '--camera-off', 'retain', '--wifi-ps', 'min', '--wifi-active-ms', '7'),
            ('B8', '--camera-off', 'retain', '--wifi-ps', 'min', '--wifi-active-ms', '61'),
            ('B15', '--wifi-active-ms', '20'),
            ('B8', '--wifi-active-ms', '20'),
            ('B8', '--camera-off', 'retain', '--wifi-ps', 'burst', '--wifi-active-ms', '20'),
            ('B10', '--camera-off', 'retain', '--pipeline', '--batch-frames', '2'),
            ('B8', '--camera-off', 'retain', '--batch-frames', '2'),
            ('B8', '--camera-off', 'retain', '--pipeline', '--batch-frames', '2'),
            ('B8', '--camera-off', 'retain', '--pipeline', '--wifi-sleep', '--batch-frames', '2',
             '--work', 'connected'),
            ('B8', '--camera-off', 'retain', '--pipeline', '--wifi-sleep', '--batch-frames', '4',
             '--queue-depth', '2'),
            ('B8', '--camera-off', 'retain', '--pipeline', '--wifi-sleep', '--batch-frames', '2',
             '--max-kbps', '100'),
            ('B8', '--camera-off', 'retain', '--wifi-sleep', '--group-frames', '4'),
            ('B8', '--camera-off', 'retain', '--wifi-sleep', '--pipeline', '--batch-frames', '2',
             '--group-frames', '4'),
            ('B8', '--camera-off', 'retain', '--wifi-sleep', '--group-frames', '4',
             '--work', 'standby'),
            ('B8', '--wifi-ps', 'min', '--group-frames', '4'),
            ('B10', '--camera-off', 'retain', '--group-frames', '4'),
            ('B15', '--group-frames', '4'),
            ('B8', '--camera-off', 'retain', '--pipeline', '--wifi-sleep', '--batch-frames', '0'),
            ('B8', '--camera-off', 'retain', '--wifi-sleep', '--group-frames', '17'),
        ]
        for options in invalid:
            with self.subTest(options=options):
                self.assertNotEqual(cli('run', *options).returncode, 0)


class RevisionEightStatus(unittest.TestCase):
    def batch_case(self):
        cfg = run_config('B8', '--seconds', '4', '--fps', '4', '--camera-off', 'retain',
                         '--wifi-sleep', '--pipeline', '--wifi-active-ms', '8',
                         '--batch-frames', '4', '--group-frames', '4')
        frames = bench.Frames('', 1)
        frames.count, frames.total = 16, 16000
        dev = dict(mode=8, id=1, revision=8, captured=16, sent=16,
                   payload_bytes=16000, jpeg_bytes=16000, active=8, batch=4, group=4,
                   bursts=4, rssi_start=-48, rssi_end=-52, reject_code=-1,
                   work=0, payload=0, depth=4, gate=0, pm=0, pipe=1,
                   errors=0, missed=0, failure='')
        return cfg, dev, frames

    def test_status_echo_and_bursts(self):
        cfg, dev, frames = self.batch_case()
        self.assertEqual(bench.summarize(cfg, dev, frames)['issues'], [])
        for changes, issue in [
                (dict(active=0), 'control_mismatch'),
                (dict(batch=2, bursts=8), 'control_mismatch'),
                (dict(group=2), 'control_mismatch'),
                (dict(bursts=3), 'burst_count')]:
            with self.subTest(changes=changes):
                self.assertIn(issue, bench.summarize(cfg, dict(dev, **changes), frames)['issues'])

        cfg7 = run_config('B8', '--seconds', '4', '--fps', '4',
                          '--camera-off', 'retain', '--pipeline')
        frames7 = bench.Frames('', 1)
        frames7.count, frames7.total = 16, 16000
        dev7 = dict(mode=8, id=1, revision=7, captured=16, sent=16, payload_bytes=16000,
                    jpeg_bytes=16000, work=0, payload=0, depth=4, gate=0, pm=0,
                    errors=0, missed=0, failure='')
        self.assertEqual(bench.summarize(cfg7, dev7, frames7)['issues'], [])

        cfg8 = run_config('B8', '--seconds', '4', '--fps', '4', '--camera-off', 'retain')
        dev8 = dict(mode=8, id=1, revision=8, captured=16, sent=16, payload_bytes=16000,
                    jpeg_bytes=16000, active=0, batch=1, group=1, bursts=99,
                    work=0, payload=0, depth=4, gate=0, pm=0,
                    errors=0, missed=0, failure='')
        self.assertNotIn('burst_count', bench.summarize(cfg8, dev8, frames7)['issues'])

    def test_flow_partial_batch_and_empty(self):
        cfg = run_config('B8', '--seconds', '4', '--fps', '4', '--size', '128x128',
                         '--payload', 'flow', '--camera-off', 'retain', '--wifi-sleep',
                         '--pipeline', '--wifi-active-ms', '8', '--batch-frames', '4')
        frames = bench.Frames('', 1, payload=2)
        frames.count, frames.total = 15, 15 * 512
        dev = dict(mode=8, id=1, revision=8, captured=16, sent=15,
                   payload_bytes=15 * 512, jpeg_bytes=15 * 512, active=8, batch=4, group=1,
                   bursts=4, rssi_start=-48, rssi_end=-52, reject_code=0, flows=15,
                   valid_vectors=0, work=0, payload=2, depth=4, gate=0, pm=0, pipe=1,
                   errors=0, missed=0, failure='')
        self.assertEqual(bench.summarize(cfg, dev, frames)['issues'], [])
        dev['bursts'] = 3
        self.assertIn('burst_count', bench.summarize(cfg, dev, frames)['issues'])
        dev.update(sent=0, bursts=0, flows=0, payload_bytes=0, jpeg_bytes=0)
        issues = bench.summarize(cfg, dev, bench.Frames('', 1))['issues']
        self.assertNotIn('burst_count', issues)

    def test_grouped_flow_flushes_first_and_last_partial(self):
        cfg, dev, frames = self.batch_case()
        cfg.update(seconds=5, period=1000, payload=2, vga=2)
        frames.count, frames.total = 4, 2048
        dev.update(captured=5, sent=4, payload=2, flows=4, valid_vectors=0,
                   payload_bytes=2048, bursts=2)
        self.assertEqual(bench.summarize(cfg, dev, frames)['issues'], [])
        dev['bursts'] = 1
        self.assertIn('burst_count', bench.summarize(cfg, dev, frames)['issues'])

    def test_report_csv_keeps_new_fields(self):
        cfg, dev, frames = self.batch_case()
        row = bench.summarize(cfg, dev, frames)
        row.update(time='2026-12-16T12:00:00+08:00', start_epoch_s=1,
                   power=dict(voltage_v=5, mean_current_a=.01, peak_current_a=.02, energy_j=3))
        result = metrics(row, None, None)
        self.assertEqual((result['active'], result['batch'], result['group'], result['bursts'],
                          result['rssi_start'], result['rssi_end'], result['reject_code']),
                         (8, 4, 4, 4, -48, -52, -1))
        with tempfile.TemporaryDirectory() as tmp:
            log, output = Path(tmp) / 'run.jsonl', Path(tmp) / 'run.csv'
            log.write_text(json.dumps(row) + '\n')
            proc = subprocess.run([sys.executable, '-m', 'power_benchmark.report', str(log),
                                   '--output', str(output)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with output.open(encoding='utf-8-sig', newline='') as file:
                saved = list(csv.DictReader(file))
        self.assertEqual(len(saved), 1)
        self.assertEqual(
            (saved[0]['active'], saved[0]['batch'], saved[0]['group'], saved[0]['bursts'],
             saved[0]['rssi_start'], saved[0]['rssi_end'], saved[0]['reject_code']),
            ('8', '4', '4', '4', '-48', '-52', '-1'),
        )


def compare_row(**overrides):
    values = {
        'case': '1', 'mode': 'B8', 'link': 'WiFi', 'camera_off': 'retain', 'size': 'VGA',
        'quality': '10', 'seconds': '60', 'mic': '0', 'target_send_fps': '1',
        'budget_kbps': '0', 'received': '60', 'jpeg_bytes_mean': '15000', 'full_mW': '300',
        'issues': '', 'voltage_V': '5.0', 'active': '0', 'batch': '1', 'group': '1',
    }
    values.update({key: '' if value is None else str(value) for key, value in overrides.items()})
    return values


def write_compare(directory, rows):
    path = Path(directory) / 'report.csv'
    fields = list(dict.fromkeys(key for item in rows for key in item))
    with path.open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return path


class RevisionEightCompare(unittest.TestCase):
    def test_groups_batch_group_and_shows_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_compare(tmp, [
                compare_row(case=1, full_mW=300),
                compare_row(case=2, full_mW=250, batch=4, group=1, active=8),
                compare_row(case=3, full_mW=200, batch=4, group=4, active=50),
                compare_row(case=4, full_mW=320),
                compare_row(case=5, full_mW=220, batch=4, group=1, active=25),
            ])
            output = compare.render(compare.select_groups(compare.load_candidates(path)))
        self.assertEqual(len([line for line in output.splitlines() if line.startswith('VGA')]), 3)
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+1\s+60/60\s+15\.00\s+'
                         r'300\.00\s+300\.00\s+-.*active=0 batch=1 group=1')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+5\s+60/60\s+15\.00\s+'
                         r'220\.00\s+220\.00\s+-.*active=25 batch=4 group=1')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+3\s+60/60\s+15\.00\s+'
                         r'200\.00\s+200\.00\s+-.*active=50 batch=4 group=4')
        self.assertNotRegex(output, r'OK\s+2\s+60/60')

    def test_old_rows_default_batch_group_and_active(self):
        row = compare_row()
        for key in ('active', 'batch', 'group'):
            row.pop(key)
        with tempfile.TemporaryDirectory() as tmp:
            path = write_compare(tmp, [row])
            output = compare.render(compare.select_groups(compare.load_candidates(path)))
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+1\s+60/60\s+15\.00\s+'
                         r'300\.00\s+300\.00\s+-.*active=0 batch=1 group=1')


class FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class RevisionEightCapabilities(unittest.IsolatedAsyncioTestCase):
    async def run_main(self, status, configs):
        calls = []

        async def fake_request(client, host, path, payload=None):
            if path == 'status':
                return status
            raise AssertionError(path)

        async def fake_measure(client, args, cfg):
            calls.append(cfg)
            return {'issues': []}

        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(action='run', host='127.0.0.1', start_case=1,
                                      end_case=None, output=str(Path(tmp) / 'out.jsonl'),
                                      keep_going=True)
            with mock.patch.object(bench.aiohttp, 'ClientSession', FakeSession), \
                    mock.patch.object(bench, 'secret', return_value='token'), \
                    mock.patch.object(bench, 'request', fake_request), \
                    mock.patch.object(bench, 'measure', fake_measure):
                with redirect_stdout(io.StringIO()):
                    await bench.main(args, configs)
        return calls

    def base_config(self, **changes):
        cfg = dict(mode=8, off=3, vga=1, listen=0, xclk=20, pll=1, gap=4, interval=0,
                   ps=1, pipe=1, phy=0, pull=0, work=0, payload=0, gate=0, pm=0,
                   depth=4, active=0, batch=1, group=1)
        cfg.update(changes)
        return cfg

    async def test_revision_and_active_capability(self):
        status7 = dict(protocol=1, ota=False, revision=7, pm_available=True,
                       active_available=False)
        for changes in ({'active': 8}, {'batch': 4}, {'batch': 4, 'group': 4}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(RuntimeError, 'revision 8'):
                    await self.run_main(status7, [self.base_config(**changes)])

        status8_no_active = dict(protocol=1, ota=False, revision=8, pm_available=True,
                                 active_available=False)
        with self.assertRaisesRegex(RuntimeError, 'active_available'):
            await self.run_main(status8_no_active, [self.base_config(active=8)])

        status8_no_pm = dict(status8_no_active, pm_available=False, active_available=True)
        with self.assertRaisesRegex(RuntimeError, 'PM'):
            await self.run_main(status8_no_pm, [self.base_config(active=8)])

        cfg = self.base_config(active=8)
        calls = await self.run_main(dict(status8_no_pm, pm_available=True), [cfg])
        self.assertEqual(calls, [cfg])
        cfg_old = self.base_config()
        calls = await self.run_main(status7, [cfg_old])
        self.assertEqual(calls, [cfg_old])


if __name__ == '__main__':
    unittest.main()
