"""Break down a PowerBench sweep=breakdown CSV into power components."""
import argparse
import csv
import math
from pathlib import Path
import unicodedata


SUITE = 'breakdown'
COMPONENTS = ('base', 'standby', 'capture', 'connection', 'transmission')
SCENARIOS = (
    ('WiFi 1fps', 5, 7, 11),
    ('WiFi 4fps', 6, 8, 12),
    ('BLE 1fps', 5, 9, 13),
    ('BLE 4fps', 6, 10, 14),
)
AUXILIARY = (
    ('P1-P0 CPU240-80', 1, 0),
    ('P3-P2 WiFi待机连接', 3, 2),
    ('P4-P2 BLE待机连接', 4, 2),
)
CONTEXT = (('revision', '版本'), ('build', '固件构建'), ('voltage_V', '电压'), ('seconds', '时长'))
CSV_FIELDS = (
    'scenario',
    'base_mW', 'base_pct',
    'standby_mW', 'standby_pct',
    'capture_mW', 'capture_pct',
    'connection_mW', 'connection_pct',
    'transmission_mW', 'transmission_pct',
    'full_mW', 'notes',
)


def _spec(mode, work, cpu, camera_off, size=None, idle=None, fps=None):
    return {
        'mode': mode,
        'work': work,
        'cpu_MHz': cpu,
        'camera_off': camera_off,
        'size': size,
        'idle_MHz': idle,
        'target_capture_fps': fps,
    }


SPECS = (
    _spec('B1', 'full', 80, 'standby'),
    _spec('B1', 'full', 240, 'standby'),
    _spec('B15', 'standby', 80, 'retain', '384X384'),
    _spec('B8', 'standby', 80, 'retain', '384X384'),
    _spec('B10', 'standby', 80, 'retain', '384X384'),
    _spec('B15', 'full', 240, 'retain', '384X384', 80, 1),
    _spec('B15', 'full', 240, 'retain', '384X384', 80, 4),
    _spec('B8', 'connected', 240, 'retain', '384X384', 80, 1),
    _spec('B8', 'connected', 240, 'retain', '384X384', 80, 4),
    _spec('B10', 'connected', 240, 'retain', '384X384', 80, 1),
    _spec('B10', 'connected', 240, 'retain', '384X384', 80, 4),
    _spec('B8', 'full', 240, 'retain', '384X384', 80, 1),
    _spec('B8', 'full', 240, 'retain', '384X384', 80, 4),
    _spec('B10', 'full', 240, 'retain', '384X384', 80, 1),
    _spec('B10', 'full', 240, 'retain', '384X384', 80, 4),
)


def _text(row, key):
    value = row.get(key)
    return '' if value is None else str(value).strip()


def _number(row, key):
    text = _text(row, key)
    if not text:
        raise ValueError(f'Missing {key}')
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f'Invalid {key}')
    return value


def _case(row):
    value = _number(row, 'case')
    if not value.is_integer():
        raise ValueError('Invalid case')
    return int(value)


def _validate_row(p, case, row, columns):
    reasons = []
    if 'issues' in columns and _text(row, 'issues'):
        return None, [f"issues={_text(row, 'issues')}"]

    spec = SPECS[p]
    mode = _text(row, 'mode').upper()
    if mode != spec['mode']:
        reasons.append(f"mode 应为 {spec['mode']}")
    if 'payload' in columns and _text(row, 'payload').lower() != 'jpeg':
        reasons.append('payload 应为 jpeg')

    choices = (
        ('work', spec['work'], str.lower),
        ('camera_off', spec['camera_off'], str.lower),
        ('size', spec['size'], str.upper),
    )
    for key, expected, normalize in choices:
        if expected is None or key not in columns:
            continue
        if normalize(_text(row, key)) != expected:
            reasons.append(f'{key} 应为 {expected}')

    numeric = (
        ('mic', 0),
        ('quality', 10),
        ('gate_xclk', 0),
        ('auto_sleep', 0),
        ('xclk_MHz', 20),
        ('pll_div', 1),
        ('ps', 1 if mode == 'B8' else 0),
        ('tx_dBm', 19.5 if mode == 'B8' else None),
        ('pull', int(mode == 'B8')),
        ('depth', 4 if mode in ('B8','B10') else 0),
        ('ble_actual_ms', 15 if mode == 'B10' else None),
        ('tx_phy', 2 if mode == 'B10' else None),
        ('cpu_MHz', spec['cpu_MHz']),
        ('idle_MHz', spec['idle_MHz']),
        ('target_capture_fps', spec['target_capture_fps']),
    )
    for key, expected in numeric:
        if expected is None or key not in columns:
            continue
        try:
            value = _number(row, key)
        except (ValueError, OverflowError):
            reasons.append(f'{key} 无效')
            continue
        if not math.isclose(value, expected, rel_tol=0, abs_tol=1e-6):
            reasons.append(f'{key} 应为 {expected:g}')

    parsed = {'p': p, 'case': case, 'build': _text(row, 'build')}
    for key in ('revision', 'voltage_V', 'seconds', 'full_mW'):
        try:
            value = _number(row, key)
        except (ValueError, OverflowError):
            reasons.append(f'{key} 无效')
            continue
        if key in ('voltage_V', 'seconds', 'full_mW') and value <= 0:
            reasons.append(f'{key} 应为正数')
            continue
        parsed[key] = value

    if reasons:
        return None, reasons
    return parsed, []


