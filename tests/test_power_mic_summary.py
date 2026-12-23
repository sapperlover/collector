import csv
import tempfile
import unittest
from pathlib import Path

from power_benchmark import mic_summary


FIELDS = [
    'case', 'suite', 'mode', 'work', 'target_capture_fps', 'batch', 'fixed_bytes',
    'mic', 'apb_lock', 'auto_sleep', 'revision', 'voltage_V', 'full_mW',
    'sleep_pct', 'mic_rate_hz', 'issues',
]


def row(case, mic=0, apb_lock=0, full_mW=100, **overrides):
    values = {
        'case': case,
        'suite': 'micwifi',
        'mode': 'B8',
        'work': 'full',
        'target_capture_fps': '4',
        'batch': '1',
        'fixed_bytes': '',
        'mic': mic,
        'apb_lock': apb_lock,
        'auto_sleep': '1',
        'revision': '12',
        'voltage_V': '5.0',
        'full_mW': full_mW,
        'sleep_pct': '50',
        'mic_rate_hz': '16000' if mic else '',
        'issues': '',
    }
    values.update(overrides)
    return {key: '' if value is None else str(value) for key, value in values.items()}


def write_report(directory, rows, name='report.csv'):
    path = Path(directory) / name
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return path


class MicSummaryTests(unittest.TestCase):
    def test_audio_proxy(self):
        samples = [row(13, 1, 0, 200, suite='micwifi', fixed_bytes=8192),
                   row(14, 1, 0, 212, suite='micwifi', fixed_bytes=16192)]
        with tempfile.TemporaryDirectory() as tmp:
            output = mic_summary.summarize([write_report(tmp, samples)])
            self.assertIn('传输增量 +12.00 mW', output)
            samples[0]['issues'] = 'mic_flat'
            output = mic_summary.summarize([write_report(tmp, samples)])
            self.assertNotIn('传输增量', output)

    def test_groups_conditions_means_ranges_and_differences(self):
        rows = [
            row(11, 0, 0, 100, sleep_pct=80),
            row(17, 0, 0, 110, fixed_bytes='0', sleep_pct=60),
            row(23, 0, 1, 130, sleep_pct=50),
            row(31, 0, 1, 150, sleep_pct=40),
            row(42, 1, 0, 200, sleep_pct=10),
            row(56, 1, 0, 220, sleep_pct=20),
            row(7, 1, 0, 400, target_capture_fps='8', fixed_bytes='512',
                sleep_pct=None, mic_rate_hz=None),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            output = mic_summary.summarize([write_report(tmp, rows)])

        self.assertIn('target_capture_fps=4 | batch=1 | fixed_bytes=0', output)
        self.assertIn('A 自动轻睡 (mic=0, apb_lock=0): 组数 2, 功率均值 105.00 mW, '
                      '极差 10.00 mW, 平均 sleep_pct 70.00%', output)
        self.assertIn('B APB锁对照 (mic=0, apb_lock=1): 组数 2, 功率均值 140.00 mW, '
                      '极差 20.00 mW, 平均 sleep_pct 45.00%', output)
        self.assertIn('C 真实采集 (mic=1, apb_lock=0): 组数 2, 功率均值 210.00 mW, '
                      '极差 20.00 mW, 平均 sleep_pct 15.00%, mic_rate_hz 16000.00 Hz',
                      output)
        self.assertIn('差分: C-A=+105.00 mW, B-A=+35.00 mW, C-B=+70.00 mW', output)
        self.assertIn('target_capture_fps=8 | batch=1 | fixed_bytes=512', output)
        self.assertIn('组数 1, 功率均值 400.00 mW, 极差 0.00 mW, '
                      '平均 sleep_pct -, mic_rate_hz - [单次参考]', output)

    def test_excludes_invalid_rows_and_does_not_zero_fill_missing(self):
        rows = [
            row(1, 0, 0, 100, sleep_pct=80),
            row(2, 0, 0, 999, issues='late_frames'),
            row(3, 0, 0, None),
            row(4, 0, 0, 'nan'),
            row(5, 0, 0, 0),
            row(6, 0, 0, 999, revision=11),
            row(7, 0, 0, 999, auto_sleep=0),
            row(8, 1, 1, 999),
            row(9, 0, None, 999),
            row(10, 1, 0, None, mic_rate_hz='16000'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            output = mic_summary.summarize([write_report(tmp, rows)])

        self.assertIn('A 自动轻睡 (mic=0, apb_lock=0): 组数 1, 功率均值 100.00 mW', output)
        self.assertIn('组数 0, 功率均值 -, 极差 -', output)
        for case, reason in (
                (2, 'issues=late_frames'), (3, 'full_mW=缺测'),
                (4, 'full_mW=nan'), (5, 'full_mW=0'),
                (6, 'revision=11'), (7, 'auto_sleep=0'),
                (8, '条件不在 A/B/C'), (9, 'apb_lock=缺测')):
            self.assertRegex(output, rf'case {case}: .*{reason}')
        self.assertIn('mic_rate_hz -', output)
        self.assertNotIn('999.00', output)
        self.assertNotIn('0.00 Hz', output)

    def test_rejects_mixed_suite_and_mixed_voltage(self):
        with tempfile.TemporaryDirectory() as tmp:
            suite_a = write_report(tmp, [row(1, suite='miccheck')], 'a.csv')
            suite_b = write_report(tmp, [row(2, suite='micwifi')], 'b.csv')
            with self.assertRaisesRegex(ValueError, '拒绝混套件'):
                mic_summary.summarize([suite_a, suite_b])

            volt_a = write_report(tmp, [row(1, voltage_V='5.0')], 'va.csv')
            volt_b = write_report(tmp, [row(2, voltage_V='3.3')], 'vb.csv')
            with self.assertRaisesRegex(ValueError, '拒绝混电压'):
                mic_summary.summarize([volt_a, volt_b])

    def test_multiple_same_suite_same_voltage_reports_are_combined(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report(tmp, [row(4, 0, 0, 100, sleep_pct=80)], 'one.csv')
            second = write_report(tmp, [row(9, 0, 0, 120, sleep_pct=60)], 'two.csv')
            output = mic_summary.summarize([first, second])
        self.assertIn('组数 2, 功率均值 110.00 mW, 极差 20.00 mW, '
                      '平均 sleep_pct 70.00%', output)


if __name__ == '__main__':
    unittest.main()
