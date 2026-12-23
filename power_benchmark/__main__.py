"""One bounded PowerBench job at a time. Nothing is written to the board's NVS."""
import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import time

import aiohttp

from .profiles import (BLE, WIFI_DATA, WAKE, SUITES, CAMERA_SUITES, BLE_SUITES, EXPOSURES, OFF, PS,
                       BLE_R11, MIC_SUITES, SIZES, DIMENSIONS, WORK, PAYLOAD, config, suite)

ROOT = Path(__file__).resolve().parents[1]
MODES = {
    'B0': 'Deep Sleep，关闭无线、相机和麦克风',
    'B1': 'CPU 空闲运行，关闭无线和相机',
    'B2': 'WiFi 在线，相机关',
    'B3': 'BLE 已连接，相机关',
    'B4': '持续取图，无无线连接',
    'B5': '持续取图，WiFi 在线不传图',
    'B6': '持续取图，WiFi 全速传图',
    'B7': '持续取图，WiFi 定时传图',
    'B8': '定时启停相机取单帧，WiFi 常连',
    'B9': '定时深睡唤醒，重连 WiFi 传单帧',
    'B10': '定时启停相机取单帧，BLE 常连',
    'B11': '持续取图，画面变化触发 WiFi 传图',
    'B12': '持续取图，BLE 定时传图',
    'B13': '定时轻睡眠，关闭无线、相机和麦克风',
    'B14': '定时轻睡唤醒，重连 WiFi 传单帧',
    'B15': '定时取单帧，关闭无线，--fps 设拍摄频率',
    'B16': '连续取图，BLE 连接并订阅，不上传',
}
HEADER = struct.Struct('<III')
REPLAY_FLAG = 1 << 31
R9_WIRE_DEFAULTS = dict(waitlow=0, exposure=0, cache=0, stride=1, replay=0)
R10_WIRE_DEFAULTS = dict(latency=0, btx=0, bsave=0, pace=0, bpool=0, fixed=0)
R11_WIRE_DEFAULTS = dict(brel=0, bnoeval=0)


def secret(key):
    source = (ROOT / 'firmware/PowerBench/secrets.h').read_text()
    match = re.search(r'^#define ' + key + r' "([a-f0-9]{48})"', source, re.M)
    if not match:
        raise ValueError(f'Missing {key} in local secrets.h')
    return match[1]


def local_address(host):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((host, 80))
        return sock.getsockname()[0]


class Frames:
    def __init__(self, host, run_id, expected=None, quick_ack=False, payload=0, save_flow=False,
                 stride=1, replay=0, fixed=0):
        self.host = host
        self.run_id = run_id
        self.count = self.total = self.last_seq = self.invalid = 0
        self.clients = set()
        self.expected = expected
        self.quick_ack = quick_ack
        self.arrivals = []
        self.stride, self.replay = stride, replay
        self.replayed = self.next_history = 0
        self.check_luma = False
        self.luma_sum = 0
        self.bad_jpeg = 0
        self.payload = payload
        self.fixed = fixed
        self.valid_vectors = 0
        self.magnitude = 0.0
        self.fields = [] if save_flow and payload == 2 else None
        if expected:
            from PIL import Image
            Image.preinit()
            self.open_image = Image.open

    def frame(self, seq, jpeg):
        now = time.monotonic()
        historical = bool(seq & REPLAY_FLAG)
        seq &= ~REPLAY_FLAG
        if (historical and (not self.next_history or seq != self.next_history) or
                not historical and (self.next_history or seq <= self.last_seq or
                                    self.stride > 1 and seq != self.last_seq + self.stride)):
            self.invalid += 1
            return
        if self.fixed:
            if seq != self.last_seq + 1 or jpeg != bytes([seq & 255]) * self.fixed:
                self.invalid += 1
                return
        elif self.payload:
            if (self.payload == 1 or seq < 2 or len(jpeg) != (1024 if self.payload == 4 else 512)
                    or (self.payload >= 3 and any(jpeg))):
                self.invalid += 1
                return
            if self.payload == 2:
                pairs = list(struct.iter_unpack('bb', jpeg))
                if any((x == -128) != (y == -128) for x, y in pairs):
                    self.invalid += 1
                    return
                for x, y in pairs:
                    if x != -128:
                        self.valid_vectors += 1
                        self.magnitude += math.hypot(x, y) / 4
                if self.fields is not None:
                    self.fields.append(dict(seq=seq, xy_q4=pairs))
        elif not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
            self.invalid += 1
            return
        elif self.expected:
            from io import BytesIO
            try:
                with self.open_image(BytesIO(jpeg), formats=['JPEG']) as image:
                    if image.size != self.expected:
                        raise ValueError('Unexpected JPEG dimensions')
                    image.load()
                    if self.check_luma:
                        # Keep only a scalar brightness check, never store frames.
                        from PIL.Image import Resampling
                        self.luma_sum += image.convert('L').resize((1, 1), Resampling.BOX).getpixel((0, 0))
            except (OSError, ValueError, SyntaxError):
                self.bad_jpeg += 1
                self.invalid += 1
                return
        self.arrivals.append(now)
        self.count += 1
        self.total += len(jpeg)
        if historical:
            self.replayed += 1
            self.next_history = seq + 1 if seq + 1 < self.last_seq - self.stride else 0
        else:
            self.last_seq = seq
            if self.replay and seq % (self.stride * self.replay) == 0:
                self.next_history = seq - 2 * self.stride + 1

    async def accept(self, reader, writer):
        self.clients.add(writer)
        try:
            if writer.get_extra_info('peername')[0] != self.host:
                return
            while True:
                data = await reader.readexactly(HEADER.size)
                key, seq, length = HEADER.unpack(data)
                if key == self.run_id and not seq and not length:
                    writer.write(bytes([0x06]))
                    await writer.drain()
                    continue
                if key != self.run_id or not 4 <= length <= 2_000_000:
                    self.invalid += 1
                    return
                jpeg = await reader.readexactly(length)
                if self.quick_ack and hasattr(socket, 'TCP_QUICKACK'):
                    writer.get_extra_info('socket').setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
                self.frame(seq, jpeg)
        except asyncio.IncompleteReadError as exc:
            self.invalid += bool(exc.partial)
        except ConnectionError:
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    def close(self):
        for writer in self.clients:
            writer.close()

    async def pull(self, port, start):
        while time.monotonic() < start:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, port), min(1, start - time.monotonic()))
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(.2)
                continue
            writer.write(struct.pack('<I', self.run_id))
            await self.accept(reader, writer)
            return


