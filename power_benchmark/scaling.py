"""Analyze fixed scaling/linkscale runs with synchronized AP and PPK2 data."""
import argparse
from collections import defaultdict
import csv
from datetime import datetime
import json
import math
from pathlib import Path
from statistics import median
import subprocess
import sys
import zipfile

import numpy as np

from .report import Recording, metrics


def ap_samples(path):
    """Only sample PC RX rate when the station sent a substantial amount."""
    points = []
    previous = None
    with path.open() as stream:
        for r in csv.DictReader(stream):
            current = int(r['rx_bytes']) if r['rx_bytes'] else None
            if (current is not None and previous is not None and current-previous >= 1000
                    and r['rx_Mbps'] and float(r['rx_Mbps']) > 0):
                points.append((datetime.fromisoformat(r['time']).timestamp(),
                               float(r['rx_Mbps']), float(r['rx_signal_dBm'] or 'nan')))
            previous = current
    return np.array(points, dtype=float).reshape(-1, 3)


def link(points, start, seconds):
    p = points[(points[:, 0] >= start) & (points[:, 0] < start + seconds)]
    signal = p[np.isfinite(p[:, 2]), 2]
    return dict(snapshots=len(p), rx_Mbps=median(p[:, 1]) if len(p) else None,
                rx_dBm=median(signal) if len(signal) else None)


def load_run(directory, archive, voltage):
    folder = directory/'formal' if (directory/'formal').is_dir() else directory
    name = folder.parent.name if folder.name == 'formal' else folder.name
    logs = [json.loads(line) for line in (folder/'all.jsonl').read_text().splitlines() if line.strip()]
    suites = {r['suite'] for r in logs}
    if len(suites) != 1 or not suites <= {'scaling', 'linkscale'}:
        raise ValueError(f'{folder} 需要一套 scaling 或 linkscale 正式日志')
    suite = suites.pop()
    plan = json.loads(subprocess.check_output([sys.executable, '-m', 'power_benchmark',
                       'sweep', suite, '--seconds', '60', '--dry-run']))
    ap = ap_samples(folder/'ap.csv')
    seen = set()
    data = []
    with zipfile.ZipFile(archive) as z:
        power = Recording(z)
        # The two idle controls only take a single frame at the beginning.
        idle = Recording(z)
        try:
            for r in logs:
                i, cfg = r['case'], r['config']
                if i in seen or not 1 <= i <= len(plan) or cfg != plan[i-1]:
                    raise ValueError(f'{name} #{i} 重复或与固定计划不匹配')
                seen.add(i)
                if 'device' not in r:
                    print(f"{name} #{i} 中断，剔除 {r.get('issues')}", file=sys.stderr)
                    continue
                m = metrics(r, power, voltage)
                start = r['start_epoch_s']
                base = cfg['period'] > cfg['seconds']*1000
                stage = 'offline' if cfg['mode'] == 15 else 'connected' if cfg['work'] else 'full'
                fps = 0 if base else 1000/cfg['period']
                n = 1 if base else int(fps*cfg['seconds'])
                expected = n if stage == 'full' else 0
                issues = list(r['issues'])
                if (m['captured'] != n or m['received'] != expected or
                        (expected and m['decoded'] != n) or m['late_frames']):
                    issues.append('incomplete_or_late')
                mw = (idle.integrate(start+5, cfg['seconds']-10)[0]*voltage
                      if base else m['full_mW'])
                data.append(dict(run=name, suite=suite, case=i, stage=stage, fps=fps, q=cfg['quality'],
                                 power_mW=mw, full_mW=m['full_mW'], steady_mW=m['steady_mW'],
                                 voltage_V=voltage, sleep_pct=m['sleep_pct'],
                                 kB=m['jpeg_bytes_mean']/1000 if m['jpeg_bytes_mean'] else None,
                                 payload_kbps=m['payload_kbps'], captured=m['captured'],
                                 received=m['received'], late=m['late_frames'], max_gap_ms=m['max_gap_ms'],
                                 **link(ap, start, cfg['seconds']), build=m['build'], revision=m['revision'],
                                 issues='|'.join(issues)))
        finally:
            power.raw.close()
            idle.raw.close()
    missing = sorted(set(range(1, len(plan)+1))-seen)
    if missing:
        print(f'{name} 未运行组 {missing}', file=sys.stderr)
    if not data:
        raise ValueError(f'{name} 没有可分析记录')
    return data


def paired(rows):
    """Match within a single run, never borrow controls across link conditions."""
    by = defaultdict(list)
    for r in rows:
        if not r['issues']:
            by[r['fps'], r['q'], r['stage']].append(r)

    def value(key, field='power_mW'):
        values = [r[field] for r in by.get(key, []) if r[field] is not None]
        return median(values) if values else None

    base = value((0, 10, 'offline'))
    wifi_idle = value((0, 10, 'connected'))
    result = []
    for f, q in sorted({(f, q) for f, q, _ in by if f}):
        full = (f, q, 'full')
        off, conn, total = (value((f, q, s)) for s in ('offline', 'connected', 'full'))
        def diff(x, y):
            return x-y if x is not None and y is not None else None
        upload = diff(total, conn)
        n = len(by.get(full, []))
        item = dict(run=rows[0]['run'], fps=f, q=q, valid_full=n, total_mW=total,
                    kB=value(full, 'kB'), rx_Mbps=value(full, 'rx_Mbps'),
                    sleep_pct=value(full, 'sleep_pct'), offline_mW=off, connected_mW=conn,
                    wifi_idle_mW=wifi_idle, idle_link_delta_mW=diff(wifi_idle, base),
                    total_mJ_frame=total/f if total is not None else None,
                    upload_mJ_frame=upload/f if upload is not None else None)
        for label, mw in [('base', base), ('capture', diff(off, base)),
                          ('connection', diff(conn, off)), ('upload', upload)]:
            item[label+'_mW'] = mw
            item[label+'_pct'] = 100*mw/total if total and mw is not None else None
        result.append(item)
    return result