def load_report(path):
    columns = set()
    grouped = {}
    problems = []
    with Path(path).open(encoding='utf-8-sig', newline='') as file:
        reader = csv.DictReader(file)
        columns = set(reader.fieldnames or ())
        required = {'suite', 'case', 'issues', 'mode', 'work', 'payload', 'cpu_MHz', 'idle_MHz',
                    'revision', 'voltage_V', 'seconds', 'full_mW', 'camera_off', 'size',
                    'target_capture_fps', 'mic', 'quality'}
        if required - columns:
            return {}, ['缺少列 ' + ', '.join(sorted(required - columns))]
        for line_no, row in enumerate(reader, 2):
            if 'suite' in columns and _text(row, 'suite').lower() != SUITE:
                continue
            try:
                case = _case(row)
            except (ValueError, OverflowError):
                problems.append(f'第 {line_no} 行: case 无效')
                continue
            if not 1 <= case <= 15:
                continue
            grouped.setdefault(case, []).append(row)

    rows = {}
    missing = []
    for case in range(1, 16):
        p = case - 1
        items = grouped.get(case, [])
        if len(items) > 1:
            # A failed attempt can be followed by a single successful retry.
            successful = [item for item in items if not _text(item, 'issues')]
            if len(successful) == 1:
                items = successful
        if not items:
            missing.append(f'P{p}')
            continue
        if len(items) > 1:
            problems.append(f'P{p} (case {case}): 重复 case')
            continue
        parsed, reasons = _validate_row(p, case, items[0], columns)
        if reasons:
            problems.append(f"P{p} (case {case}): {'; '.join(reasons)}")
        else:
            rows[p] = parsed
    if missing:
        problems.append('缺少: ' + ', '.join(missing))
    return rows, problems


def _same_context(rows, ids, problems):
    if any(p not in rows for p in ids):
        return False
    first = rows[ids[0]]
    for p in ids[1:]:
        row = rows[p]
        for key, label in CONTEXT:
            if row[key] != first[key]:
                message = f'P{ids[0]}/P{p} {label}不同'
                if message not in problems:
                    problems.append(message)
                return False
    return True


def _diff(rows, numerator_p, base_p, problems):
    if numerator_p not in rows or base_p not in rows:
        return None
    if not _same_context(rows, (numerator_p, base_p), problems):
        return None
    return rows[numerator_p]['full_mW'] - rows[base_p]['full_mW']


def _pct(rows, value, sources, full_p, problems):
    if value is None or full_p not in rows:
        return None
    if not _same_context(rows, tuple(sources) + (full_p,), problems):
        return None
    return value / rows[full_p]['full_mW'] * 100


def _cell(mw, pct):
    return {'mW': mw, 'pct': pct, 'negative': mw is not None and mw < 0}


