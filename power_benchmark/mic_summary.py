"""Summarize R12 microphone power benchmark reports."""
import argparse
import csv
import math
from pathlib import Path


from .profiles import MIC_SUITES
GROUP_FIELDS = ('suite', 'mode', 'work', 'target_capture_fps', 'batch', 'fixed_bytes')
REQUIRED = set(GROUP_FIELDS) | {'issues', 'auto_sleep', 'revision', 'mic', 'apb_lock'}
CONDITIONS = {'A': (0, 0), 'B': (0, 1), 'C': (1, 0)}
CONDITION_NAMES = {
    'A': 'A 自动轻睡 (mic=0, apb_lock=0)',
    'B': 'B APB锁对照 (mic=0, apb_lock=1)',
    'C': 'C 真实采集 (mic=1, apb_lock=0)',
}


def _text(row, key):
    value = row.get(key)
    return '' if value is None else str(value).strip()


def _shown(row, key):
    return _text(row, key) or '缺测'


def _number(value):
    text = '' if value is None else str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _integer(value):
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _mean(values):
    values = [value for value in values if value is not None]
    return sum(values) / len(values) if values else None


def _read_reports(paths):
    rows = []
    for path in paths:
        path = Path(path)
        with path.open(encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle)
            missing = REQUIRED - set(reader.fieldnames or ())
            if missing:
                raise ValueError(f'{path}: 缺少列 {", ".join(sorted(missing))}')
            rows.extend((path, line, row) for line, row in enumerate(reader, 2))
    return rows


def _check_metadata(rows):
    suites = sorted({_text(row, 'suite').lower() for _, _, row in rows} - {''})
    if len(suites) > 1:
        raise ValueError('拒绝混套件: ' + ', '.join(suites))
    if suites and suites[0] not in MIC_SUITES:
        raise ValueError(f'不支持的套件 {suites[0]}（仅支持 {", ".join(MIC_SUITES)}）')
    voltages = []
    for _, _, row in rows:
        voltage = _number(row.get('voltage_V'))
        if voltage is not None and voltage > 0 and not any(
                math.isclose(voltage, seen, rel_tol=1e-9, abs_tol=1e-9) for seen in voltages):
            voltages.append(voltage)
    if len(voltages) > 1:
        raise ValueError('拒绝混电压: ' + ', '.join(f'{value:g}V' for value in voltages))
    return (suites[0] if suites else None), (voltages[0] if voltages else None)


def _parse_row(row, reasons):
    suite = _text(row, 'suite').lower()
    mode = _text(row, 'mode').upper()
    work = _text(row, 'work').lower()
    if not suite:
        reasons.append('suite 缺失')
    if not mode:
        reasons.append('mode 缺失')
    if not work:
        reasons.append('work 缺失')

    fps_text = _text(row, 'target_capture_fps')
    fps = None if not fps_text else _number(fps_text)
    if fps_text and fps is None:
        reasons.append(f'target_capture_fps={fps_text} 无效')

    batch = _integer(row.get('batch'))
    if batch is None:
        reasons.append(f'batch={_shown(row, "batch")} 无效')

    fixed_text = _text(row, 'fixed_bytes')
    fixed = 0 if not fixed_text else _integer(fixed_text)
    if fixed is None:
        reasons.append(f'fixed_bytes={fixed_text} 无效')

    issues = _text(row, 'issues')
    if issues:
        reasons.append(f'issues={issues}')

    revision = _integer(row.get('revision'))
    if revision != 12:
        reasons.append(f'revision={_shown(row, "revision")} (需 12)')

    auto_sleep = _integer(row.get('auto_sleep'))
    if auto_sleep != 1:
        reasons.append(f'auto_sleep={_shown(row, "auto_sleep")} (需 1)')

    mic, apb_lock = _integer(row.get('mic')), _integer(row.get('apb_lock'))
    condition = next((name for name, pair in CONDITIONS.items()
                      if (mic, apb_lock) == pair), None)
    if condition is None:
        reasons.append(f'条件不在 A/B/C (mic={_shown(row, "mic")}, '
                       f'apb_lock={_shown(row, "apb_lock")})')

    voltage = _number(row.get('voltage_V'))
    if voltage is None or voltage <= 0:
        reasons.append(f'voltage_V={_shown(row, "voltage_V")} (需有限正数)')

    power = _number(row.get('full_mW'))
    if power is None or power <= 0:
        reasons.append(f'full_mW={_shown(row, "full_mW")} (需有限正数)')

    if reasons:
        return None
    return {
        'key': (suite, mode, work, fps, batch, fixed),
        'condition': condition,
        'power': power,
        'sleep': _number(row.get('sleep_pct')),
        'rate': _number(row.get('mic_rate_hz')),
    }