async def request(client, host, path, payload=None):
    async with client.request('GET' if payload is None else 'POST',
                              f'http://{host}/bench/{path}', data=payload,
                              allow_redirects=False) as response:
        if response.status not in (200, 202):
            raise RuntimeError(f'{path} HTTP {response.status}: {(await response.text())[:120]}')
        return await response.json()


async def wait_result(client, host, run_id):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            status = await request(client, host, 'status')
            if status.get('id') == run_id:
                return status
            raise RuntimeError(f'Board restarted without the expected result: {status}')
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            await asyncio.sleep(1)
    raise RuntimeError('No result after wake, check the board IP and WiFi')


def ble_issues(cfg, dev):
    """A submitted parameter request is not evidence that the peer accepted it."""
    reasons = []
    interval = cfg.get('interval')
    if not dev.get('ble_start_units') or not dev.get('interval_units'):
        reasons.append('ble_link_unconfirmed')
    if interval and interval != dev.get('ble_start_units', 0) * 1.25:
        reasons.append('ble_start_interval_mismatch')
    if interval and any(dev.get(k) != cfg.get('latency', 0)
                        for k in ('ble_start_latency', 'ble_latency')):
        reasons.append('ble_latency_mismatch')
    if dev.get('ble_updates') or any(dev.get(a) != dev.get(b) for a, b in (
            ('ble_start_units', 'interval_units'), ('ble_start_latency', 'ble_latency'),
            ('ble_start_timeout', 'ble_timeout'), ('ble_start_mtu', 'mtu'),
            ('ble_start_octets', 'ble_tx_octets'),
            ('ble_start_tx_phy', 'tx_phy'), ('ble_start_rx_phy', 'rx_phy'),
            ('ble_start_level', 'ble_level'))):
        reasons.append('ble_link_changed')
    if cfg.get('btx') and (dev.get('ble_power_rc') != 0 or any(
            dev.get(k) != cfg['btx'] for k in ('ble_start_level', 'ble_level'))):
        reasons.append('ble_power_mismatch')
    if cfg.get('phy') == 2:
        if dev.get('mtu') != 247:
            reasons.append('ble_mtu_mismatch')
        if dev.get('rx_phy') != 2:
            reasons.append('ble_rx_phy_mismatch')
        if dev.get('dle_rc'):
            reasons.append('ble_dle_request_failed')
        if dev.get('ble_tx_octets') and dev['ble_tx_octets'] != 251:
            reasons.append('ble_dle_mismatch')
        elif dev.get('revision', 0) >= 11 and not dev.get('ble_tx_octets'):
            reasons.append('ble_dle_unconfirmed')
    if dev.get('revision', 0) >= 11:
        if (cfg.get('bnoeval') or dev.get('ble_assess_available')) and (
                dev.get('ble_assess_init') != 1 - cfg.get('bnoeval', 0)):
            reasons.append('ble_assessment_unconfirmed')
        if cfg.get('brel') and not dev.get('ble_releases'):
            reasons.append('ble_release_unconfirmed')
    return reasons