def compute(rows, problems=()):
    problems = list(problems)
    groups = []
    for name, capture_p, connected_p, full_p in SCENARIOS:
        full_mw = rows[full_p]['full_mW'] if full_p in rows else None
        base_mw = rows[0]['full_mW'] if 0 in rows else None
        standby_mw = _diff(rows, 2, 0, problems)
        capture_mw = _diff(rows, capture_p, 2, problems)
        connection_mw = _diff(rows, connected_p, capture_p, problems)
        transmission_mw = _diff(rows, full_p, connected_p, problems)

        cells = {
            'base': _cell(base_mw, _pct(rows, base_mw, (0,), full_p, problems)),
            'standby': _cell(standby_mw, _pct(rows, standby_mw, (2, 0), full_p, problems)),
            'capture': _cell(capture_mw, _pct(rows, capture_mw, (capture_p, 2), full_p, problems)),
            'connection': _cell(connection_mw, _pct(
                rows, connection_mw, (connected_p, capture_p), full_p, problems)),
            'transmission': _cell(transmission_mw, _pct(
                rows, transmission_mw, (full_p, connected_p), full_p, problems)),
            'full': _cell(full_mw, None),
        }
        notes = []
        if any(cells[key]['negative'] for key in COMPONENTS):
            notes.append('负差')
        if full_mw is None or any(cells[key]['mW'] is None or cells[key]['pct'] is None
                                  for key in COMPONENTS):
            notes.append('不完整')
        groups.append({'name': name, 'full_P': full_p, 'cells': cells, 'notes': notes})

    auxiliary = []
    for name, numerator_p, base_p in AUXILIARY:
        mw = _diff(rows, numerator_p, base_p, problems)
        auxiliary.append({'name': name, 'mW': mw, 'negative': mw is not None and mw < 0})

    return {'groups': groups, 'auxiliary': auxiliary, 'problems': list(dict.fromkeys(problems))}


def _width(text):
    return sum(2 if unicodedata.east_asian_width(char) in 'WF' else 1 for char in text)


def _pad(text, width):
    return text + ' ' * (width - _width(text))


def _format_cell(cell, percent=True):
    if cell['mW'] is None:
        return '-'
    text = f"{cell['mW']:.2f}"
    if percent:
        pct = '-' if cell['pct'] is None else f"{cell['pct']:.2f}%"
        text += f' ({pct})'
        if cell['negative']:
            text += ' 负差'
    return text


def render(result):
    headers = ['场景', '基础', '待机', '拍摄含JPEG', '连接', '发送', '完整mW', '备注']
    table = [headers]
    for group in result['groups']:
        cells = group['cells']
        table.append([
            group['name'],
            _format_cell(cells['base']),
            _format_cell(cells['standby']),
            _format_cell(cells['capture']),
            _format_cell(cells['connection']),
            _format_cell(cells['transmission']),
            _format_cell(cells['full'], percent=False),
            ';'.join(group['notes']) or '-',
        ])
    widths = [max(_width(row[i]) for row in table) for i in range(len(headers))]
    lines = ['分项功耗 (mW, 百分比 / 完整功耗):']
    lines.extend('  '.join(_pad(value, width) for value, width in zip(row, widths)).rstrip()
                 for row in table)
    lines.append('')
    lines.append('辅助检查:')
    for item in result['auxiliary']:
        if item['mW'] is None:
            value = '-'
        else:
            value = f"{item['mW']:.2f} mW" + (' (负差)' if item['negative'] else '')
        lines.append(f"  {item['name']}: {value}")
    if result['problems']:
        lines.append('')
        lines.append('问题:')
        lines.extend(f'  - {problem}' for problem in result['problems'])
    lines.append('')
    lines.append('注: 百分比以该组完整功耗为分母；负差保留原值。')
    return '\n'.join(lines)


def write_csv(path, groups):
    with Path(path).open('w', newline='', encoding='utf-8-sig') as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for group in groups:
            cells = group['cells']
            row = {
                'scenario': group['name'],
                'full_mW': cells['full']['mW'],
                'notes': ';'.join(group['notes']),
            }
            for name in COMPONENTS:
                row[f'{name}_mW'] = cells[name]['mW']
                row[f'{name}_pct'] = cells[name]['pct']
            writer.writerow({key: '' if value is None else value for key, value in row.items()})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path, help='CSV generated by power_benchmark.report')
    parser.add_argument('--output', type=Path, help='Write the four breakdown groups to CSV')
    args = parser.parse_args(argv)
    try:
        rows, problems = load_report(args.report)
    except OSError as exc:
        parser.error(str(exc))
    result = compute(rows, problems)
    print(render(result))
    if args.output:
        try:
            write_csv(args.output, result['groups'])
        except OSError as exc:
            parser.error(str(exc))


if __name__ == '__main__':
    main()
