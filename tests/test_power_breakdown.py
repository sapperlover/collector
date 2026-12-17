import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from power_benchmark import breakdown


FIELDS = [
    'suite', 'case', 'payload', 'work', 'mode', 'revision', 'voltage_V',
    'seconds', 'full_mW', 'issues', 'mic', 'quality', 'size', 'cpu_MHz',
    'idle_MHz', 'camera_off', 'target_capture_fps',
]


def make_row(p, mw, **overrides):
    if p <= 1:
        mode = 'B1'
        work = 'full'
        cpu = 80 if p == 0 else 240
        idle = cpu
        camera_off = 'standby'
        size = 'QVGA'
        fps = ''
    elif p <= 4:
        mode = ('B15', 'B8', 'B10')[p - 2]
        work = 'standby'
        cpu = 80
        idle = 80
        camera_off = 'retain'
        size = '384X384'
        fps = ''
    else:
        fps = 1 if p % 2 else 4
        cpu = 240
        idle = 80
        camera_off = 'retain'
        size = '384X384'
        if p <= 6:
            mode, work = 'B15', 'full'
        elif p <= 10:
            mode, work = ('B8' if p <= 8 else 'B10'), 'connected'
        else:
            mode, work = ('B8' if p <= 12 else 'B10'), 'full'
    values = {
        'suite': 'breakdown',
        'case': p + 1,
        'payload': 'jpeg',
        'work': work,
        'mode': mode,
        'revision': 7,
        'voltage_V': 5.0,
        'seconds': 60,
        'full_mW': mw,
        'issues': '',
        'mic': 0,
        'quality': 10,
        'size': size,
        'cpu_MHz': cpu,
        'idle_MHz': idle,
        'camera_off': camera_off,
        'target_capture_fps': fps,
    }
    values.update(overrides)
    return {key: '' if value is None else str(value) for key, value in values.items()}


def write_report(directory, rows, name='report.csv'):
    path = Path(directory) / name
    with path.open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return path


BASE_VALUES = [100, 130, 120, 140, 135, 180, 260, 200, 300, 230, 350, 250, 400, 330, 500]