def ble_arrival_metrics(cfg, frames, start):
    """PC completion relative to each nominal slot, including capture and host delay."""
    if (cfg['mode'] != 10 or cfg.get('work') or cfg.get('payload') or cfg.get('kbps')
            or cfg.get('batch', 1) != 1 or not frames.count or frames.invalid
            or frames.last_seq != frames.count):
        return {}
    offsets = [round((t - start) * 1000 - i * cfg['period'], 2)
               for i, t in enumerate(frames.arrivals)]
    ordered = sorted(offsets)
    return dict(ble_arrival_ms=offsets, ble_arrival_p95_ms=ordered[math.ceil(.95*len(offsets))-1],
                ble_arrival_max_ms=ordered[-1], ble_arrival_after_250=sum(v >= 250 for v in offsets))


def summarize(cfg, status, frames):
    duration = cfg['seconds']
    mode = cfg['mode']
    reasons = []
    if status['failure']:
        reasons.append(status['failure'])
    if status['mode'] != mode or status['id'] != frames.run_id:
        reasons.append('wrong_run')
    work, payload = cfg.get('work', 0), cfg.get('payload', 0)
    if work in (1, 3, 4) and status['captured']:
        reasons.append('unexpected_capture')
    if work not in (1, 3, 4) and mode >= 4 and mode != 13 and not status['captured']:
        reasons.append('no_frames_captured')
    if work and (status['sent'] or frames.count):
        reasons.append('unexpected_upload')
    if not work and (mode in WIFI_DATA or mode in (10, 12)) and not frames.count:
        reasons.append('no_frames_received')
    if status['sent'] != frames.count or status.get('payload_bytes', status.get('jpeg_bytes')) != frames.total or frames.invalid:
        reasons.append('transfer_mismatch')
    controls = {'work': 0, 'payload': 0, 'depth': 4, 'gate': 0, 'pm': 0}
    if status.get('revision', 0) >= 8:
        controls.update(active=0, batch=1, group=1)
    if status.get('revision', 0) >= 9:
        controls.update(R9_WIRE_DEFAULTS)
    if status.get('revision', 0) >= 10:
        controls.update(R10_WIRE_DEFAULTS)
        if mode == 10:
            reasons.extend(ble_issues(cfg, status))
    if status.get('revision', 0) >= 11:
        controls.update(R11_WIRE_DEFAULTS)
    if status.get('revision', 0) >= 12:
        controls.update(mic=0, apb=0)
    if cfg.get('pm') and cfg.get('mic'):
        # A partial block at either gate edge is normal. Exclude broken
        # streams even if the image counts and the PM counters look good.
        if abs(status.get('mic_samples', 0) - 16000*duration) > max(640, 160*duration):
            reasons.append('mic_sample_count')
        if status.get('mic_errors') != 0 or status.get('mic_overflows') != 0:
            reasons.append('mic_read_or_overflow')
        if not status.get('mic_changing'):
            reasons.append('mic_flat')
    stride, replay = cfg.get('stride', 1), cfg.get('replay', 0)
    if cfg.get('cache'):
        count = status.get('cached', 0)
        if (status.get('cache_miss') or not 0 < count <= status['captured'] or
                status.get('oldest') != status['captured'] - count + 1 or
                not 0 < status.get('cache_used', 0) <= cfg['cache'] * 1024):
            reasons.append('history_invalid')
    if cfg.get('waitlow') and (not status['captured'] or
            status.get('low_starts') != status['captured'] or status.get('low_ends') != status['captured']):
        reasons.append('wait_clock_unconfirmed')
    if stride > 1:
        target_captures = math.ceil(duration*1000/cfg['period'])
        live = target_captures // stride
        backfill = live // replay * (stride - 1) if replay else 0
        if status['captured'] != target_captures:
            reasons.append('capture_count')
        if frames.count - frames.replayed != live:
            reasons.append('below_send_target')
        if frames.replayed != backfill or frames.next_history or status.get('replayed') != backfill:
            reasons.append('replay_count')
    if status.get('revision', 0) >= 7 and any(status.get(k) != cfg.get(k, default)
                                             for k, default in controls.items()):
        reasons.append('control_mismatch')
    count_bursts = ((mode == 8 and status.get('revision', 0) >= 8) or
                    (mode == 10 and status.get('revision', 0) >= 10))
    if count_bursts and not work and cfg.get('pipe'):
        sent = status.get('sent', 0)
        # A capture group flushes even its first short motion batch. Count
        # capture groups there, and payload batches for uniform acquisition.
        n = status['captured'] if cfg.get('group', 1) > 1 and payload >= 2 and sent else sent
        expected = sent - frames.replayed if replay else math.ceil(n / cfg.get('batch', 1))
        if status.get('bursts') != expected:
            reasons.append('burst_count')
    if status.get('oversize'):
        reasons.append('oversize')
    if payload == 2:
        if status.get('flows') != status['captured'] - 1:
            reasons.append('flow_count')
        if frames.count and frames.valid_vectors != status.get('valid_vectors'):
            reasons.append('flow_vector_mismatch')
    if cfg.get('pm') and not (cfg.get('apb') or cfg.get('mic')) and not status.get('sleep_us'):
        reasons.append('sleep_unconfirmed')
    if cfg.get('pm') and (cfg.get('apb') or cfg.get('mic')) and status.get('sleep_us'):
        reasons.append('sleep_during_apb_lock')
    if status.get('cutoff'):
        reasons.append('transfer_at_deadline')
    if status.get('queue_drops'):
        reasons.append('queue_drop')
    if frames.bad_jpeg:
        reasons.append('jpeg_decode_or_size')
    if cfg.get('phy') and status.get('tx_phy') != cfg['phy']:
        reasons.append('ble_phy_mismatch')
    if status.get('ack_errors'):
        reasons.append('wifi_ack_timeout' if cfg.get('ps') == 3 else 'close_ack_timeout')
    if status['errors'] or status['missed']:
        reasons.append('device_errors_or_missed_periods')
    vsync_fps = (1000 * status['vsync'] / status['gate_ms']
                 if status.get('gate_ms') else None)
    if cfg.get('sensor'):
        target = cfg['sensor'] / 1000
        if vsync_fps is None or abs(vsync_fps - target) > max(1.1/duration, target * .05):
            reasons.append('sensor_rate_mismatch')
    if stride == 1 and not work and mode in (7, 8, 10, 12) and not cfg.get('kbps') and frames.count < (
            math.floor(duration*1000/cfg['period']) - int(payload >= 2)):
        reasons.append('below_send_target')
    if cfg.get('kbps') and frames.total > cfg['kbps'] * duration * 125:
        reasons.append('over_budget')
    if (mode == 15 or work == 2) and work not in (1, 4) and status['captured'] < math.floor(duration*1000/cfg['period']):
        reasons.append('below_capture_target')
    if cfg.get('interval') and cfg['interval'] != status.get('interval_units', 0) * 1.25:
        reasons.append('ble_interval_mismatch')
    is_jpeg = not payload and not cfg.get('fixed')
    result = dict(config=cfg, device=status, received=frames.count, received_bytes=frames.total,
                sensor_fps=vsync_fps, jpeg_bytes_mean=frames.total/frames.count if frames.count and is_jpeg else None,
                invalid=frames.invalid, read_fps=status['captured']/duration,
                receive_fps=frames.count/duration, jpeg_mbps=frames.total*8/duration/1e6 if is_jpeg else 0,
                issues=reasons)
    if stride > 1:
        result.update(live_received=frames.count - frames.replayed, history_received=frames.replayed)
    if frames.check_luma and frames.count:
        result['mean_luma'] = round(frames.luma_sum / frames.count, 2)
    if frames.valid_vectors:
        result['flow_mean_px'] = frames.magnitude / frames.valid_vectors
    if frames.fields is not None:
        result['flow_fields'] = frames.fields
    return result


