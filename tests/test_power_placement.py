from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from power_benchmark import placement


def plan(name):
    return json.loads(subprocess.check_output(
        [sys.executable, '-m', 'power_benchmark', 'sweep', name, '--dry-run']))


class PlacementTests(unittest.TestCase):
    def test_matched_controls(self):
        rows = plan('placement')
        sleep = plan('sleep')
        self.assertEqual(len(rows), 13)
        self.assertEqual(rows[0], rows[-1])
        for i, standard in enumerate((sleep[9], sleep[3])):
            self.assertEqual(rows[8+i], standard)
            self.assertEqual(rows[i], dict(standard, tx=44))
            self.assertEqual(rows[2+i], dict(rows[i], active=8))
            self.assertEqual(rows[4+i], dict(rows[2+i], ps=2, listen=5))
            self.assertEqual(rows[6+i], dict(rows[2+i], batch=2))
            self.assertEqual(rows[10+i], dict(rows[2+i], pm=0))

    def test_scaling_plan_order_and_reference(self):
        reference = plan('placement')[4]
        rows = plan('scaling')
        self.assertEqual(len(rows), 30)
        self.assertEqual({row['seconds'] for row in rows}, {60})
        self.assertEqual(rows[0], reference)
        self.assertEqual(rows[-1], reference)
        self.assertEqual(
            tuple(reference[key] for key in (
                'mode', 'period', 'ps', 'listen', 'active', 'tx', 'gate', 'pm', 'vga',
                'quality', 'depth', 'batch', 'group', 'work', 'pipe', 'pull', 'cpu', 'idle')),
            (8, 250, 2, 5, 8, 44, 1, 1, 3, 10, 4, 1, 1, 0, 1, 1, 240, 80))

        expected = [(8, 250, 10, 0), (15, 1_000_000, 10, 0), (8, 1_000_000, 10, 2)]
        for period in (1000, 250, 2000, 500, 200, 125):
            expected += [(15, period, 10, 0), (8, period, 10, 2), (8, period, 10, 0)]
        for quality in (25, 6):
            for period in (250, 1000):
                expected += [(8, period, quality, 2), (8, period, quality, 0)]
        expected.append((8, 250, 10, 0))
        actual = [(row['mode'], row['period'], row['quality'], row['work']) for row in rows]
        self.assertEqual(actual, expected)

        for row in rows:
            if row['mode'] == 15:
                self.assertEqual(row, dict(reference, mode=15, period=row['period'],
                                           ps=0, active=0, listen=0, pipe=0, pull=0))
            else:
                self.assertEqual(row, dict(reference, period=row['period'],
                                           quality=row['quality'], work=row['work']))

    def test_linkscale_plan_order_and_reference(self):
        reference = plan('placement')[4]
        rows = plan('linkscale')
        self.assertEqual(len(rows), 6)
        self.assertEqual({row['seconds'] for row in rows}, {60})
        self.assertEqual(rows[0], reference)
        self.assertEqual(rows[-1], reference)
        expected = [(8, 250, 10, 0), (8, 250, 10, 2), (8, 250, 25, 0),
                    (8, 250, 6, 0), (8, 1000, 10, 0), (8, 250, 10, 0)]
        actual = [(row['mode'], row['period'], row['quality'], row['work']) for row in rows]
        self.assertEqual(actual, expected)
        for row in rows:
            self.assertEqual(row, dict(reference, period=row['period'],
                                       quality=row['quality'], work=row['work']))

    def test_batch_only_changes_upload_grouping_within_rate(self):
        reference = plan('placement')[4]
        rows = plan('batch')
        self.assertEqual(len(rows), 18)
        for fps, start, sizes in [(4, 0, [1, 2, 4, 4, 2, 1]),
                                  (8, 6, [1, 2, 4, 8, 8, 4, 2, 1]),
                                  (1, 14, [1, 2, 2, 1])]:
            for i, batch in enumerate(sizes, start):
                self.assertEqual(rows[i], dict(reference, period=1000 // fps,
                                               depth=8 if fps == 8 else 4, batch=batch))
                self.assertEqual(rows[i]['seconds'] * fps % batch, 0)

    def test_position_prompt(self):
        for answers, extra, expected in [
                (['r', ''], [], [('check-01', 1, 1), ('check-02', 1, 1), ('formal', 1, 13)]),
                (['q'], [], [('check-01', 1, 1)]),
                ([], ['--start-case', '6'], [('formal', 6, 13)])]:
            with patch.object(placement, 'run_cases') as run, patch('builtins.input', side_effect=answers), \
                    patch.object(sys, 'argv', ['placement', *extra]), redirect_stdout(io.StringIO()):
                placement.cli()
            self.assertEqual([(c.args[1].name, *c.args[2:4]) for c in run.call_args_list], expected)

    def test_bletx_position_and_formal_use_same_link(self):
        with patch.object(placement, 'run_cases') as run, \
                patch('builtins.input', side_effect=['r', '']), \
                patch.object(sys, 'argv', ['placement', '--suite', 'bletx']), \
                redirect_stdout(io.StringIO()):
            placement.cli()
        self.assertEqual([(c.args[1].name, *c.args[2:4]) for c in run.call_args_list],
                         [('check-01', 1, 1), ('check-02', 1, 1), ('formal', 1, 12)])
        rows = run.call_args.args[4]
        self.assertEqual(rows, [dict(cfg, latency=15) for cfg in plan('bletx')])
        self.assertEqual(placement.expected_received(rows[0]), 240)
        self.assertIn('15 ms / latency 15', placement.describe(rows[0]))
        self.assertIn('-12 dBm', placement.describe(rows[9]))
        self.assertIn('大缓冲块', placement.describe(rows[11]))
        self.assertIn('发送时允许省电', placement.describe(rows[11]))
        failed = dict(device={'interval_units': 12}, jpeg_bytes_mean=None,
                      max_gap_ms=None, issues=['ble_lost'])
        self.assertIn('异常 ble_lost', placement.case_summary(rows[0], failed))

    def test_ble_wake_and_candidate_forwarding(self):
        for name, options in [('blewake', []), ('bleverify', ['--ble-no-assess', '--ble-release-cpu',
                    '--ble-interval-ms', '30', '--ble-latency', '7', '--ble-central', 'hci'])]:
            with patch.object(placement, 'run_cases') as run, patch('builtins.input', return_value=''), \
                    patch.object(sys, 'argv', ['placement', '--suite', name, '--end-case', '4', *options]), \
                    redirect_stdout(io.StringIO()):
                placement.cli()
            check, formal = run.call_args_list
            self.assertEqual(check.args[2:4], (1, 1))
            self.assertEqual(formal.args[2:4], (1, 4))
            self.assertEqual(check.args[4], formal.args[4])
            rows = formal.args[4]
            self.assertIn('关闭本地信道评估', placement.describe(rows[1]))
            if name == 'bleverify':
                self.assertEqual((rows[1]['interval'], rows[1]['latency'], rows[1]['brel']), (30, 7, 1))
                self.assertIn('hci', formal.args[0].command)
            else:
                self.assertIn('8192 B', placement.describe(rows[0]))

    def test_suite_cli_hints_and_directories(self):
        reference = plan('placement')[4]
        for extra, suite, count, hint in [
                ([], 'placement', 13, '205 mW'),
                (['--suite', 'scaling'], 'scaling', 30, '129 mW'),
                (['--suite', 'linkscale'], 'linkscale', 6, '129 mW'),
                (['--suite', 'batch'], 'batch', 18, '129–131 mW')]:
            with self.subTest(suite=suite):
                with patch.object(placement, 'run_cases') as run, \
                        patch('builtins.input', side_effect=['']), \
                        patch.object(sys, 'argv', ['placement', *extra]), \
                        redirect_stdout(io.StringIO()) as out:
                    placement.cli()
                self.assertIn(hint, out.getvalue())
                calls = run.call_args_list
                self.assertEqual([(c.args[1].name, *c.args[2:4]) for c in calls],
                                 [('check-01', 1, 1), ('formal', 1, count)])
                self.assertRegex(calls[0].args[1].parent.name,
                                 rf'^{suite}-\d{{8}}-\d{{6}}$')
                plan_arg = calls[-1].args[4]
                self.assertEqual(len(plan_arg), count)
                self.assertEqual({cfg['seconds'] for cfg in plan_arg}, {60})
                if suite != 'placement':
                    self.assertEqual(plan_arg[0], reference)

        with patch.object(placement, 'run_cases') as run, \
                patch.object(sys, 'argv', ['placement', '--suite', 'scaling',
                                           '--start-case', '6']), \
                redirect_stdout(io.StringIO()):
            placement.cli()
        call = run.call_args
        self.assertEqual((call.args[1].name, *call.args[2:4]), ('formal', 6, 30))
        self.assertRegex(call.args[1].parent.name, r'^scaling-\d{8}-\d{6}$')

    def test_describe_and_case_summary(self):
        scaling = plan('scaling')
        linkscale = plan('linkscale')
        reference, offline, connected = scaling[:3]
        reference_text = placement.describe(reference)
        for token in ('B8 full', '4 fps', '384x384', 'Q10', '11 dBm', 'MAX', '8 ms',
                      '监听5', '管线/队列4', '1 张/批', '1 张/组', 'gate开', '轻睡开'):
            self.assertIn(token, reference_text)

        offline_text = placement.describe(offline)
        self.assertIn('B15 full（离线）', offline_text)
        self.assertIn('Q10', offline_text)
        self.assertIn('WiFi 关', offline_text)
        self.assertIn('无active/listen', offline_text)
        self.assertIn('无管线', offline_text)
        self.assertNotIn('MAX', offline_text)

        connected_text = placement.describe(connected)
        self.assertIn('B8 connected（拍不传）', connected_text)
        self.assertIn('Q10', connected_text)
        self.assertIn('MAX 8 ms 监听5', connected_text)
        self.assertIn('Q25', placement.describe(linkscale[2]))
        self.assertIn('Q6', placement.describe(linkscale[3]))

        row = {'device': {'captured': 1, 'sleep_us': 30_000_000}, 'received': 0, 'issues': []}
        self.assertEqual(placement.case_summary(offline, row),
                         '拍摄 1 张（离线），轻睡 50.0%，异常 无')
        self.assertEqual(placement.case_summary(connected, row),
                         '拍摄 1 张（拍不传），轻睡 50.0%，异常 无')
        full = {'device': {'sleep_us': 30_000_000}, 'received': 240,
                'max_gap_ms': 1300, 'issues': []}
        self.assertEqual(placement.case_summary(reference, full),
                         '实收 240/240，轻睡 50.0%，最大收包间隔 1300 ms，异常 无')

    def test_offline_and_connected_skip_link_summary(self):
        class FakeProcess:
            def __init__(self, command, row):
                self.command, self.row = command, row
                self.stdout = ()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self):
                out = Path(self.command[self.command.index('--output') + 1])
                out.write_text(json.dumps(self.row) + '\n')
                return 0

        scaling = plan('scaling')
        args = SimpleNamespace(interface='wlan0', mac='00:00:00:00:00:00', command=['bench'])
        cases = [
            (plan('bletx')[0], '实收 240/240', False,
             {'device': {'interval_units': 12, 'captured': 240, 'active_ms': 8676,
                         'ble_rssi_start': -46, 'ble_rssi_end': -44},
              'received': 240, 'jpeg_bytes_mean': 7334, 'max_gap_ms': 288}),
            (scaling[1], '拍摄 1 张（离线）', False,
             {'device': {'captured': 1, 'sleep_us': 30_000_000}, 'received': 0, 'issues': []}),
            (scaling[2], '拍摄 1 张（拍不传）', False,
             {'device': {'captured': 1, 'sleep_us': 30_000_000}, 'received': 0, 'issues': []}),
            (scaling[0], '实收 240/240', True,
             {'device': {'sleep_us': 30_000_000}, 'received': 240,
              'max_gap_ms': 1300, 'issues': []}),
        ]
        for cfg, expected, upload, row in cases:
            with self.subTest(mode=cfg['mode'], work=cfg['work']), TemporaryDirectory() as temp:
                with patch.object(placement, 'record', return_value=None) as monitor, \
                        patch.object(placement.subprocess, 'Popen',
                                     side_effect=lambda command, **kwargs: FakeProcess(command, row)), \
                        patch.object(placement, 'link_summary', return_value='LINK OK') as link, \
                        redirect_stdout(io.StringIO()) as out:
                    placement.run_cases(args, Path(temp)/'run', 1, 1, [cfg])
                text = out.getvalue()
                self.assertIn(expected, text)
                if cfg['mode'] == 10:
                    monitor.assert_not_called()
                    link.assert_not_called()
                    self.assertIn('-46 → -44 dBm', text)
                    self.assertIn('7.33 kB/张', text)
                    self.assertIn('36.1 ms/张', text)
                    continue
                if upload:
                    self.assertEqual(link.call_count, 1)
                    self.assertIn('LINK OK', text)
                else:
                    self.assertEqual(link.call_count, 0)
                    self.assertNotIn('实收', text)
                    self.assertNotIn('未采到热点接收速率', text)

    def test_monitor_handles_reassociation_and_ignores_idle(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)/'ap.csv'
            path.write_text('time,rx_bytes,rx_Mbps,rx_signal_dBm\n'
                            '2026-01-01T00:00:00Z,0,1,-20\n'
                            '2026-01-01T00:00:01Z,1200,65,-30\n'
                            '2026-01-01T00:00:02Z,1250,1,-25\n'
                            '2026-01-01T00:00:03Z,,,\n'
                            '2026-01-01T00:00:04Z,3000,6,-25\n'
                            '2026-01-01T00:00:05Z,4500,13,-40\n')
            row = {'start_epoch_s': 1767225600, 'config': {'seconds': 5}}
            self.assertIn('65 Mbps', placement.link_summary(path, row))