class PowerBreakdownTests(unittest.TestCase):
    def test_full_breakdown_percentages_aux_and_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = write_report(tmp, [make_row(p, mw) for p, mw in enumerate(BASE_VALUES)])
            output = Path(tmp) / 'breakdown.csv'
            result = subprocess.run(
                [sys.executable, '-m', 'power_benchmark.breakdown', str(report),
                 '--output', str(output)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with output.open(encoding='utf-8-sig', newline='') as file:
                saved = list(csv.DictReader(file))

        self.assertRegex(result.stdout, r'WiFi 1fps\s+100\.00 \(40\.00%\)\s+20\.00 \(8\.00%\)\s+'
                         r'60\.00 \(24\.00%\)\s+20\.00 \(8\.00%\)\s+50\.00 \(20\.00%\)\s+250\.00')
        self.assertRegex(result.stdout, r'WiFi 4fps\s+100\.00 \(25\.00%\)\s+20\.00 \(5\.00%\)\s+'
                         r'140\.00 \(35\.00%\)\s+40\.00 \(10\.00%\)\s+100\.00 \(25\.00%\)\s+400\.00')
        self.assertRegex(result.stdout, r'BLE 1fps\s+100\.00 \(30\.30%\)\s+20\.00 \(6\.06%\)\s+'
                         r'60\.00 \(18\.18%\)\s+50\.00 \(15\.15%\)\s+100\.00 \(30\.30%\)\s+330\.00')
        self.assertRegex(result.stdout, r'BLE 4fps\s+100\.00 \(20\.00%\)\s+20\.00 \(4\.00%\)\s+'
                         r'140\.00 \(28\.00%\)\s+90\.00 \(18\.00%\)\s+150\.00 \(30\.00%\)\s+500\.00')
        self.assertIn('P1-P0 CPU240-80: 30.00 mW', result.stdout)
        self.assertIn('P3-P2 WiFi待机连接: 20.00 mW', result.stdout)
        self.assertIn('P4-P2 BLE待机连接: 15.00 mW', result.stdout)

        self.assertEqual([row['scenario'] for row in saved],
                         ['WiFi 1fps', 'WiFi 4fps', 'BLE 1fps', 'BLE 4fps'])
        expected = [
            (100, 40, 20, 8, 60, 24, 20, 8, 50, 20, 250),
            (100, 25, 20, 5, 140, 35, 40, 10, 100, 25, 400),
            (100, 30.303, 20, 6.061, 60, 18.182, 50, 15.152, 100, 30.303, 330),
            (100, 20, 20, 4, 140, 28, 90, 18, 150, 30, 500),
        ]
        for saved_row, numbers in zip(saved, expected):
            actual = (saved_row['base_mW'], saved_row['base_pct'],
                      saved_row['standby_mW'], saved_row['standby_pct'],
                      saved_row['capture_mW'], saved_row['capture_pct'],
                      saved_row['connection_mW'], saved_row['connection_pct'],
                      saved_row['transmission_mW'], saved_row['transmission_pct'],
                      saved_row['full_mW'])
            for actual_value, expected_value in zip(actual, numbers):
                self.assertAlmostEqual(float(actual_value), expected_value, places=2)
            self.assertEqual(saved_row['notes'], '')

    def test_missing_failed_and_aux_rows_hide_affected_numbers(self):
        rows = [make_row(p, mw) for p, mw in enumerate(BASE_VALUES) if p != 5]
        for row in rows:
            if row['case'] == '8':
                row['issues'] = 'transfer_mismatch'
            elif row['case'] == '5':
                row['issues'] = 'close_ack_timeout'
        with tempfile.TemporaryDirectory() as tmp:
            report = write_report(tmp, rows)
            loaded, problems = breakdown.load_report(report)
        result = breakdown.compute(loaded, problems)
        groups = {group['name']: group['cells'] for group in result['groups']}

        wifi1 = groups['WiFi 1fps']
        self.assertEqual((wifi1['base']['mW'], wifi1['standby']['mW']), (100, 20))
        self.assertIsNone(wifi1['capture']['mW'])
        self.assertIsNone(wifi1['connection']['mW'])
        self.assertIsNone(wifi1['transmission']['mW'])
        self.assertEqual(wifi1['full']['mW'], 250)
        self.assertIsNone(wifi1['capture']['pct'])

        ble1 = groups['BLE 1fps']
        self.assertIsNone(ble1['capture']['mW'])
        self.assertIsNone(ble1['connection']['mW'])
        self.assertEqual(ble1['transmission']['mW'], 100)
        self.assertEqual(ble1['full']['mW'], 330)
        self.assertEqual(groups['WiFi 4fps']['capture']['mW'], 140)

        aux = {item['name']: item['mW'] for item in result['auxiliary']}
        self.assertEqual(aux['P1-P0 CPU240-80'], 30)
        self.assertEqual(aux['P3-P2 WiFi待机连接'], 20)
        self.assertIsNone(aux['P4-P2 BLE待机连接'])

        output = breakdown.render(result)
        self.assertRegex(output, r'WiFi 1fps\s+100\.00 \(40\.00%\)\s+20\.00 \(8\.00%\)\s+-\s+-\s+-\s+250\.00\s+不完整')
        self.assertIn('P4-P2 BLE待机连接: -', output)
        self.assertIn('缺少: P5', output)
        self.assertIn('issues=transfer_mismatch', output)
        self.assertIn('issues=close_ack_timeout', output)
        self.assertNotIn('15.00', output)

    def test_metadata_mix_duplicate_case_and_wrong_mode_are_not_combined(self):
        rows = []
        for p, mw in enumerate(BASE_VALUES):
            overrides = {}
            if p == 5:
                overrides['revision'] = 8
            elif p == 3:
                overrides['voltage_V'] = 3.3
            elif p == 14:
                overrides['seconds'] = 30
            elif p == 13:
                overrides['mode'] = 'B8'
            rows.append(make_row(p, mw, **overrides))
        rows.append(make_row(8, 999, case=9))
        with tempfile.TemporaryDirectory() as tmp:
            report = write_report(tmp, rows)
            loaded, problems = breakdown.load_report(report)
        result = breakdown.compute(loaded, problems)
        groups = {group['name']: group['cells'] for group in result['groups']}

        self.assertIsNone(groups['WiFi 1fps']['capture']['mW'])
        self.assertIsNone(groups['WiFi 1fps']['connection']['mW'])
        self.assertEqual(groups['WiFi 1fps']['transmission']['mW'], 50)
        self.assertEqual(groups['WiFi 4fps']['capture']['mW'], 140)
        self.assertIsNone(groups['WiFi 4fps']['connection']['mW'])
        self.assertIsNone(groups['WiFi 4fps']['transmission']['mW'])
        self.assertIsNone(groups['BLE 1fps']['transmission']['mW'])
        self.assertIsNone(groups['BLE 1fps']['full']['mW'])
        self.assertIsNone(groups['BLE 1fps']['base']['pct'])
        self.assertEqual(groups['BLE 4fps']['connection']['mW'], 90)
        self.assertIsNone(groups['BLE 4fps']['connection']['pct'])
        self.assertIsNone(groups['BLE 4fps']['transmission']['mW'])
        self.assertEqual(groups['BLE 4fps']['full']['mW'], 500)

        aux = {item['name']: item['mW'] for item in result['auxiliary']}
        self.assertEqual(aux['P1-P0 CPU240-80'], 30)
        self.assertIsNone(aux['P3-P2 WiFi待机连接'])
        self.assertEqual(aux['P4-P2 BLE待机连接'], 15)

        output = breakdown.render(result)
        self.assertNotIn('999', output)
        self.assertNotIn('330.00', output)
        for message in ('重复 case', 'mode 应为 B10', '版本不同', '电压不同', '时长不同'):
            self.assertIn(message, output)

    def test_negative_differences_are_preserved_and_flagged(self):
        values = [120, 110, 115, 140, 135, 180, 230, 210, 270, 240, 320, 200, 340, 300, 400]
        with tempfile.TemporaryDirectory() as tmp:
            report = write_report(tmp, [make_row(p, mw) for p, mw in enumerate(values)])
            output = Path(tmp) / 'breakdown.csv'
            result = subprocess.run(
                [sys.executable, '-m', 'power_benchmark.breakdown', str(report),
                 '--output', str(output)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with output.open(encoding='utf-8-sig', newline='') as file:
                saved = list(csv.DictReader(file))

        self.assertIn('-5.00 (-2.50%) 负差', result.stdout)
        self.assertIn('-10.00 (-5.00%) 负差', result.stdout)
        self.assertIn('P1-P0 CPU240-80: -10.00 mW (负差)', result.stdout)
        self.assertEqual(float(saved[0]['standby_mW']), -5)
        self.assertEqual(float(saved[0]['standby_pct']), -2.5)
        self.assertEqual(float(saved[0]['transmission_mW']), -10)
        self.assertIn('负差', saved[0]['notes'])


if __name__ == '__main__':
    unittest.main()
