"""Match PowerBench rows to a recorded Power Profiler session, in time order."""
import argparse
import csv
from datetime import datetime
import json
import math
from pathlib import Path
import zipfile

from .profiles import BLE, WAKE, WIFI_DATA, OFF, SIZES, PS, WORK, PAYLOAD


def window(row):
    cfg = row['config']
    mode = cfg['mode']
    if 'start_epoch_s' in row:
        start = row['start_epoch_s']
    elif row.get('device', {}).get('revision', 1) == 1 and 'ack_ms' in row:
        # Legacy 2026-12-15 logs did not store the estimated gate explicitly.
        start = (datetime.fromisoformat(row['time']).timestamp() +
                 (20 if mode in BLE else 3) + row['ack_ms']/2000)
    else:
        raise ValueError('Missing measurement start time')
    return start, cfg['seconds']


class Recording:
    def __init__(self, archive):
        meta = json.loads(archive.read('metadata.json'))
        if meta['formatVersion'] != 2:
            raise ValueError('Expected a Power Profiler format v2 session')
        self.rate = int(meta['metadata']['samplesPerSecond'])
        self.epoch = meta['metadata']['startSystemTime']/1000
        self.raw = archive.open('session.raw')
        self.pos = 0
        self.n = archive.getinfo('session.raw').file_size // 6

    def integrate(self, start, seconds):
        import numpy as np
        lo = round((start-self.epoch)*self.rate)
        hi = lo+seconds*self.rate
        if lo < self.pos or hi > self.n:
            raise ValueError('Non-monotonic or uncovered interval. Check JSONL and PPK2 timestamps.')
        # Sequential decompression, bounded memory even for hour-long recordings.
        total = center = middle = 0.0
        peak = -math.inf
        while self.pos < hi:
            stop = min(hi, self.pos + 500_000)
            raw = self.raw.read((stop-self.pos)*6)
            if len(raw) != (stop-self.pos)*6:
                raise ValueError('Truncated PPK2 session')
            begin = max(self.pos, lo)
            if stop > begin:
                a = np.frombuffer(raw, dtype=[('ua', '<f4'), ('digital', '<u2')])['ua']
                x = a[begin-self.pos:]
                if not np.isfinite(x).all():
                    raise ValueError('Invalid current samples in measurement interval')
                total += x.sum(dtype='f8')
                peak = max(peak, float(x.max()))
                left, right = max(begin, lo+self.rate), min(stop, hi-self.rate)
                if left < right:
                    center += a[left-self.pos:right-self.pos].sum(dtype='f8')
                if seconds == 60:
                    left, right = max(begin, lo+10*self.rate), min(stop, hi-10*self.rate)
                    if left < right:
                        middle += a[left-self.pos:right-self.pos].sum(dtype='f8')
            self.pos = stop
        self.middle40_mA = middle/(40*self.rate)/1000 if seconds == 60 else None
        return total/(hi-lo)/1000, center/(hi-lo-2*self.rate)/1000, peak/1000


