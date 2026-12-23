"""Choose the lowest-power qualified B8/B10 retain runs from a PowerBench CSV."""
import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path

LINK = {'B8': 'WiFi', 'B10': 'BLE'}
HEADERS = ('size', 'target_fps', 'link', 'Q', 'V', 'mic', 'result', 'case',
           'recv/target', 'kB/frame', 'mW', 'mJ/frame', 'issues', 'max_gap_ms', 'settings')
# Only measurements that completed can serve as best-effort comparisons.
PERFORMANCE = {'device_errors_or_missed_periods', 'below_send_target', 'queue_drop',
               'transfer_at_deadline', 'transfer_mismatch', 'late_frames', 'ble_phy_mismatch',
               'ble_interval_mismatch', 'wifi_ack_timeout', 'close_ack_timeout', 'jpeg_decode_or_size'}


def parse_row(row):
    if (row.get('mode') not in LINK or row.get('camera_off') != 'retain'
            or row.get('payload', 'jpeg') != 'jpeg' or row.get('work', 'full') != 'full'
            or int(row.get('apb_lock') or 0) or not row.get('case') or float(row['budget_kbps']) != 0):
        return None
    issues = list(filter(None, row.get('issues', '').split('|')))
    if set(issues) - PERFORMANCE:
        return None
    fps, seconds, volts, mw = (float(row[key]) for key in
                               ('target_send_fps', 'seconds', 'voltage_V', 'full_mW'))
    count, quality, mic = (int(row[key]) for key in ('received', 'quality', 'mic'))
    batch = 1 if row.get('batch') in (None, '') else int(row.get('batch'))
    group = 1 if row.get('group') in (None, '') else int(row.get('group'))
    if (any(not math.isfinite(x) or x <= 0 for x in (fps, seconds, volts, mw))
            or mic not in (0, 1) or count <= 0 or quality <= 0 or not row['size']
            or batch < 1 or group < 1):
        return None
    link = LINK[row['mode']]
    history = tuple(int(row.get(k) or default) for k, default in
                    (('stride', 1), ('cache_kib', 0), ('replay', 0), ('exposure', 0)))
    key = row['size'], fps, link, quality, volts, mic, batch, group, history
    target = max(1, math.floor(seconds * fps + 1e-9))
    if history[0] > 1:
        target = math.ceil(seconds * float(row['target_capture_fps']) - 1e-9) // history[0]
    if history[2]:
        target += target // history[2] * (history[0] - 1)
    if count < target and 'below_send_target' not in issues:
        issues.append('below_send_target')
    late = int(row.get('late_frames') or 0)
    if late and 'late_frames' not in issues:
        issues.append(f'late_frames={late}')
    phy = int(row.get('ble_phy') or 0)
    if link == 'BLE' and phy and phy != int(row.get('tx_phy') or 0) and 'ble_phy_mismatch' not in issues:
        issues.append('ble_phy_mismatch')
    if row.get('jpeg_bytes_mean'):
        kb = float(row['jpeg_bytes_mean']) / 1000
    else:
        kb = float(row.get('jpeg_bytes') or 0) / count / 1000
    active = row.get('active')
    active = '0' if active in (None, '') else str(active)
    radio = row.get('wifi_ps', '-') if link == 'WiFi' else f"PHY{row.get('tx_phy') or '?'}"
    settings = (f"{radio} pipe={row.get('pipe') or '0'} idle={row.get('idle_MHz') or '?'}"
                f" xclk={row.get('xclk_MHz') or '?'} gate={row.get('gate_xclk') or '0'}"
                f" depth={row.get('depth') or '-'} pm={row.get('auto_sleep') or '0'}"
                f" active={active} batch={batch} group={group}")
    settings += (f" tx={row.get('tx_dBm') or '-'}" if link == 'WiFi'
                 else f" interval={row.get('ble_actual_ms') or '-'}")
    if link == 'BLE' and row.get('ble_latency') not in (None, ''):
        settings += (f" latency={row['ble_latency']} tx={row.get('ble_actual_dBm')}"
                     f" send_sleep={row.get('ble_send_sleep')} pace={row.get('ble_pace')}"
                     f" large_mbuf={row.get('ble_large_mbuf')}")
        if row.get('ble_release_cpu') not in (None, ''):
            settings += f" no_assess={row.get('ble_no_assess')} release_cpu={row['ble_release_cpu']}"
    if history != (1, 0, 0, 0) or row.get('waitlow') == '1':
        settings += (f" stride={history[0]} cacheKiB={history[1]} replay={history[2]}"
                     f" exposure={history[3]} waitlow={row.get('waitlow') or '0'}")
    cells = [row['size'], f'{fps:g}', link, str(quality), str(volts), str(mic),
             'UNMET' if issues else 'OK', row['case'], f'{count}/{target}',
             f'{kb:.2f}' if kb else '-', f'{mw:.2f}', f'{mw*seconds/count:.2f}',
             '|'.join(issues) or '-', row.get('max_gap_ms') or '-', settings]
    # Compare unlike durations by on-time frames per second, never by raw count.
    rank = (bool(issues), -(count - late) / seconds if issues else 0, mw)
    return key, rank, cells


def load_candidates(path):
    candidates = []
    with Path(path).open(encoding='utf-8-sig', newline='') as file:
        for row in csv.DictReader(file):
            try:
                item = parse_row(row)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if item:
                candidates.append(item)
    return candidates


def select_groups(candidates):
    groups = defaultdict(list)
    for key, rank, cells in candidates:
        groups[key].append((rank, cells))
    return [min(groups[key])[1] for key in sorted(groups)]


def render(selected):
    if not selected:
        return 'No matching B8/B10 retain rows with power and received frames.'
    rows = [HEADERS, *selected]
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = ['  '.join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
             for row in rows]
    lines.append('OK 表示达标组中功耗最低。UNMET 表示全组未达标，仅列窗口内实收帧率最高的配置。')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path, help='CSV generated by power_benchmark.report')
    args = parser.parse_args()
    try:
        print(render(select_groups(load_candidates(args.report))))
    except OSError as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