async def measure(client, args, cfg):
    mode = cfg['mode']
    run_id = secrets.randbelow(2147483647) + 1
    verify = mode in (8, 10) and cfg.get('off') == 3
    payload = cfg.get('payload', 0)
    fixed = cfg.get('fixed', 0)
    frames = Frames(args.host, run_id, DIMENSIONS[cfg['vga']] if verify and not (payload or fixed) else None,
                    cfg.get('pipe'), payload, args.save_flow, cfg.get('stride', 1), cfg.get('replay', 0), fixed)
    frames.check_luma = bool(frames.expected and args.action == 'sweep'
                             and args.modes[0] in (*CAMERA_SUITES, *MIC_SUITES))
    port = (args.port or 18090) if cfg.get('pull') else 0
    monitor = None
    stop = asyncio.Event()
    ble_task = None
    central = None
    central_log = {}
    async with AsyncExitStack() as stack:
        if mode in WIFI_DATA and not cfg.get('pull'):
            server = await asyncio.start_server(frames.accept, local_address(args.host), args.port)
            port = server.sockets[0].getsockname()[1]
            await stack.enter_async_context(server)
            stack.callback(frames.close)
            stack.callback(server.close)
        if mode in BLE:
            import bleak  # fail before submitting the job if the optional extra is missing
            from .ble import receive
        if args.ppk:
            from serial.tools.list_ports import comports
            from .ppk import Monitor
            port_path = os.path.realpath(args.ppk)
            if not any(p.device == port_path and (p.vid, p.pid) == (0x1915, 0xc00a)
                       for p in comports()):
                raise ValueError(f'Not a PPK2 data port: {args.ppk}')
            monitor = Monitor(args.ppk, args.voltage)
            await asyncio.to_thread(monitor.start)
            stack.push_async_callback(asyncio.to_thread, monitor.stop)
        t0 = time.monotonic()
        wall = time.time()
        ack = await request(client, args.host, 'run', dict(cfg, id=run_id, port=port))
        t1 = time.monotonic()
        if ack.get('id') != run_id:
            raise RuntimeError('Wrong acknowledgement')
        start = (t0 + t1)/2 + ack['lead_ms']/1000
        end = start + cfg['seconds']
        # The board aligns equal-rate transfers to the next frame after the gate.
        # Keep the receiver live until the maximum possible offset has elapsed.
        aligned = mode in (7, 12) and cfg.get('sensor',0) * cfg['period'] == 1_000_000
        extra = cfg['period']/1000 + .2 if aligned else 0
        if cfg.get('pull'):
            stream = asyncio.create_task(frames.pull(port, start))
            stack.push_async_callback(asyncio.wait_for, stream, 2)
            stack.callback(frames.close)
        if mode in BLE:
            method = getattr(args, 'ble_central', 'off')
            if mode == 10 and cfg.get('interval') and method != 'off':
                central_log.update(method=method, submitted=False)
                central = (cfg, method, start, central_log)
            ble_task = asyncio.create_task(receive(f'PowerBench-{run_id:08x}', mode != 3,
                                                   stop, frames.frame, central))
        print(f"B{mode} id={run_id}, start in {ack['lead_ms']/1000:g}s, "
              f"duration {cfg['seconds']}s", flush=True)
        try:
            await asyncio.sleep(max(0, start-time.monotonic()))
            print(datetime.now().isoformat(timespec='milliseconds'),
                  'START (waiting for frame)' if aligned else 'START', flush=True)
            await asyncio.sleep(max(0, end-time.monotonic()))
            print(datetime.now().isoformat(timespec='milliseconds'),
                  'END (nominal)' if aligned else 'END', flush=True)
            await asyncio.sleep(extra + (2.0 if mode in WIFI_DATA else 0.5))
        finally:
            stop.set()
            if ble_task is not None:
                await asyncio.wait_for(ble_task, 5)
    status = await wait_result(client, args.host, run_id)
    offset = status.get('align_ms', 0)/1000
    start += offset
    end += offset
    result = summarize(cfg, status, frames)
    if verify:
        result.update(ble_arrival_metrics(cfg, frames, start))
    if central:
        result['ble_central'] = central_log
        if not central_log['submitted']:
            result['issues'].append('ble_central_failed')
    if verify and not cfg.get('work'):
        if not payload and not fixed:
            result['decoded'] = frames.count
            result['bad_jpeg'] = frames.bad_jpeg
        result['late_frames'] = sum(t > end for t in frames.arrivals)
        if frames.arrivals:
            result['last_arrival_vs_end_ms'] = round((frames.arrivals[-1] - end) * 1000, 2)
        if result['late_frames']:
            result['issues'].append('late_frames')
        result['max_gap_ms'] = round(1000 * max((b-a for a, b in zip(
            frames.arrivals, frames.arrivals[1:])), default=0), 2)
    result['start_epoch_s'] = wall + (start - t0)
    result['ack_ms'] = round((t1 - t0)*1000, 2)
    if monitor:
        power = result['power'] = monitor.summary(start, end)
        power['voltage_v'] = args.voltage
        if mode not in WAKE:
            # Exclude setup and wake spikes from a second, steady-state estimate.
            result['steady_power'] = monitor.summary(start + 1, end - 1)
        if (power['errors'] or not power['sample_count'] or not power['complete_start']
                or not power['complete_end'] or abs(power['duration_s'] - cfg['seconds']) > max(.25, cfg['seconds'] * .05)):
            result['issues'].append('incomplete_power_window')
        elif frames.count:
            power['joules_per_received_frame'] = power['energy_j']/frames.count
    return result