def metrics(row, recording, voltage):
    cfg = row['config']
    dev = row.get('device', {})
    mode = cfg['mode']
    n = row.get('received')
    issues = list(row.get('issues', []))
    payload, work = cfg.get('payload', 0), cfg.get('work', 0)
    fixed = cfg.get('fixed', 0)
    flows = dev.get('flows', 0)
    result = dict(case=row.get('case'), suite=row.get('suite'), time=row['time'], mode=f'B{mode}',
                  work=WORK[work], payload='fixed' if fixed else PAYLOAD[payload], build=dev.get('build'),
                  depth=cfg.get('depth', 4) if cfg.get('pipe') else 0, oversize=dev.get('oversize'),
                  gate_xclk=cfg.get('gate', 0), auto_sleep=cfg.get('pm', 0),
                  active=cfg.get('active', dev.get('active', 0)),
                  batch=cfg.get('batch', dev.get('batch', 1)),
                  group=cfg.get('group', dev.get('group', 1)),
                  bursts=dev.get('bursts'), rssi_start=dev.get('rssi_start'),
                  rssi_end=dev.get('rssi_end'), reject_code=dev.get('reject_code'),
                  reject_mask=dev.get('reject_mask'), triggers=dev.get('triggers'),
                  min_capture_gap_ms=dev.get('min_capture_gap_ms'),
                  max_capture_gap_ms=dev.get('max_capture_gap_ms'),
                  last_arrival_vs_end_ms=row.get('last_arrival_vs_end_ms'),
                  sleeps=dev.get('sleeps'), sleep_us=dev.get('sleep_us'), sleep_rejected=dev.get('rejected'),
                  sleep_pct=dev.get('sleep_us', 0)/(cfg['seconds']*10000) if cfg.get('pm') else None,
                  captured=dev.get('captured'),
                  flows=flows, valid_vectors=dev.get('valid_vectors'), flow_mean_px=row.get('flow_mean_px'),
                  valid_pct=dev.get('valid_vectors', 0)*100/(256*flows) if flows else None,
                  flow_ms_mean=dev.get('flow_us', 0)/(1000*flows) if flows else None,
                  max_flow_us=dev.get('max_flow_us') if flows else None,
                  payload_bytes=row.get('received_bytes'), payload_kbps=row.get('received_bytes', 0)*8/cfg['seconds']/1000,
                  revision=dev.get('revision'), pipe=cfg.get('pipe', 0), pull=cfg.get('pull', 0),
                  ble_phy=cfg.get('phy', 0), tx_phy=dev.get('tx_phy'), rx_phy=dev.get('rx_phy'),
                  phy_rc=dev.get('phy_rc'), dle_rc=dev.get('dle_rc'), connections=dev.get('connections'),
                  queue_peak=dev.get('queue_peak'), queue_drops=dev.get('queue_drops'),
                  queue_wait_ms=dev.get('queue_wait_ms'), idle_ms=dev.get('idle_ms'),
                  decoded=row.get('decoded'), bad_jpeg=row.get('bad_jpeg'),
                  late_frames=row.get('late_frames'), max_gap_ms=row.get('max_gap_ms'),
                  link='BLE' if mode in BLE else 'WiFi' if mode in WIFI_DATA | {2,5} else 'off',
                  ps=cfg['ps'], wifi_ps=PS[cfg['ps']], cpu_MHz=cfg.get('cpu',240), idle_MHz=cfg.get('idle',240),
                  camera_off=OFF[cfg.get('off',0)], size=SIZES[cfg['vga']].upper(),
                  xclk_MHz=cfg.get('xclk',20), pll_div=cfg.get('pll',1), listen=cfg.get('listen',0),
                  ble_gap_ms=cfg.get('gap',4) if mode in (10,12) else None,
                  ble_target_ms=cfg.get('interval') or None, mtu=dev.get('mtu') or None,
                  ble_actual_ms=(dev.get('interval_units',0)*1.25 or None),
                  align_ms=dev.get('align_ms',0), ble_retries=dev.get('ble_retries'), send_ms=dev.get('send_ms'),
                  max_send_ms=dev.get('max_send_ms'), stale=dev.get('stale'), active_ms=dev.get('active_ms'),
                  target_capture_fps=1000/cfg['period'] if mode in (8,10,15) and work not in (1,3,4) else None,
                  quality=cfg['quality'], seconds=cfg['seconds'], mic=cfg['mic'],
                  tx_dBm=None if mode in BLE else cfg['tx']/4,
                  target_sensor_fps=cfg.get('sensor',0)/1000 or None,
                  target_send_fps=1000/cfg['period'] if mode in {7,8,9,10,12,14} and not work else None,
                  budget_kbps=cfg.get('kbps',0), sensor_fps=row.get('sensor_fps'),
                  read_fps=row.get('read_fps'), receive_fps=row.get('receive_fps'),
                  received=n, jpeg_bytes=None if payload or fixed else row.get('received_bytes'), jpeg_bytes_mean=row.get('jpeg_bytes_mean'),
                  jpeg_kbps=None if payload or fixed else 1000*row.get('jpeg_mbps',0), budget_skipped=dev.get('budget_skipped'),
                  missed=dev.get('missed'), ack_ms=row.get('ack_ms'), issues='|'.join(issues))
    result['fixed_bytes'] = fixed or None
    result['apb_lock'] = cfg.get('apb', 0)
    if cfg.get('pm') and cfg.get('mic') and 'mic_samples' in dev:
        result['mic_rate_hz'] = dev['mic_samples'] / cfg['seconds']
        for key in ('mic_samples', 'mic_errors', 'mic_overflows', 'mic_changing'):
            result[key] = dev.get(key)
    if mode == 10 and dev.get('revision', 0) >= 10:
        for key in ('ble_arrival_p95_ms', 'ble_arrival_max_ms', 'ble_arrival_after_250'):
            result[key] = row.get(key)
        if dev.get('revision', 0) >= 11:
            result.update(ble_no_assess=cfg.get('bnoeval', 0), ble_release_cpu=cfg.get('brel', 0))
            for key in ('ble_assess_init', 'ble_releases', 'ble_busy_releases', 'ble_phy_attempts'):
                result[key] = dev.get(key)
        def dbm(level):
            return 3 * level - 24 if level is not None and 0 <= level <= 14 else (20 if level == 15 else None)
        result.update(ble_target_latency=cfg.get('latency', 0) if cfg.get('interval') else None,
                      ble_start_ms=dev.get('ble_start_units', 0)*1.25 or None,
                      ble_target_dBm=dbm(cfg.get('btx') or None),
                      ble_start_dBm=dbm(dev.get('ble_start_level')) if dev.get('ble_start_units') else None,
                      ble_actual_dBm=dbm(dev.get('ble_level')) if dev.get('interval_units') else None,
                      ble_send_sleep=cfg.get('bsave', 0), ble_pace=cfg.get('pace', 0),
                      ble_large_mbuf=cfg.get('bpool', 0), ble_alloc_failures=dev.get('ble_alloc_failures'),
                      ble_start_octets=dev.get('ble_start_octets') or None,
                      ble_tx_octets=dev.get('ble_tx_octets') or None,
                      ble_central=row.get('ble_central', {}).get('method', 'off'),
                      ble_timeout_ms=dev.get('ble_timeout', 0)*10 or None)
        for key in ('ble_start_latency', 'ble_latency', 'ble_params_rc', 'ble_attempts',
                    'ble_power_rc', 'ble_updates', 'ble_chunks', 'ble_backoff_ms',
                    'ble_start_tx_phy', 'ble_start_rx_phy', 'ble_start_mtu'):
            result[key] = dev.get(key)
        for key in ('ble_rssi_start', 'ble_rssi_end'):
            result[key] = dev.get(key) if dev.get(key) != 127 else None
    stride = cfg.get('stride', 1)
    if stride > 1:
        result['target_send_fps'] = 1000 / cfg['period'] / stride
    result.update(waitlow=cfg.get('waitlow', 0), exposure=cfg.get('exposure', 0),
                  cache_kib=cfg.get('cache', 0), stride=stride, replay=cfg.get('replay', 0),
                  live_received=row.get('live_received'), history_received=row.get('history_received'),
                  mean_luma=row.get('mean_luma'))
    for key in ('hts', 'vts', 'lines', 'gain16', 'low_starts', 'low_ends', 'wait_us',
                'dma_us', 'wait_max_us', 'capture_bytes', 'cache_us', 'cached', 'cache_used',
                'oldest', 'cache_miss', 'replayed'):
        result[key] = dev.get(key)
    for i, n in enumerate(dev.get('long_wait', []), 1):
        result[f'long_wait_phase{i}'] = n
    if dev.get('captured') and dev.get('wait_us'):
        captures = dev['captured']
        result.update(wait_ms_mean=dev['wait_us']/captures/1000, dma_ms_mean=dev['dma_us']/captures/1000,
                      capture_bytes_mean=dev['capture_bytes']/captures,
                      history_span_s=max(0, dev['cached'] - 1)*cfg['period']/1000,
                      cache_us_frame=dev['cache_us']/captures)
    if 'device' not in row:
        result['issues'] = result['issues'] or 'missing_result'
        return result
    start, seconds = window(row)
    if recording:
        mean, steady, peak = recording.integrate(start, seconds)
        if seconds == 60:
            result['center40_mW'] = recording.middle40_mA * voltage
        energy = voltage*mean*seconds/1000
    elif row.get('power', {}).get('mean_current_a') is not None:
        p = row['power']
        voltage = p['voltage_v']
        mean, peak = 1000*p['mean_current_a'], 1000*p['peak_current_a']
        steady = row.get('steady_power', {}).get('mean_current_a')
        steady = None if steady is None else steady*1000
        energy = p['energy_j']
    else:
        return result
    result.update(voltage_V=voltage, full_mA=mean, peak_mA=peak, full_mW=mean*voltage,
                  steady_mW=steady*voltage if mode not in WAKE and steady is not None else None,
                  energy_J=energy, J_per_received=energy/n if n else None)
    return result


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', type=Path)
    parser.add_argument('--ppk2', type=Path)
    parser.add_argument('--voltage', type=float)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.ppk2 and (not args.voltage or not math.isfinite(args.voltage) or args.voltage <= 0):
        parser.error('Provide actual --voltage with --ppk2')
    rows = [json.loads(line) for line in args.log.read_text().splitlines() if line.strip()]
    if not rows:
        parser.error('Empty log')
    if args.ppk2:
        with zipfile.ZipFile(args.ppk2) as archive:
            recording = Recording(archive)
            try:
                data = [metrics(r, recording, args.voltage) for r in rows]
            finally:
                recording.raw.close()
    else:
        data = [metrics(r, None, None) for r in rows]
    path = args.output or args.log.with_suffix('.csv')
    if path.suffix.lower() != '.csv':
        parser.error('Output must be a .csv file')
    with path.open('w', newline='', encoding='utf-8-sig') as out:
        writer = csv.DictWriter(out, fieldnames=dict.fromkeys(k for row in data for k in row))
        writer.writeheader()
        writer.writerows(data)
    print(f"{path}: {len(data)} rows, {sum(bool(r['issues']) for r in data)} flagged")


if __name__ == '__main__':
    cli()
