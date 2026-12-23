"""Interactive position check followed by a fixed WiFi or BLE comparison."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
from datetime import datetime
import json
from math import ceil
from pathlib import Path
from statistics import median
import subprocess
import sys
from threading import Event

from .peer import record
from .profiles import BLE_R11, CAMERA_SUITES, EXPOSURES, MIC_SUITES, SIZES, WIFI_DATA, WORK


POSITION_HINTS = {
    'miccheck': '离线不拍照，先检查麦克风约 16000 Hz，无溢出和读取异常。',
    'micwifi': 'WiFi 4 fps 逐张传，麦克风关，参考 130 mW，收齐 240 张。',
    'micble': 'BLE 4 fps 逐张传，麦克风关，参考 234 mW，核对 2M 和 15 ms / L15。',
    'placement': '上次约 205 mW（5 V 时约 41 mA），收齐 240 张。',
    'scaling': '上次约 129 mW。',
    'linkscale': '上次约 129 mW。',
    'batch': '4 fps 逐帧约 129–131 mW（5 V 时约 26 mA），收齐 240 张。',
    'bletx': ('BLE 4 fps，15 ms / latency 15，上次约 261 mW（5 V 时约 52 mA）。'
              '检查 240/240、实际连接参数和异常。光照和帧大小也会影响功耗。'),
    **dict.fromkeys(BLE_R11, 'BLE 1 fps，检查 60/60、2M、实际间隔和异常。'
                    '上次 15 ms / latency 15、+3 dBm、8 KiB 约 110 mW（5 V 下约 22 mA）。'),
    **dict.fromkeys(CAMERA_SUITES, '4 fps 逐张上传参考约 130–135 mW（5 V 时约 26–27 mA），收齐 240 张。'),
}


def link_summary(path, row):
    start = row['start_epoch_s']
    end = start + row['config']['seconds']
    rates, signals = [], []
    previous = None
    with path.open() as stream:
        for point in csv.DictReader(stream):
            value = point['rx_bytes']
            current = int(value) if value else None
            if (current is not None and previous is not None and current-previous >= 1000
                    and start <= datetime.fromisoformat(point['time']).timestamp() < end):
                if point['rx_Mbps']:
                    rates.append(float(point['rx_Mbps']))
                if point['rx_signal_dBm']:
                    signals.append(float(point['rx_signal_dBm']))
            previous = current
    if not rates:
        return '未采到热点接收速率，请检查热点接口和板子 MAC'
    signal = f'，信号 {median(signals):g} dBm' if signals else ''
    return f'热点收图时速率中位数 {median(rates):g} Mbps{signal}，速率样本 {len(rates)} 个'


def describe(cfg):
    work = WORK[cfg['work']]
    if cfg['mode'] == 15:
        state = f'B15 {work}（离线）'
        link = 'WiFi 关，无active/listen，无管线'
    elif cfg['mode'] == 10:
        state = f'B10 BLE {work}'
        tx = f"{cfg['btx'] * 3 - 24:+d} dBm" if cfg.get('btx') else '默认功率'
        link = f"{cfg['interval']} ms / latency {cfg.get('latency', 0)}，{tx}"
        if cfg.get('fixed'):
            link += f"，定长 {cfg['fixed']} B"
        elif cfg['work'] == 2:
            link += '，拍不传'
        if cfg.get('bnoeval'):
            link += '，关闭本地信道评估'
        if cfg.get('brel'):
            link += '，提前释放 CPU 锁'
        if cfg.get('bsave'):
            link += '，发送时允许省电'
        if cfg.get('pace'):
            link += f"，每 {cfg['pace']} 片让出 1 ms"
        if cfg.get('bpool'):
            link += '，大缓冲块'
    else:
        state = f"B{cfg['mode']} {work}"
        if cfg['work'] == 2:
            state += '（拍不传）'
        ps = ('WiFi 关', 'MIN', 'MAX', 'BURST')[cfg['ps']]
        if cfg['ps']:
            active = f"{cfg['active']} ms" if cfg['active'] else '默认 50 ms'
            link = f"{cfg['tx']/4:g} dBm，{ps} {active}"
            if cfg['listen']:
                link += f" 监听{cfg['listen']}"
        else:
            link = f"{cfg['tx']/4:g} dBm，{ps}"
        link += f"，管线/队列{cfg['depth']}" if cfg['pipe'] else '，无管线'
    cpu = cfg.get('cpu', 240)
    idle = cfg.get('idle', cpu)
    clock = f'CPU{cpu}/{idle}' if idle != cpu else f'CPU{cpu}'
    waitlow = '开' if cfg.get('waitlow') else '关'
    exposure = EXPOSURES[cfg.get('exposure', 0)]
    cache = f"缓存{cfg['cache']} KiB" if cfg.get('cache') else '无缓存'
    stride = f"上传步长{cfg.get('stride', 1)}"
    replay = f"补帧{cfg['replay']}" if cfg.get('replay') else '补帧关'
    gate = '开' if cfg['gate'] else '关'
    sleep = '开' if cfg['pm'] else '关'
    cadence = '不拍照' if cfg['work'] in (1, 3, 4) else f"{1000/cfg['period']:g} fps"
    audio = '麦克风开' if cfg.get('mic') else '麦克风关'
    if cfg.get('apb'):
        audio += '，仅持有 APB 锁'
    if cfg.get('fixed') and cfg['mode'] == 8:
        link += f"，定长 {cfg['fixed']} B"
    return (f"{state}，{cadence}，{SIZES[cfg['vga']]} Q{cfg['quality']}，{audio}，"
            f"{clock}，等帧降频{waitlow}，曝光{exposure}，{cache}，{stride}，{replay}，"
            f"{link}，{cfg['batch']} 张/批 {cfg['group']} 张/组，gate{gate}，轻睡{sleep}")


def expected_received(cfg):
    n = ceil(cfg['seconds'] * 1000 / cfg['period'])
    stride = cfg.get('stride', 1)
    live = n // stride
    replay = cfg.get('replay', 0)
    return live + (live // replay * (stride - 1) if replay else 0)


def expects_upload(cfg):
    return cfg.get('work', 0) == 0 and cfg['mode'] in WIFI_DATA


def case_summary(cfg, row):
    dev = row.get('device') or {}
    sleep = dev.get('sleep_us', 0)/cfg['seconds']/10000
    issues = ', '.join(row.get('issues', [])) or '无'
    audio = ''
    if cfg.get('mic'):
        audio = (f"，麦克风 {dev.get('mic_samples', 0)/cfg['seconds']:.1f} Hz，"
                 f"读错 {dev.get('mic_errors', '?')}，溢出 {dev.get('mic_overflows', '?')}")
    if cfg['mode'] == 15 or cfg.get('work', 0) != 0:
        kind = '离线' if cfg['mode'] == 15 else '拍不传'
        return (f"拍摄 {dev.get('captured', 0)} 张（{kind}），轻睡 {sleep:.1f}%，"
                f"异常 {issues}{audio}")
    target = expected_received(cfg)
    gap = row.get('max_gap_ms')
    gap_text = f'{gap:.0f} ms' if gap is not None else '未知'
    summary = (f"实收 {row.get('received', 0)}/{target}，轻睡 {sleep:.1f}%，"
               f"最大收包间隔 {gap_text}，异常 {issues}")
    if cfg['mode'] == 10 and dev.get('interval_units'):
        def signal(key):
            value = dev.get(key)
            return '未知' if value in (None, 127) else str(value)
        summary += f"，RSSI 首尾 {signal('ble_rssi_start')} → {signal('ble_rssi_end')} dBm"
        if 'ble_arrival_p95_ms' in row:
            summary += f"，收齐 p95 {row['ble_arrival_p95_ms']:.1f} ms"
        if cfg.get('brel'):
            summary += f"，释放时仍有发送任务 {dev.get('ble_busy_releases', 0)} 次"
        if row.get('jpeg_bytes_mean') is not None:
            summary += f"，平均 {row['jpeg_bytes_mean']/1000:.2f} kB/张"
        if dev.get('captured') and 'active_ms' in dev:
            summary += f"，采集活跃 {dev['active_ms']/dev['captured']:.1f} ms/张"
    return summary + audio


@contextmanager
def ap_monitor(args, path, enabled):
    if not enabled:
        yield None
        return
    stop = Event()
    with path.open('w', newline='') as stream, ThreadPoolExecutor(1) as pool:
        monitor = pool.submit(record, args.interface, args.mac, stream, stop)
        try:
            yield monitor
        finally:
            stop.set()
            monitor.result()


def run_cases(args, directory, first, last, plan):
    directory.mkdir(parents=True, exist_ok=False)
    path = directory/'ap.csv'
    print(directory, flush=True)
    with ap_monitor(args, path, any(c['mode'] == 8 for c in plan[first-1:last])) as monitor:
        for index in range(first, last+1):
            if monitor and monitor.done():
                monitor.result()
            cfg = plan[index-1]
            print(f"[{index}/{len(plan)}] {describe(cfg)}", flush=True)
            out = directory/'all.jsonl'
            command = [*args.command, '--start-case', str(index), '--end-case', str(index),
                       '--keep-going', '--output', str(out)]
            # Keep the existing benchmark CLI's START/END markers and raw logs.
            with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
                for line in process.stdout:
                    if not line.startswith(('Results:', '[', '{')):
                        print(line.rstrip(), flush=True)
                if process.wait():
                    raise SystemExit(f'第 {index} 组中断，已保留日志 {out}')
            if monitor and monitor.done():
                monitor.result()
            row = json.loads(out.read_text().splitlines()[-1])
            print(case_summary(cfg, row), flush=True)
            if expects_upload(cfg):
                print(link_summary(path, row), flush=True)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='10.42.0.96')
    parser.add_argument('--interface', default='wlp0s20f3')
    parser.add_argument('--mac', default='10:b4:1d:e8:0e:98')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--start-case', type=int, help='正式组续测，跳过位置检查')
    parser.add_argument('--end-case', type=int, help='最后一组正式测试编号')
    parser.add_argument('--ble-central', choices=('off', 'hci', 'sudo'), default='off')
    parser.add_argument('--ble-no-assess', action='store_true')
    parser.add_argument('--ble-release-cpu', action='store_true')
    parser.add_argument('--ble-send-sleep', action='store_true')
    parser.add_argument('--ble-interval-ms', type=int)
    parser.add_argument('--ble-latency', type=int)
    parser.add_argument('--suite', choices=tuple(POSITION_HINTS), default='placement',
                        help='固定测试套件（默认 placement）')
    args = parser.parse_args()
    args.command = [sys.executable, '-m', 'power_benchmark', 'sweep', args.suite,
                    '--seconds', '60', '--host', args.host]
    if args.suite == 'bletx':
        args.command.extend(['--ble-interval-ms', '15', '--ble-latency', '15'])
    if args.ble_central != 'off':
        if args.suite not in (*BLE_R11, 'bletx', 'micble'):
            parser.error('--ble-central 仅用于 BLE 实验')
        args.command.extend(['--ble-central', args.ble_central])
    if args.ble_no_assess:
        if args.suite not in ('blegap', 'blepm', 'bleverify'):
            parser.error('--ble-no-assess 适用于 blegap、blepm、bleverify')
        args.command.append('--ble-no-assess')
    if args.ble_interval_ms is not None or args.ble_latency is not None:
        if args.suite not in ('blepm', 'bleverify') or not args.ble_interval_ms or args.ble_latency is None:
            parser.error('blepm 和 bleverify 可同时指定 --ble-interval-ms 和 --ble-latency')
        args.command.extend(['--ble-interval-ms', str(args.ble_interval_ms), '--ble-latency', str(args.ble_latency)])
    if args.ble_release_cpu or args.ble_send_sleep:
        if args.suite != 'bleverify':
            parser.error('仅 bleverify 可指定发送策略')
        if args.ble_release_cpu:
            args.command.append('--ble-release-cpu')
        if args.ble_send_sleep:
            args.command.append('--ble-send-sleep')
    if args.suite == 'bleverify' and not (args.ble_release_cpu or args.ble_send_sleep or args.ble_no_assess
            or args.ble_interval_ms and (args.ble_interval_ms, args.ble_latency) != (15, 15)):
        parser.error('请选择一组与原版不同的候选，例如 --ble-no-assess')
    plan = json.loads(subprocess.check_output([*args.command, '--dry-run'], text=True))
    if args.start_case is not None and not 1 <= args.start_case <= len(plan):
        parser.error(f'--start-case 范围为 1 至 {len(plan)}')
    last = args.end_case if args.end_case is not None else len(plan)
    if not (args.start_case or 1) <= last <= len(plan):
        parser.error(f'--end-case 范围为 {args.start_case or 1} 至 {len(plan)}')
    check = 3 if args.suite == 'miccheck' else 1
    if args.dry_run:
        if args.suite in (*BLE_R11, 'bletx', *MIC_SUITES) and args.start_case is None:
            print(f"位置检查（独立保存，60 秒）  {describe(plan[check-1])}")
        for i, cfg in enumerate(plan[:last], 1):
            if i < (args.start_case or 1):
                continue
            print(f'{i:2}  {describe(cfg)}')
        return
    directory = Path('power-results')/datetime.now().strftime(f'{args.suite}-%Y%m%d-%H%M%S')
    if args.start_case is None:
        print(f"位置检查，观察 PPK2 曲线。{POSITION_HINTS[args.suite]}")
        trial = 0
        while True:
            trial += 1
            run_cases(args, directory/f'check-{trial:02}', check, check, plan)
            while True:
                action = input('回车开始正式测试，r 重测位置，q 结束并保留数据 > ').strip().lower()
                if action in ('', 'r', 'q'):
                    break
            if action == 'q':
                return
            if not action:
                break
    print('正式测试，请保持机位、天线和供电线固定。')
    run_cases(args, directory/'formal', args.start_case or 1, last, plan)
    print(f'完成，请停止并保存 PPK2 录制。正式数据在 {directory}/formal')


if __name__ == '__main__':
    cli()
