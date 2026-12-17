"""Interactive position check followed by a fixed WiFi comparison on the PC AP."""
import argparse
from concurrent.futures import ThreadPoolExecutor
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
from .profiles import CAMERA_SUITES, EXPOSURES, SIZES, WIFI_DATA


POSITION_HINTS = {
    'placement': '上次约 205 mW（5 V 时约 41 mA），收齐 240 张。',
    'scaling': '上次约 129 mW。',
    'linkscale': '上次约 129 mW。',
    'batch': '4 fps 逐帧约 129–131 mW（5 V 时约 26 mA），收齐 240 张。',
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
    work = ('full', 'standby', 'connected')[cfg['work']]
    if cfg['mode'] == 15:
        state = f'B15 {work}（离线）'
        link = 'WiFi 关，无active/listen，无管线'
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
    return (f"{state}，{1000/cfg['period']:g} fps，{SIZES[cfg['vga']]} Q{cfg['quality']}，"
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
    if cfg['mode'] == 15 or cfg.get('work', 0) != 0:
        kind = '离线' if cfg['mode'] == 15 else '拍不传'
        return (f"拍摄 {dev.get('captured', 0)} 张（{kind}），轻睡 {sleep:.1f}%，"
                f"异常 {issues}")
    target = expected_received(cfg)
    return (f"实收 {row.get('received', 0)}/{target}，轻睡 {sleep:.1f}%，"
            f"最大收包间隔 {row.get('max_gap_ms', 0):.0f} ms，异常 {issues}")


def run_cases(args, directory, first, last, plan):
    directory.mkdir(parents=True, exist_ok=False)
    path = directory/'ap.csv'
    print(directory, flush=True)
    stop = Event()
    with path.open('w', newline='') as stream, ThreadPoolExecutor(1) as pool:
        monitor = pool.submit(record, args.interface, args.mac, stream, stop)
        try:
            for index in range(first, last+1):
                if monitor.done():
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
                if monitor.done():
                    monitor.result()
                row = json.loads(out.read_text().splitlines()[-1])
                print(case_summary(cfg, row), flush=True)
                if expects_upload(cfg):
                    print(link_summary(path, row), flush=True)
        finally:
            stop.set()
            monitor.result()


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='10.42.0.96')
    parser.add_argument('--interface', default='wlp0s20f3')
    parser.add_argument('--mac', default='10:b4:1d:e8:0e:98')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--start-case', type=int, help='正式组续测，跳过位置检查')
    parser.add_argument('--suite', choices=tuple(POSITION_HINTS), default='placement',
                        help='固定测试套件（默认 placement）')
    args = parser.parse_args()
    args.command = [sys.executable, '-m', 'power_benchmark', 'sweep', args.suite,
                    '--seconds', '60', '--host', args.host]
    plan = json.loads(subprocess.check_output([*args.command, '--dry-run'], text=True))
    if args.start_case is not None and not 1 <= args.start_case <= len(plan):
        parser.error(f'--start-case 范围为 1 至 {len(plan)}')
    if args.dry_run:
        for i, cfg in enumerate(plan, 1):
            print(f'{i:2}  {describe(cfg)}')
        return
    directory = Path('power-results')/datetime.now().strftime(f'{args.suite}-%Y%m%d-%H%M%S')
    if args.start_case is None:
        print(f"位置检查，观察 PPK2 曲线。{POSITION_HINTS[args.suite]}")
        trial = 0
        while True:
            trial += 1
            run_cases(args, directory/f'check-{trial:02}', 1, 1, plan)
            while True:
                action = input('回车开始正式测试，r 重测位置，q 结束并保留数据 > ').strip().lower()
                if action in ('', 'r', 'q'):
                    break
            if action == 'q':
                return
            if not action:
                break
    print('正式测试，请保持机位、天线和供电线固定。')
    run_cases(args, directory/'formal', args.start_case or 1, len(plan), plan)
    print(f'完成，请停止并保存 PPK2 录制。正式数据在 {directory}/formal')


if __name__ == '__main__':
    cli()