async def main(args, configs):
    async with aiohttp.ClientSession(headers={'X-Bench-Token': secret('BENCH_TOKEN')},
                                     timeout=aiohttp.ClientTimeout(total=5)) as client:
        status = await request(client, args.host, 'status')
        if args.action == 'status':
            print(json.dumps(status, indent=2))
            return
        if status.get('protocol') != 1 or status['ota']:
            raise RuntimeError('Incompatible firmware or active OTA window')
        if args.action == 'ota':
            from .ota import update
            await update(client, args.host, status, request, secret, local_address, args.pm_build)
            return
        total = len(configs)
        configs = configs[args.start_case-1:args.end_case]
        if status.get('revision', 1) < 2:
            raise RuntimeError('Upgrade PowerBench with ota before running new profiles')
        if status.get('revision', 1) < 3 and any(
                c['mode'] >= 15 or c['off'] == 3 or c['vga'] == 2 or c['listen'] or
                c['xclk'] != 20 or c['pll'] != 1 or c['gap'] != 4 or c['interval']
                for c in configs):
            raise RuntimeError('Upgrade PowerBench to revision 3 with ota before using eco controls')
        if status.get('revision', 1) < 4 and any(c['ps'] == 3 for c in configs):
            raise RuntimeError('Upgrade PowerBench to revision 4 with ota before using burst')
        if status.get('revision', 1) < 5 and any(
                c['pipe'] or c['phy'] or c['vga'] == 3 for c in configs):
            raise RuntimeError('Upgrade PowerBench to revision 5 for pipeline, 2M PHY or 384x384')
        if status.get('revision', 1) < 6 and any(c['pull'] for c in configs):
            raise RuntimeError('Upgrade PowerBench to revision 6 for WiFi pull mode')
        if status.get('revision', 1) < 7 and any(
                c['work'] or c['payload'] or c['gate'] or c['pm'] or c['depth'] != 4 for c in configs):
            raise RuntimeError('PowerBench revision 7 is required')
        if status.get('revision', 1) < 8 and any(
                c.get('active') or c.get('batch', 1) != 1 or c.get('group', 1) != 1 for c in configs):
            raise RuntimeError('PowerBench revision 8 is required for active, batch or group')
        camera_suite = args.action == 'sweep' and args.modes[0] in CAMERA_SUITES
        if status.get('revision', 1) < 9 and (camera_suite or any(
                c.get(k, default) != default for c in configs for k, default in R9_WIRE_DEFAULTS.items())):
            raise RuntimeError('PowerBench revision 9 required for camera and history experiments')
        ble_suite = args.action == 'sweep' and args.modes[0] in BLE_SUITES
        mic_suite = args.action == 'sweep' and args.modes[0] in MIC_SUITES
        if status.get('revision', 1) < 12 and (mic_suite or any(
                c.get('apb') or c.get('work') == 4 or (c.get('mic') and c.get('pm')) for c in configs)):
            raise RuntimeError('PowerBench revision 12 required for PM microphone experiments')
        r11_suite = ble_suite and args.modes[0] in BLE_R11
        if status.get('revision', 1) < 11 and (r11_suite or any(
                c.get(k) for c in configs for k in R11_WIRE_DEFAULTS)):
            raise RuntimeError('PowerBench revision 11 required for BLE wake experiments')
        need_assessment = any(c.get('bnoeval') for c in configs) or (r11_suite and args.modes[0] == 'blewake')
        if need_assessment and not status.get('ble_assess_available'):
            raise RuntimeError('BLE channel assessment control requires the R11 PM build')
        if status.get('revision', 1) < 10 and (ble_suite or any(
                c.get('work') == 3 or c.get('interval', 0) > 100 or
                (c['mode'] == 10 and c.get('batch', 1) > 1) or
                any(c.get(k) for k in R10_WIRE_DEFAULTS) for c in configs)):
            raise RuntimeError('PowerBench revision 10 required for BLE experiments and fixed payloads')
        if any(c['pm'] for c in configs) and not status.get('pm_available'):
            raise RuntimeError('Automatic Light Sleep requires the PM + tickless IDF build')
        if any(c.get('active') for c in configs):
            if not status.get('pm_available'):
                raise RuntimeError('WiFi active time requires the PM + tickless IDF build')
            if not status.get('active_available'):
                raise RuntimeError('WiFi active time requires active_available firmware')
        output = Path(args.output)
        output.parent.mkdir(exist_ok=True, parents=True)
        print(f'Results: {output}', flush=True)
        with output.open('a', encoding='utf8') as file:
            for index, cfg in enumerate(configs, args.start_case):
                print(f"[{index}/{total}] {cfg}", flush=True)
                row = {'time': datetime.now().astimezone().isoformat(), 'host': args.host,
                       'config': cfg, 'case': index, 'suite': args.action if args.action == 'run' else args.modes[0]}
                try:
                    row.update(await measure(client, args, cfg))
                except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
                    row['issues'] = [f'{type(exc).__name__}: {exc}']
                    raise
                finally:
                    print(json.dumps(row, ensure_ascii=False), file=file, flush=True)
                    print(json.dumps({k: v for k, v in row.items() if k not in ('flow_fields', 'ble_arrival_ms')},
                                     ensure_ascii=False), flush=True)
                if ble_suite and cfg['mode'] == 10 and 'device' in row:
                    d = row['device']
                    print(f"#{index} BLE 请求 {cfg['interval']} ms / latency {cfg.get('latency', 0)}，"
                          f"实际 {d['interval_units']*1.25:g} ms / latency {d['ble_latency']}，"
                          f"PHY {d['tx_phy']}M/{d['rx_phy']}M，"
                          f"轻睡 {d['sleep_us']/(cfg['seconds']*10000):.1f}%，"
                          f"接收 {row['received']}，{' | '.join(row['issues']) or 'OK'}", flush=True)
                if row['issues'] and not args.keep_going:
                    raise RuntimeError('Check issues before continuing, or use --keep-going')