def _format_number(value, suffix=''):
    return '-' if value is None else f'{value:.2f}{suffix}'


def _render(groups, excluded, suite, voltage):
    lines = ['麦克风功耗汇总',
             f'套件: {suite or "-"} | 电压: {_format_number(voltage, " V")}']
    if not groups:
        lines.append('无有效组')

    proxy = {}
    for (_, mode, work, fps, batch, fixed), bucket in groups.items():
        fps_text = '-' if fps is None else f'{fps:g}'
        lines.append(f'分组: suite={suite} | mode={mode} | work={work} | '
                     f'target_capture_fps={fps_text} | batch={batch} | fixed_bytes={fixed}')
        means = {}
        for name in CONDITIONS:
            items = bucket[name]
            powers = [item['power'] for item in items]
            mean = means[name] = _mean(powers)
            spread = max(powers) - min(powers) if powers else None
            sleep_avg = _mean(item['sleep'] for item in items)
            line = (f'  {CONDITION_NAMES[name]}: 组数 {len(items)}, '
                    f'功率均值 {_format_number(mean, " mW")}, '
                    f'极差 {_format_number(spread, " mW")}, '
                    f'平均 sleep_pct {_format_number(sleep_avg, "%")}')
            if name == 'C':
                rate_avg = _mean(item['rate'] for item in items)
                line += f', mic_rate_hz {_format_number(rate_avg, " Hz")}'
            if len(items) == 1:
                line += ' [单次参考]'
            lines.append(line)

        diffs = []
        for label, left, right in (('C-A', 'C', 'A'), ('B-A', 'B', 'A'), ('C-B', 'C', 'B')):
            if means[left] is not None and means[right] is not None:
                delta = means[left] - means[right]
                if abs(delta) < 0.005:
                    delta = 0.0
                diffs.append(f'{label}={delta:+.2f} mW')
        lines.append('  差分: ' + (', '.join(diffs) if diffs else '-'))
        if (suite == 'micwifi' and mode == 'B8' and work == 'full' and fps == 4
                and batch == 1 and fixed in (8192, 16192) and means['C'] is not None):
            proxy[fixed] = means['C']

    if len(proxy) == 2:
        lines.append(f"Wi-Fi 每秒额外 32 kB 的传输增量 {proxy[16192]-proxy[8192]:+.2f} mW"
                     "（4 fps 随帧发送校验数据，未传声音）")

    if excluded:
        lines.append('排除异常行:')
        for case, reasons in excluded:
            lines.append(f'  case {case}: {"；".join(reasons)}')
    return '\n'.join(lines)


def summarize(paths):
    rows = _read_reports(paths)
    suite, voltage = _check_metadata(rows)
    groups, excluded = {}, []
    for path, line, row in rows:
        reasons = []
        parsed = _parse_row(row, reasons)
        if parsed is None:
            case = _text(row, 'case') or f'{Path(path).name}:第{line}行'
            excluded.append((case, reasons))
            continue
        bucket = groups.setdefault(parsed['key'], {name: [] for name in CONDITIONS})
        bucket[parsed['condition']].append(parsed)
    return _render(groups, excluded, suite, voltage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', nargs='+', type=Path,
                        help='一个或多个同套件同电压的 power_benchmark.report CSV')
    args = parser.parse_args(argv)
    try:
        print(summarize(args.reports))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