def linearity(pairs):
    """Test the line through 1 and 4 fps on the other measured frequencies."""
    tests = []
    for field in ('offline_mW', 'connected_mW', 'total_mW', 'upload_mW'):
        points = {p['fps']: p[field] for p in pairs if p['q'] == 10 and p[field] is not None}
        if not {1, 4} <= points.keys():
            continue
        slope = (points[4]-points[1])/3
        offset = points[1]-slope
        for f, actual in sorted(points.items()):
            pred = offset+f*slope
            tests.append(dict(run=pairs[0]['run'], field=field, fps=f, anchor=int(f in (1, 4)),
                              intercept_mW=offset, slope_mJ=slope, actual_mW=actual,
                              predicted_mW=pred, error_mW=actual-pred,
                              abs_error_pct=100*abs((actual-pred)/actual) if actual else None))
    return tests


def size_effect(pairs):
    out = []
    for f in sorted({p['fps'] for p in pairs}):
        pts = [p for p in pairs if p['fps'] == f and p['upload_mJ_frame'] is not None and p['kB']]
        if len(pts) < 3:
            continue
        x = np.array([p['kB'] for p in pts])
        if np.ptp(x) < .1:
            continue
        y = np.array([p['upload_mJ_frame'] for p in pts])
        slope, offset = np.polyfit(x, y, 1)
        out.append(dict(run=pts[0]['run'], fps=f, groups=len(pts), min_kB=min(x), max_kB=max(x),
                        upload_mJ_per_kB=slope, intercept_mJ=offset,
                        max_residual_mJ=max(abs(y-offset-slope*x))))
    return out


def link_effect(pairs):
    # Match scenes by target Q/fps, highlight any changes in actual payload.
    groups = defaultdict(list)
    for p in pairs:
        if p['rx_Mbps'] and p['total_mW'] is not None:
            groups[p['fps'], p['q']].append(p)
    out = []
    for (f, q), group in groups.items():
        ref = group[0]
        for p in group[1:]:
            change = p['total_mW']-ref['total_mW']
            out.append(dict(reference=ref['run'], run=p['run'], fps=f, q=q,
                            reference_Mbps=ref['rx_Mbps'], rx_Mbps=p['rx_Mbps'],
                            reference_kB=ref['kB'], kB=p['kB'], size_change_pct=100*(p['kB']/ref['kB']-1),
                            delta_mW=change, delta_mJ_frame=change/f,
                            reference_mW=ref['total_mW'], total_mW=p['total_mW']))
    return out


def save(path, items):
    with path.open('w', newline='', encoding='utf-8-sig') as stream:
        if items:
            writer = csv.DictWriter(stream, fieldnames=list(items[0]))
            writer.writeheader()
            writer.writerows(items)


def analyze(runs, output):
    data = [r for run in runs for r in run]
    if len({(r['build'], r['revision'], r['voltage_V']) for r in data}) != 1:
        raise ValueError('不能合并不同固件或电压')
    if len({rows[0]['run'] for rows in runs}) != len(runs):
        raise ValueError('实验目录名重复')
    pairs, tests, sizes = [], [], []
    for rows in runs:
        name = rows[0]['run']
        bad = [r['case'] for r in rows if r['issues']]
        print(f'{name} 剔除异常组 {bad}')
        p = paired(rows)
        pairs.extend(p)
        refs = [r['power_mW'] for r in rows if r['stage'] == 'full' and r['fps'] == 4
                and r['q'] == 10 and not r['issues']]
        print('4 fps Q10 有效标配 mW', [round(v, 2) for v in refs])
        for a in p:
            if a['total_mW'] is None:
                continue
            parts = [a[k+'_pct'] for k in ('base', 'capture', 'connection', 'upload')]
            print(f"{a['fps']:g} fps Q{a['q']} {a['total_mW']:.2f} mW，底耗/采集/保连/上传占比",
                  ' '.join('—' if v is None else f'{v:.1f}%' for v in parts))
        check = linearity(p)
        tests.extend(check)
        for t in check:
            if t['field'] == 'total_mW' and not t['anchor']:
                print(f"{t['fps']:g} fps Q10 预测 {t['predicted_mW']:.2f}，实测 {t['actual_mW']:.2f} mW，差 {t['error_mW']:+.2f} mW")
        for s in size_effect(p):
            sizes.append(s)
            print(f"{s['fps']:g} fps 上传增量斜率 {s['upload_mJ_per_kB']:.3f} mJ/kB")
    output.mkdir(exist_ok=True, parents=True)
    for name, items in [('cases', data), ('components', pairs), ('linearity', tests),
                        ('size', sizes), ('links', link_effect(pairs))]:
        save(output/(name+'.csv'), items)
    print('报告目录', output)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', nargs=2, action='append', required=True, type=Path,
                        metavar=('DIRECTORY', 'PPK2'))
    parser.add_argument('--voltage', type=float, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not math.isfinite(args.voltage) or args.voltage <= 0:
        parser.error('需要正的供电电压')
    try:
        runs = [load_run(folder, rec, args.voltage) for folder, rec in args.run]
        analyze(runs, args.output or args.run[0][0]/'analysis')
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    cli()
