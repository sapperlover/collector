import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from power_benchmark import compare


BASE_FIELDS = [
    'case', 'mode', 'link', 'camera_off', 'size', 'quality', 'seconds', 'mic',
    'target_send_fps', 'budget_kbps', 'received', 'jpeg_bytes_mean', 'full_mW',
    'issues', 'voltage_V',
]


def row(**overrides):
    values = {
        'case': '1',
        'mode': 'B8',
        'link': 'WiFi',
        'camera_off': 'retain',
        'size': 'VGA',
        'quality': '10',
        'seconds': '60',
        'mic': '0',
        'target_send_fps': '1',
        'budget_kbps': '0',
        'received': '60',
        'jpeg_bytes_mean': '15000',
        'full_mW': '300',
        'issues': '',
        'voltage_V': '5.0',
    }
    values.update({key: '' if value is None else str(value) for key, value in overrides.items()})
    return values


def write_report(directory, rows):
    path = Path(directory) / 'report.csv'
    fieldnames = list(dict.fromkeys(key for item in rows for key in item))
    with path.open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


class PowerCompareTests(unittest.TestCase):
    def test_groups_select_lowest_qualified_or_highest_received_unmet(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_report(tmp, [
                row(case=1, full_mW=300),
                row(case=2, full_mW=250, jpeg_bytes_mean=14000),
                row(case=3, received=59, full_mW=100, jpeg_bytes_mean=13000),
                row(case=4, target_send_fps=4, received=233, full_mW=500,
                    jpeg_bytes_mean=17000,
                    issues='device_errors_or_missed_periods|below_send_target'),
                row(case=5, target_send_fps=4, received=217, full_mW=400,
                    jpeg_bytes_mean=16000,
                    issues='device_errors_or_missed_periods|below_send_target'),
                row(case=6, mode='B10', link='BLE', target_send_fps=4, received=232,
                    full_mW=800, jpeg_bytes_mean=18000,
                    issues='transfer_at_deadline|below_send_target'),
                row(case=7, mode='B10', link='BLE', full_mW=350),
                row(case=8, mode='B7', full_mW=50),
                row(case=9, camera_off='standby', full_mW=50),
                row(case=10, budget_kbps=64, full_mW=50),
                row(case=11, full_mW=None),
                row(case=12, size='QVGA', issues='missing_result', full_mW=50),
                row(case=13, size='QVGA', received=0, full_mW=50),
                row(case=14, size='QVGA', full_mW=0),
                row(case=15, size='QVGA', issues='TimeoutError: timeout', full_mW=50),
            ])
            output = compare.render(compare.select_groups(compare.load_candidates(path)))

        self.assertIn('recv/target', output)
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+2\s+60/60\s+14\.00\s+250\.00\s+250\.00\s+-')
        self.assertRegex(output, r'VGA\s+1\s+BLE\s+10\s+5\.0\s+0\s+OK\s+7\s+60/60\s+15\.00\s+350\.00\s+350\.00\s+-')
        self.assertRegex(output, r'VGA\s+4\s+WiFi\s+10\s+5\.0\s+0\s+UNMET\s+4\s+233/240\s+17\.00\s+500\.00\s+128\.76\s+device_errors_or_missed_periods\|below_send_target')
        self.assertRegex(output, r'VGA\s+4\s+BLE\s+10\s+5\.0\s+0\s+UNMET\s+6\s+232/240\s+18\.00\s+800\.00\s+206\.90\s+transfer_at_deadline\|below_send_target')
        self.assertNotIn('59/60', output)
        self.assertNotIn('217/240', output)
        self.assertNotIn('QVGA', output)
        self.assertIn('未达标', output)

    def test_supply_voltage_and_mic_are_not_mixed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_report(tmp, [
                row(case=1, voltage_V='5.0', mic=0, full_mW=300),
                row(case=2, voltage_V='3.3', mic=0, full_mW=200),
                row(case=3, voltage_V='5.0', mic=1, full_mW=100),
                row(case=4, voltage_V='3.3', mic=1, full_mW=150),
            ])
            output = compare.render(compare.select_groups(compare.load_candidates(path)))

        groups = [line for line in output.splitlines() if line.startswith('VGA')]
        self.assertEqual(len(groups), 4)
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+1\s')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+3\.3\s+0\s+OK\s+2\s')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+1\s+OK\s+3\s')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+3\.3\s+1\s+OK\s+4\s')
        self.assertNotRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+3\s')

    def test_future_pipe_late_frames_and_ble_phy_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_report(tmp, [
                row(case=1, mode='B10', link='BLE', pipe=1, late_frames=0,
                    ble_phy=2, tx_phy=2, full_mW=300),
                row(case=2, mode='B10', link='BLE', pipe=1, late_frames=1,
                    ble_phy=2, tx_phy=2, full_mW=200),
                row(case=3, mode='B10', link='BLE', pipe=0, late_frames=0,
                    ble_phy=2, tx_phy=1, full_mW=150),
                row(case=4, mode='B8', link='WiFi', pipe=1, late_frames=0,
                    ble_phy=0, full_mW=400),
                row(case=5, mode='B10', link='BLE', size='QVGA', pipe=0,
                    late_frames=2, ble_phy=2, tx_phy=2, full_mW=180),
                row(case=6, mode='B10', link='BLE', size='QVGA', pipe=0,
                    late_frames=0, ble_phy=0, received=59, full_mW=150),
                row(case=7, mode='B10', link='BLE', size='128X128', pipe=0,
                    late_frames=0, ble_phy=0, full_mW=120),
            ])
            output = compare.render(compare.select_groups(compare.load_candidates(path)))

        self.assertRegex(output, r'VGA\s+1\s+BLE\s+10\s+5\.0\s+0\s+OK\s+1\s+60/60\s+15\.00\s+300\.00\s+300\.00\s+-')
        self.assertRegex(output, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+4\s+60/60\s')
        # Two late arrivals leave only 58 on time in case 5, fewer than case 6.
        self.assertRegex(output, r'QVGA\s+1\s+BLE\s+10\s+5\.0\s+0\s+UNMET\s+6\s+59/60\s+15\.00\s+150\.00\s+152\.54\s+below_send_target')
        self.assertRegex(output, r'128X128\s+1\s+BLE\s+10\s+5\.0\s+0\s+OK\s+7\s+60/60\s+15\.00\s+120\.00\s+120\.00\s+-')

    def test_cli_runs_with_bom_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_report(tmp, [row(case='17', full_mW=226.471)])
            result = subprocess.run(
                [sys.executable, '-m', 'power_benchmark.compare', str(path)],
                capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r'VGA\s+1\s+WiFi\s+10\s+5\.0\s+0\s+OK\s+17\s+60/60\s+15\.00\s+226\.47\s+226\.47\s+-')


if __name__ == '__main__':
    unittest.main()
