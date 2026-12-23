"""Measure dense BLE pulse pairs in 1 fps PowerBench PPK2 traces."""
import argparse
import csv
import json
from pathlib import Path
import zipfile

import numpy as np

from .report import Recording, window

HZ = 10_000  # 0.1 ms bins
SPLIT = 2500  # 250 ms after the capture edge


def runs(x, threshold, gap):
    indices = np.flatnonzero(x >= threshold)
    if not len(indices):
        return indices, indices
    breaks = np.flatnonzero(np.diff(indices) > gap)
    return np.r_[indices[0], indices[breaks+1]], np.r_[indices[breaks]+1, indices[-1]+1]


def dense_pairs(tail, interval_ms):
    """Count successive >0.5 mJ pulses spaced by one actual connection interval."""
    starts, ends = runs(tail, 50, 5)
    background = np.ones(len(tail), dtype=bool)
    for i, j in zip(starts, ends):
        background[i:j] = False
    if not background.any():
        return None  # continuous activity, no identifiable floor
    floor = tail[background].mean()
    main = [i for i, j in zip(starts, ends) if (tail[i:j] - floor).sum() > .5 * HZ]
    return int(np.count_nonzero(abs(np.diff(main) - interval_ms * 10) <= 10))


def seconds_of_power(rec, row, voltage):
    start, seconds = window(row)
    lo = round((start - rec.epoch) * rec.rate)
    if lo < rec.raw.tell() // 6 or lo + seconds * rec.rate > rec.n:
        raise ValueError('Check log order and PPK2 coverage')
    rec.raw.seek(lo * 6)
    for _ in range(seconds):
        data = rec.raw.read(6 * rec.rate)
        if len(data) != 6 * rec.rate:
            raise ValueError('Truncated PPK2 data')
        ua = np.frombuffer(data, dtype=[('ua', '<f4'), ('digital', '<u2')])['ua']
        if not np.isfinite(ua).all():
            raise ValueError('Invalid PPK2 samples')
        yield ua.reshape(HZ, -1).mean(axis=1, dtype='f8') * (voltage / 1000)


def analyze(row, seconds):
    cfg, dev = row['config'], row.get('device', {})
    flags = list(row.get('issues', []))
    interval = dev.get('interval_units', 0) * 1.25
    latency = dev.get('ble_latency', 0)
    result = dict(case=row.get('case'), suite=row.get('suite'), work=cfg.get('work', 0),
                  fixed_bytes=cfg.get('fixed', 0), bnoeval=cfg.get('bnoeval', 0),
                  ble_assess_init=dev.get('ble_assess_init'), brel=cfg.get('brel', 0),
                  bsave=cfg.get('bsave', 0), target_ms=cfg.get('interval'),
                  target_latency=cfg.get('latency', 0), actual_ms=interval, latency=latency,
                  tx_phy=dev.get('tx_phy'), received=row.get('received'),
                  arrival_p95_ms=row.get('ble_arrival_p95_ms'), issues='')
    if row.get('invalid'):
        flags.append('invalid_frames')
    if not interval or not latency:
        flags.append('no_skip_reference')
    if 'start_epoch_s' not in row:
        result['issues'] = '|'.join([*flags, 'missing_start'])
        return result

    # Keep two seconds around each nominal edge. The first and last partial
    # cycles are excluded. Never bridge a missing or misaligned capture.
    previous = pending = None
    previous_offset = 0
    total = 0.
    cycles, pairs, overlaps = [], [], 0
    arrivals = row.get('ble_arrival_ms', [])
    for t, block in enumerate(seconds):
        total += block.sum()
        if previous is not None:
            both = np.concatenate((previous, block))
            a, b = runs(both, 400, 10)
            hits = a[(b - a >= 230) & (abs(a - HZ) < 600)]
            if len(hits):
                edge = int(hits[0])
                if pending is not None:
                    n = edge - previous_offset
                    if 9700 < n < 10300:
                        y = np.concatenate((pending, block))[:n]
                        tail = y[SPLIT:]
                        cycles.append((y[:SPLIT].sum()/HZ, tail.sum()/HZ, tail.mean()))
                        # Arrival offsets refer to nominal slots, not the detected edge.
                        if len(arrivals) >= t and arrivals[t-1] >= (previous_offset + SPLIT)/10:
                            overlaps += 1
                        if interval and latency:
                            count = dense_pairs(tail, interval)
                            if count is not None:
                                pairs.append(count)
                pending = both[edge:]
                previous_offset = edge - HZ
            else:
                pending = None
        previous = block
    target = cfg['seconds'] - 2
    result.update(full_mW=total/HZ/cfg['seconds'], cycles=len(cycles), expected_cycles=target,
                  arrival_in_tail=overlaps if arrivals else None, pulse_cycles=len(pairs))
    if len(cycles) < .9 * target:
        flags.append('capture_alignment')
    if cycles:
        result['first250_mJ'], result['tail_mJ'], result['tail_mW'] = np.mean(cycles, axis=0)
    if len(pairs) < len(cycles) and interval and latency:
        flags.append('tail_floor_missing')
    if pairs:
        dense = int(np.count_nonzero(pairs))
        result.update(dense_cycles=dense, dense_pct=100*dense/len(pairs), pairs_per_cycle=np.mean(pairs))
    if overlaps:
        flags.append('arrival_in_tail')
    result['issues'] = '|'.join(flags)
    return result


def cli():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('log', type=Path)
    p.add_argument('--ppk2', required=True, type=Path)
    p.add_argument('--voltage', required=True, type=float)
    p.add_argument('--output', type=Path)
    args = p.parse_args()
    output = args.output or args.log.with_suffix('.tail.csv')
    if output.suffix.lower() != '.csv' or not np.isfinite(args.voltage) or args.voltage <= 0:
        p.error('Check .csv output and positive supply voltage')
    results = []
    with zipfile.ZipFile(args.ppk2) as archive:
        rec = Recording(archive)
        with rec.raw:
            if rec.rate <= 0 or rec.rate % HZ:
                p.error('PPK2 sample rate must be a positive multiple of 10 kSa/s')
            for line in args.log.read_text().splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                c = row['config']
                if (c['mode'] == 10 and c['period'] == 1000 and c.get('batch', 1) == 1
                        and c.get('work', 0) in (0, 2) and not c.get('payload') and not c.get('kbps')):
                    results.append(analyze(row, seconds_of_power(rec, row, args.voltage)))
    if not results:
        p.error('No single-frame B10 1 fps full or connected cases')
    with output.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=dict.fromkeys(k for r in results for k in r))
        writer.writeheader()
        writer.writerows(results)
    print(f"{output}  {len(results)} BLE cases, {sum(bool(r['issues']) for r in results)} flagged")


if __name__ == '__main__':
    cli()