def cli():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--host', default=os.getenv('POWERBENCH_HOST', '10.181.198.111'))
    p.add_argument('action', choices=['list', 'status', 'run', 'sweep', 'ota'])
    p.add_argument('modes', nargs='*', metavar='MODE|SUITE')
    p.add_argument('--seconds', default=60, type=int)
    p.add_argument('--fps', '--send-fps', default=1.0, type=float, help='B7/B8/B10/B12 upload fps, B15 capture fps')
    p.add_argument('--sensor-fps', default=0.0, type=float, help='Continuous OV3660 fps, 0 = native')
    p.add_argument('--max-kbps', default=0, type=int, help='JPEG payload cap, decimal kbit/s')
    p.add_argument('--cpu-mhz', default=240, type=int, choices=[80, 160, 240])
    p.add_argument('--idle-mhz', type=int, choices=[80, 160, 240], help='B8/B10/B15 idle frequency')
    p.add_argument('--camera-off', choices=OFF, default='default')
    p.add_argument('--sizes', default='qvga,vga', help='sweep grid only')
    p.add_argument('--qualities', default='10,25')
    p.add_argument('--sensor-rates', default='1,5')
    p.add_argument('--send-rates', default='0.5,1')
    p.add_argument('--budgets', default='0')
    p.add_argument('--wake-seconds', default=10, type=int, help='B9/B14 wake period')
    p.add_argument('--size', default='vga', choices=SIZES)
    p.add_argument('--quality', type=int, default=10)
    p.add_argument('--threshold', type=int, default=12, help='B11 luminance change')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--wifi-sleep', action=argparse.BooleanOptionalAction, default=False)
    group.add_argument('--wifi-ps', choices=PS)
    p.add_argument('--listen-interval', type=int, choices=range(1,11), help='Beacon periods, max PS only')
    p.add_argument('--xclk-mhz', type=int, choices=[10,16,20], default=20)
    p.add_argument('--pll-div', type=int, choices=[1,2], default=1)
    p.add_argument('--ble-gap-ms', type=int, choices=range(11), default=4, help='0 uses queue backpressure')
    p.add_argument('--pipeline', action='store_true', help='B8/B10 retain, asynchronous PSRAM queue')
    p.add_argument('--queue-depth', type=int, choices=range(1,17), default=4)
    p.add_argument('--wifi-active-ms', type=int, default=0,
                   help='B8 min/max WiFi active time in ms (0 SDK default, 8..60 explicit)')
    p.add_argument('--batch-frames', type=int, choices=range(1,17), default=1,
                   help='B8/B10 retain pipeline upload batch size')
    p.add_argument('--group-frames', type=int, choices=range(1,17), default=1,
                   help='B8/B15 retain clustered capture size')
    p.add_argument('--work', choices=WORK, default='full', help='standby = no capture, connected = no upload')
    p.add_argument('--payload', choices=PAYLOAD, default='jpeg')
    p.add_argument('--save-flow', action='store_true', help='Include received 16x16 vectors in JSONL')
    p.add_argument('--gate-xclk', action='store_true')
    p.add_argument('--auto-sleep', action='store_true')
    p.add_argument('--wait-low', action='store_true', help='Allow 80 MHz during camera DMA, inhibit sleep until ready')
    p.add_argument('--exposure', choices=EXPOSURES, default='auto',
                   help='Auto, 10 warmup frames, freeze exposure and gain, or halve frozen exposure')
    p.add_argument('--cache-kib', type=int, default=0, help='PSRAM JPEG history, 0 or 128..4096 KiB')
    p.add_argument('--send-every', type=int, default=1, help='Send every Nth captured JPEG, 1..16')
    p.add_argument('--replay-every', type=int, default=0, help='Backfill the prior interval every K live sends, 2..60')
    p.add_argument('--pm-build', action='store_true', help='ota only: use firmware/idf build')
    p.add_argument('--start-case', type=int, default=1)
    p.add_argument('--end-case', type=int)
    p.add_argument('--ble-phy', type=int, choices=(0, 2), default=0, help='0 auto, 2 request 2M PHY and DLE')
    p.add_argument('--ble-interval-ms', type=int, choices=[0, *range(10,201,5)], default=0)
    p.add_argument('--ble-latency', type=int, choices=range(32), default=0,
                   help='B10 peripheral latency in connection events, requires an interval')
    p.add_argument('--ble-tx-dbm', type=int, choices=range(-12,10,3), help='B10 connection TX power')
    p.add_argument('--ble-send-sleep', action='store_true', help='Allow modem sleep during BLE enqueue')
    p.add_argument('--ble-no-assess', action='store_true', help='B10 disable local channel assessment at init')
    p.add_argument('--ble-release-cpu', action='store_true', help='B10 release capture CPU lock before TX drains')
    p.add_argument('--ble-large-mbuf', action='store_true', help='Allocate notifications from the larger NimBLE pool')
    p.add_argument('--ble-pace', type=int, choices=(0, 2, 4, 8, 16), default=0,
                   help='Yield 1 ms every N notifications, 0 for backpressure only')
    p.add_argument('--fixed-bytes', type=int, default=0, help='B8/B10 fixed test bytes per capture, 512..16384')
    p.add_argument('--ble-central', choices=('off', 'hci', 'sudo'), default='off',
                   help='Optional Linux B10 per-link hcitool lecup, sudo uses sudo -n for that command only')
    p.add_argument('--mic', action=argparse.BooleanOptionalAction, default=False)
    p.add_argument('--apb-lock', action='store_true', help='PM reference with APB lock and microphone off')
    p.add_argument('--tx-dbm', type=float, choices=[2, 5, 7, 8.5, 11, 13, 15, 17, 18.5, 19, 19.5], default=19.5)
    p.add_argument('--port', type=int, default=0, help='Local TCP port, 0 for automatic')
    p.add_argument('--wifi-pull', action='store_true', help='B8 PC initiates TCP to ESP32 (default port 18090)')
    p.add_argument('--ppk', help='PPK2 data port, optional, already configured')
    p.add_argument('--voltage', type=float, help='Measured supply voltage in volts')
    p.add_argument('--output', default=datetime.now().strftime('power-results/%Y%m%d-%H%M%S.jsonl'))
    p.add_argument('--keep-going', action='store_true')
    p.add_argument('--dry-run', action='store_true', help='Print configurations only')
    args = p.parse_args()
    if args.action == 'list':
        for name, description in MODES.items():
            print(f'{name:>3}  {description}')
        return
    try:
        args.host = str(ipaddress.IPv4Address(args.host))
        if args.pm_build and args.action != 'ota':
            p.error('--pm-build requires ota')
        if args.action == 'sweep' and (len(args.modes) != 1 or args.modes[0] not in SUITES):
            p.error('sweep requires one of: ' + ', '.join(SUITES))
        if (args.action in ('run','sweep')) != bool(args.modes):
            p.error('Only run takes modes, e.g. run B5 B7')
        modes = [] if args.action == 'sweep' else [s.upper() for s in args.modes]
        if modes == ['ALL']:
            modes = [f'B{i}' for i in range(12)]  # preserve original benchmark
        if any(s not in MODES for s in modes):
            p.error('Use B0..B16 or all')
        if not (3 <= args.seconds <= 3600 and 5 <= args.wake_seconds <= 3600
                and 0.001 <= args.fps <= 20 and 6 <= args.quality <= 50
                and 1 <= args.threshold <= 255 and (not args.port or 1024 <= args.port <= 65535)):
            p.error('Check seconds (3..3600), wake-seconds (5..3600), fps (0.001..20), '
                    'quality (6..50), threshold (1..255), port (1024..65535)')
        if args.ppk and (not args.voltage or not math.isfinite(args.voltage) or args.voltage <= 0):
            p.error('--ppk requires --voltage V')
        configs = (suite(args, args.modes[0]) if args.action == 'sweep'
                   else [config(args, label) for label in modes])
        if args.action in ('sweep', 'run') and not 1 <= args.start_case <= (
                len(configs) if args.end_case is None else args.end_case) <= len(configs):
            p.error('Check case range')
        if args.dry_run:
            print(json.dumps(configs[args.start_case-1:args.end_case]))
            return
        asyncio.run(main(args, configs))
    except (ValueError, RuntimeError, OSError, ImportError, aiohttp.ClientError) as exc:
        p.exit(1, f'{type(exc).__name__}: {exc}\n')


if __name__ == '__main__':
    cli()
