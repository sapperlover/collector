"""Paired power deltas for the fixed 128x128, 4 fps flow sweep."""
import argparse
import csv
from pathlib import Path

from .breakdown import _number, _case

# Case numbers are one-based as in the log. Each pair is treatment - control.
PAIRS = [('off', 'compute', 3, 2), ('off', 'gray_vs_jpeg', 2, 1)]
for link, first in [('WiFi', 4), ('BLE', 10)]:
    for label, a, b in [('compute', 2, 1), ('upload_flow', 5, 2),
                        ('upload_dummy512', 3, 1), ('upload_dummy1024', 4, 1),
                        ('flow_vs_jpeg', 5, 0)]:
        PAIRS.append((link, label, first+a, first+b))


def validate(row, case):
    mode = 'B15' if case <= 3 else 'B8' if case <= 9 else 'B10'
    offset = case-1 if case <= 3 else (case-4) % 6
    payload = ('jpeg', 'gray', 'flow', 'dummy512', 'dummy1024', 'flow')[offset]
    work = 'connected' if case > 3 and offset in (1, 2) else 'full'
    if (row['mode'], row['work'], row['payload'], row['size'], row['camera_off']) != (
            mode, work, payload, '128X128', 'retain'):
        raise ValueError('unexpected profile')
    expected = dict(target_capture_fps=4, cpu_MHz=240, idle_MHz=80, xclk_MHz=20,
                    quality=10, mic=0, gate_xclk=0, auto_sleep=0, pll_div=1,
                    depth=0 if mode == 'B15' else 4)
    if mode == 'B8':
        expected.update(ps=1, pull=1, tx_dBm=19.5)
    elif mode == 'B10':
        expected.update(tx_phy=2, ble_actual_ms=15, ble_gap_ms=0)
    seconds = _number(row, 'seconds')
    expected['captured'] = seconds * 4
    if payload == 'flow':
        expected['flows'] = seconds * 4 - 1
    expected['received'] = (0 if mode == 'B15' or work == 'connected' else
                            seconds * 4 - int(payload != 'jpeg'))
    for k, v in expected.items():
        if _number(row, k) != v:
            raise ValueError(f'unexpected {k}')
    power = _number(row, 'full_mW')
    volts = _number(row, 'voltage_V')
    if min(seconds, power, volts) <= 0 or not row['build']:
        raise ValueError('missing power or build')
    return (row['build'], _number(row, 'revision'), volts, seconds), power


def differences(rows):
    by_case = {}
    for row in rows:
        if row.get('suite') == 'flow' and not row.get('issues', 'missing issues'):
            by_case.setdefault(_case(row), []).append(row)
    for link, label, a, b in PAIRS:
        result = dict(link=link, delta=label, case_a=a, case_b=b, delta_mW=None,
                      delta_mJ_per_pair=None, issue='')
        try:
            if any(len(by_case.get(i, [])) != 1 for i in (a, b)):
                raise ValueError('missing, flagged or duplicate case')
            ca, pa = validate(by_case[a][0], a)
            cb, pb = validate(by_case[b][0], b)
            if ca != cb:
                raise ValueError('different build, revision, voltage or duration')
            delta = pa - pb
            result['delta_mW'] = round(delta, 4)
            if label == 'compute' or label.startswith('upload_'):
                seconds = ca[-1]
                result['delta_mJ_per_pair'] = round(delta * seconds / (4*seconds-1), 4)
        except (ValueError, KeyError) as exc:
            result['issue'] = str(exc)
        yield result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with args.report.open(encoding='utf-8-sig', newline='') as source:
        results = list(differences(csv.DictReader(source)))
    for r in results:
        value = r['issue'] or f"{r['delta_mW']:+.2f} mW"
        if r['delta_mJ_per_pair'] is not None:
            value += f"  {r['delta_mJ_per_pair']:+.3f} mJ/pair"
        print(f"{r['link']:4} {r['delta']:18} {r['case_a']:2} - {r['case_b']:2}  {value}")
    if args.output:
        with args.output.open('w', encoding='utf-8-sig', newline='') as dest:
            writer = csv.DictWriter(dest, fieldnames=results[0].keys())
            writer.writeheader()
            writer.writerows(results)


if __name__ == '__main__':
    main()
