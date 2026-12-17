"""Controlled comparisons. No image selection or model workloads."""
from itertools import product
from math import isfinite

BLE = {3, 10, 12, 16}
WIFI_DATA = {6, 7, 8, 9, 11, 14}
WAKE = {9, 14}
SENSOR = {4, 5, 6, 7, 12, 16}
LIMITED = {6, 7, 8, 10, 12}
OFF = ('default', 'clock', 'standby', 'retain')
SIZES = ('qvga', 'vga', '128x128', '384x384')
DIMENSIONS = ((320, 240), (640, 480), (128, 128), (384, 384))
PS = ('off', 'min', 'max', 'burst')
WORK = ('full', 'standby', 'connected')
PAYLOAD = ('jpeg', 'gray', 'flow', 'dummy512', 'dummy1024')
EXPOSURES = ('auto', 'warm', 'lock', 'short')
R9_DEFAULTS = dict(wait_low=False, exposure='auto', cache_kib=0, send_every=1, replay_every=0)
CAMERA_SUITES = ('camcpu', 'camexp', 'history', 'camcombo')
SUITES = ('simple', 'p0', 'p1', 'links', 'grid', 'eco', 'tune', 'tune-core',
          'breakdown', 'flow', 'optimize', 'sleep', 'radio', 'clustered', 'placement',
          'scaling', 'linkscale', 'batch', *CAMERA_SUITES)


def config(args, label, **overrides):
    mode = int(label[1:])
    def option(key):
        return overrides.get(key, getattr(args, key))
    def extra(key, default):
        return overrides.get(key, getattr(args, key, default))
    fps, sensor = option('fps'), option('sensor_fps')
    cpu, idle = option('cpu_mhz'), option('idle_mhz')
    idle = cpu if idle is None else idle
    off, kbps = OFF.index(option('camera_off')), option('max_kbps')
    quality, size = option('quality'), option('size')
    if mode in (0, 13) and args.mic:
        raise ValueError(f'{label} cannot run the microphone')
    if not 0.001 <= fps <= 20 or not 6 <= quality <= 50 or size not in SIZES:
        raise ValueError(f'Check fps (0.001..20), quality (6..50), size {SIZES}')
    if sensor and (mode not in SENSOR or not .5 <= sensor <= 25):
        raise ValueError('--sensor-fps requires B4/B5/B6/B7/B12/B16 and 0.5..25 fps (0 = native)')
    if mode in (7, 12) and sensor and fps > sensor:
        raise ValueError('Send rate cannot exceed sensor rate')
    if idle > cpu or (idle != cpu and mode not in (8, 10, 15)):
        raise ValueError('--idle-mhz requires B8/B10/B15 and must not exceed --cpu-mhz')
    if off and mode in SENSOR | {11}:
        raise ValueError('Continuous modes have no off interval')
    if not 0 <= kbps <= 100000 or (kbps and mode not in LIMITED):
        raise ValueError('--max-kbps requires B6/B7/B8/B10/B12 and 0..100000')
    if off == 3 and mode not in (8, 10, 15):
        raise ValueError('retain requires B8/B10/B15')
    if size == '384x384' and off != 3:
        raise ValueError('384x384 requires --camera-off retain')
    pipe, phy = option('pipeline'), option('ble_phy')
    pull = option('wifi_pull')
    if pull and mode != 8:
        raise ValueError('--wifi-pull requires B8')
    if pipe and (mode not in (8, 10) or off != 3 or kbps):
        raise ValueError('--pipeline requires B8/B10 retain without a bandwidth limit')
    if phy and mode not in (10, 12, 16):
        raise ValueError('--ble-phy requires B10/B12/B16')
    if mode == 11 and size not in ('vga', 'qvga'):
        raise ValueError('B11 only supports VGA/QVGA')
    ps = PS.index(option('wifi_ps')) if option('wifi_ps') else int(option('wifi_sleep'))
    listen = option('listen_interval')
    if ps == 3 and mode not in (7, 8):
        raise ValueError('burst requires B7/B8')
    if ps == 2:
        if mode not in (2, 5, 6, 7, 8, 11):
            raise ValueError('max PS requires persistent WiFi')
        listen = 5 if listen is None else listen
    elif listen is not None:
        raise ValueError('--listen-interval requires --wifi-ps max')
    active = overrides.get('wifi_active_ms', getattr(args, 'wifi_active_ms', 0))
    batch = overrides.get('batch_frames', getattr(args, 'batch_frames', 1))
    group = overrides.get('group_frames', getattr(args, 'group_frames', 1))
    if active != 0 and (not isinstance(active, int) or not 8 <= active <= 60):
        raise ValueError('--wifi-active-ms requires 0 (SDK default) or 8..60')
    if active and (mode != 8 or ps not in (1, 2)):
        raise ValueError('--wifi-active-ms requires B8 with --wifi-ps min or max')
    gap, interval = option('ble_gap_ms'), option('ble_interval_ms')
    if gap != 4 and mode not in (10, 12):
        raise ValueError('--ble-gap-ms requires B10/B12')
    if interval and mode not in (10, 12, 16):
        raise ValueError('--ble-interval-ms requires B10/B12/B16')
    xclk, pll = option('xclk_mhz'), option('pll_div')
    if (xclk != 20 or pll != 1) and (mode < 4 or mode == 13) and not off:
        raise ValueError('No camera initialized in this mode')
    period = args.wake_seconds * 1000 if mode in WAKE else round(1000 / fps)
    work = WORK.index(option('work'))
    payload = PAYLOAD.index(option('payload'))
    depth, gate, pm = option('queue_depth'), option('gate_xclk'), option('auto_sleep')
    if (work or payload or gate or pm) and (off != 3 or kbps):
        raise ValueError('New controls require --camera-off retain without a bitrate cap')
    if depth != 4 and not pipe:
        raise ValueError('--queue-depth requires --pipeline')
    if not isinstance(batch, int) or not 1 <= batch <= 16:
        raise ValueError('--batch-frames requires 1..16')
    if batch > depth:
        raise ValueError('--batch-frames cannot exceed --queue-depth')
    if batch > 1 and (mode != 8 or off != 3 or not pipe or ps not in (1, 2) or work != 0 or kbps):
        raise ValueError('--batch-frames > 1 requires B8 retain pipeline min/max WiFi PS, full work and no bitrate cap')
    if not isinstance(group, int) or not 1 <= group <= 16:
        raise ValueError('--group-frames requires 1..16')
    if group > 1 and (mode not in (8, 15) or off != 3 or kbps or work == 1):
        raise ValueError('--group-frames > 1 requires B8/B15 retain without a bitrate cap and non-standby work')
    if group > 1 and mode == 8 and work == 0 and batch != group:
        raise ValueError('B8 full group requires --batch-frames equal to --group-frames')
    if work == 1 and (payload or idle != cpu):
        raise ValueError('standby needs fixed CPU clock and no payload override')
    if work == 2 and mode == 15:
        raise ValueError('connected needs B8 or B10')
    if payload and (size != '128x128' or pll != 1):
        raise ValueError('Gray and motion profiles require 128x128 and default PLL')
    if payload == 1 and mode != 15 and not work:
        raise ValueError('gray is a capture control, use B15 or --work connected')
    if payload >= 3 and (mode == 15 or work):
        raise ValueError('Dummy packets require a sender')
    if payload >= 2 and period >= args.seconds * 1000:
        raise ValueError('At least two frames are needed for a motion pair')
    if pm and (work == 1 or cpu <= idle or args.mic or not gate or (mode == 8 and not ps)):
        raise ValueError('Auto sleep needs XCLK gating, lower idle clock, mic off and WiFi PS for B8')
    wait_low = extra('wait_low', False)
    exposure_value = extra('exposure', 'auto')
    cache_kib = extra('cache_kib', 0)
    send_every = extra('send_every', 1)
    replay_every = extra('replay_every', 0)
    if not isinstance(wait_low, (bool, int)) or wait_low not in (0, 1, False, True):
        raise ValueError('--wait-low requires a boolean')
    if isinstance(exposure_value, str):
        if exposure_value not in EXPOSURES:
            raise ValueError(f'--exposure requires one of {EXPOSURES}')
        exposure = EXPOSURES.index(exposure_value)
    elif (isinstance(exposure_value, int) and not isinstance(exposure_value, bool)
          and 0 <= exposure_value < len(EXPOSURES)):
        exposure = exposure_value
    else:
        raise ValueError(f'--exposure requires one of {EXPOSURES}')
    if (not isinstance(cache_kib, int) or isinstance(cache_kib, bool)
            or (cache_kib != 0 and not 128 <= cache_kib <= 4096)):
        raise ValueError('--cache-kib requires 0 or 128..4096')
    if (not isinstance(send_every, int) or isinstance(send_every, bool)
            or not 1 <= send_every <= 16):
        raise ValueError('--send-every requires 1..16')
    if (not isinstance(replay_every, int) or isinstance(replay_every, bool)
            or (replay_every != 0 and not 2 <= replay_every <= 60)):
        raise ValueError('--replay-every requires 0 or 2..60')
    waitlow = int(bool(wait_low))
    if waitlow or exposure or cache_kib or send_every != 1 or replay_every:
        if (mode not in (8, 15) or off != 3 or payload != 0 or work == 1
                or group != 1 or kbps):
            raise ValueError(
                'New camera/history controls require B8/B15 retain JPEG, non-standby work, group=1 and no bitrate cap')
    if waitlow and (not pm or idle != 80):
        raise ValueError('--wait-low requires --auto-sleep and --idle-mhz 80')
    if send_every > 1 and (mode != 8 or work != 0 or not pipe or batch != 1
                           or args.seconds * 1000 < period * send_every):
        raise ValueError(
            '--send-every > 1 requires B8 full pipeline with batch=1 and seconds*1000 >= period*stride')
    if replay_every and (cache_kib == 0 or send_every <= 1 or depth < send_every):
        raise ValueError(
            '--replay-every requires --cache-kib > 0, --send-every > 1 and --queue-depth >= --send-every')
    result = dict(mode=mode, seconds=args.seconds, period=period, mic=int(args.mic),
                  work=work, payload=payload, depth=depth, gate=int(gate), pm=int(pm),
                  ps=ps, listen=listen or 0, gap=gap, interval=interval, pipe=int(pipe), phy=phy, pull=int(pull),
                  xclk=xclk, pll=pll, tx=int(option('tx_dbm') * 4),
                  vga=SIZES.index(size), quality=quality, threshold=args.threshold,
                  cpu=cpu, idle=idle, off=off, sensor=round(sensor*1000), kbps=kbps,
                  active=active, batch=batch, group=group)
    if waitlow:
        result['waitlow'] = waitlow
    if exposure:
        result['exposure'] = int(exposure)
    if cache_kib:
        result['cache'] = int(cache_kib)
    if send_every != 1:
        result['stride'] = int(send_every)
    if replay_every:
        result['replay'] = int(replay_every)
    return result


def grid_values(raw, cast):
    values = list(dict.fromkeys(cast(x.strip()) for x in raw.split(',')))
    if not values or len(values) > 16 or any(isinstance(v, float) and not isfinite(v) for v in values):
        raise ValueError('Use 1..16 finite values per grid axis')
    return values


def suite(args, name):
    """Fixed matched pairs plus a separately requested Cartesian sweep."""
    rows = []
    def add(mode, **changes):
        if name != 'grid':
            changes = R9_DEFAULTS | changes
        rows.append(config(args, f'B{mode}', **changes))

    if name in ('breakdown', 'optimize', 'flow', 'sleep', 'radio', 'clustered', 'placement',
                'scaling', 'linkscale', 'batch', *CAMERA_SUITES):
        if args.mic:
            raise ValueError('Fixed measurement suites require mic off')

        def case(mode, fps=1, **overrides):
            fixed = dict(size='384x384', quality=10, fps=fps, camera_off='retain',
                         cpu_mhz=240, idle_mhz=80, xclk_mhz=20, pll_div=1, tx_dbm=19.5,
                         wifi_pull=mode == 8, wifi_ps='min' if mode == 8 else 'off',
                         listen_interval=None, pipeline=mode in (8, 10),
                         queue_depth=8 if mode == 8 and name in ('radio', 'clustered') else 4,
                         ble_gap_ms=0 if mode == 10 else 4, ble_interval_ms=15 if mode == 10 else 0,
                         ble_phy=2 if mode == 10 else 0, sensor_fps=0, max_kbps=0,
                         payload='jpeg', work='full', gate_xclk=False, auto_sleep=False,
                         wifi_active_ms=0, batch_frames=1, group_frames=1)
            add(mode, **(fixed | overrides))

        if name == 'breakdown':
            for cpu in (80, 240):
                case(1, size='vga', camera_off='standby', cpu_mhz=cpu, idle_mhz=cpu)
            for mode in (15, 8, 10):
                case(mode, work='standby', cpu_mhz=80)
            for mode, work in [(15, 'full'), (8, 'connected'), (10, 'connected'),
                               (8, 'full'), (10, 'full')]:
                for fps in (1, 4):
                    case(mode, fps, work=work)
        elif name == 'flow':
            for mode in (15, 8, 10):
                for payload in ('jpeg', 'gray', 'flow'):
                    case(mode, 4, size='128x128', payload=payload,
                         work='connected' if mode != 15 and payload != 'jpeg' else 'full')
                if mode != 15:
                    for payload in ('dummy512', 'dummy1024', 'flow'):
                        case(mode, 4, size='128x128', payload=payload)
        elif name == 'optimize':
            for fps in (1, 4):
                for mode in (8, 10):
                    case(mode, fps)
                    case(mode, fps, gate_xclk=True)
                    case(mode, fps, **(dict(tx_dbm=11) if mode == 8 else dict(ble_interval_ms=30)))
                case(8, fps, wifi_ps='max', listen_interval=5)
            for size in ('128x128', 'qvga', 'vga'):
                for depth in (4, 12):
                    case(8, 4, size=size, queue_depth=depth)
        elif name == 'placement':
            # Same as the 11 dBm reference in the peer A/B/A runs.
            for variant in ({}, dict(wifi_active_ms=8),
                            dict(wifi_active_ms=8, wifi_ps='max', listen_interval=5),
                            dict(wifi_active_ms=8, batch_frames=2),
                            dict(tx_dbm=19.5), dict(wifi_active_ms=8, auto_sleep=False)):
                for fps in (4, 1):
                    case(8, fps, **(dict(tx_dbm=11, gate_xclk=True, auto_sleep=True) | variant))
            rows.append(rows[0].copy())
        elif name in ('scaling', 'linkscale', 'batch', *CAMERA_SUITES):
            reference = dict(tx_dbm=11, gate_xclk=True, auto_sleep=True,
                             wifi_active_ms=8, wifi_ps='max', listen_interval=5)

            def b8(fps, **overrides):
                case(8, fps, **(reference | overrides))

            def b15(fps, **overrides):
                case(15, fps, **(dict(tx_dbm=11, gate_xclk=True, auto_sleep=True,
                                      wifi_ps='off', wifi_active_ms=0, listen_interval=None,
                                      pipeline=False, work='full') | overrides))

            if name == 'batch':
                # Hold queue capacity fixed within each fps block. Mirror the
                # order so a linear drift affects all batch sizes equally.
                for fps, sizes in ((4, (1, 2, 4)), (8, (1, 2, 4, 8)), (1, (1, 2))):
                    for batch in sizes + sizes[::-1]:
                        b8(fps, queue_depth=max(4, fps), batch_frames=batch)
            elif name == 'scaling':
                b8(4)
                b15(0.001)
                b8(0.001, work='connected')
                for fps in (1, 4, 0.5, 2, 5, 8):
                    b15(fps)
                    b8(fps, work='connected')
                    b8(fps)
                for quality in (25, 6):
                    for fps in (4, 1):
                        b8(fps, quality=quality, work='connected')
                        b8(fps, quality=quality)
                rows.append(rows[0].copy())
            elif name == 'camcpu':
                b8(4)
                for fps in (4, 8):
                    for cpu, wait_low in ((240, False), (160, False),
                                          (240, True), (240, True),
                                          (160, False), (240, False)):
                        b15(fps, cpu_mhz=cpu, wait_low=wait_low)
                    for wait_low in (False, True):
                        b8(fps, cpu_mhz=240, wait_low=wait_low,
                           queue_depth=max(4, fps), batch_frames=fps)
            elif name == 'camexp':
                b8(4)
                for fps in (4, 8):
                    for exposure in ('auto', 'warm', 'lock', 'short',
                                     'short', 'lock', 'warm', 'auto'):
                        b15(fps, exposure=exposure)
            elif name == 'camcombo':
                b8(4)
                tuned = dict(wait_low=True, exposure='lock')
                variants = [dict(batch_frames=8), dict(tuned, batch_frames=8),
                            dict(tuned, cache_kib=1024, send_every=8),
                            dict(tuned, cache_kib=1024, send_every=8, replay_every=10)]
                for variant in variants + variants[::-1]:
                    b8(8, queue_depth=8, **variant)
            elif name == 'history':
                b8(4)
                for fps in (4, 8):
                    variants = [
                        dict(work='connected'),
                        dict(work='connected', cache_kib=1024),
                        dict(work='full', send_every=fps),
                        dict(work='full', send_every=fps, cache_kib=1024),
                        dict(work='full', send_every=fps, cache_kib=1024, replay_every=10),
                        dict(work='full', batch_frames=fps),
                    ]
                    for variant in variants + variants[::-1]:
                        b8(fps, queue_depth=fps, **variant)
            else:
                b8(4)
                b8(4, work='connected')
                b8(4, quality=25)
                b8(4, quality=6)
                b8(1)
                rows.append(rows[0].copy())
        elif name == 'radio':
            for fps in (1, 4):
                def radio_case(mode, **changes):
                    case(mode, fps, gate_xclk=True, auto_sleep=True, **changes)

                radio_case(15)
                radio_case(8, work='connected', wifi_ps='min', wifi_active_ms=50)
                for active in (50, 25, 15, 8):
                    radio_case(8, wifi_active_ms=active)
                for active in (50, 8):
                    radio_case(8, wifi_ps='max', listen_interval=5, wifi_active_ms=active)
                for batch in (2, 4):
                    radio_case(8, wifi_active_ms=8, batch_frames=batch)
                radio_case(8, wifi_active_ms=8, batch_frames=4, group_frames=4)
                radio_case(10)
            # Same build and queue sizes, with system sleep disabled.
            for fps in (1, 4):
                for active in (50, 8):
                    case(8, fps, gate_xclk=True, wifi_active_ms=active)
                case(10, fps, gate_xclk=True)
        elif name == 'clustered':
            for size, payload in (('384x384', 'jpeg'), ('128x128', 'flow')):
                for group in (1, 4):
                    case(15, 4, size=size, payload=payload, gate_xclk=True,
                         auto_sleep=True, group_frames=group)
                for group in (1, 4):
                    case(8, 4, size=size, payload=payload, gate_xclk=True,
                         auto_sleep=True, wifi_active_ms=8, batch_frames=4,
                         group_frames=group)
        else:
            for fps, mode, auto in product((1, 4), (15, 8, 10), (False, True)):
                case(mode, fps, gate_xclk=True, auto_sleep=auto)
        return rows

    if name in ('tune', 'tune-core'):
        def tuned(mode, size, fps, **overrides):
            common = dict(size=size, fps=fps, quality=10, sensor_fps=0, camera_off='retain',
                          cpu_mhz=240, idle_mhz=80, xclk_mhz=20, pll_div=1, max_kbps=0,
                          pipeline=True, wifi_sleep=False, listen_interval=None)
            if mode == 8:
                link = dict(wifi_pull=True, wifi_ps='max' if fps == 1 else 'burst',
                            ble_gap_ms=4, ble_interval_ms=0, ble_phy=0)
            else:
                link = dict(wifi_pull=False, wifi_ps='off', ble_gap_ms=0,
                            ble_interval_ms=15, ble_phy=2)
            add(mode, **(common | link | overrides))

        for size, fps in product(('384x384', 'vga', 'qvga', '128x128'), (1, 4)):
            tuned(8, size, fps)
            tuned(10, size, fps)
        if name == 'tune':
            for size, fps in product(('384x384', 'vga'), (1, 4)):
                tuned(8, size, fps, wifi_ps='min')
                tuned(10, size, fps, ble_phy=0)
            for fps, mode in product((1, 4), (8, 10)):
                tuned(mode, '384x384', fps, xclk_mhz=10)
            for fps, mode in product((1, 4), (8, 10)):
                tuned(mode, 'vga', fps, quality=20)
            for fps, mode in product((1, 4), (8, 10)):
                tuned(mode, 'vga', fps, pipeline=False)
        return rows

    if name == 'eco':
        # Keep the reference rates and hardware controls fixed across pairs.
        def eco(mode, **changes):
            defaults = dict(fps=1, sensor_fps=0, size='vga', quality=10, cpu_mhz=240,
                            idle_mhz=None, camera_off='default', wifi_ps='off', listen_interval=None,
                            xclk_mhz=20, pll_div=1, ble_gap_ms=4, ble_interval_ms=0, max_kbps=0)
            add(mode, **(defaults | changes))

        for clock, div in [(20, 1), (16, 1), (10, 1), (20, 2)]:
            eco(4, sensor_fps=4, xclk_mhz=clock, pll_div=div)
        for cpu in (160, 80):
            eco(4, sensor_fps=4, cpu_mhz=cpu)
        eco(4, sensor_fps=4, size='128x128')
        for off in ('standby', 'retain'):
            eco(15, camera_off=off)
        for ps in ('min', 'max'):
            eco(2, wifi_ps=ps, camera_off='standby')
            eco(7, wifi_ps=ps, sensor_fps=4)
            eco(8, wifi_ps=ps, camera_off='retain')
        eco(8, wifi_ps='min', camera_off='standby')
        eco(8, wifi_ps='min', camera_off='retain', idle_mhz=80)
        eco(8, wifi_ps='burst', camera_off='retain')
        eco(16, sensor_fps=4)
        for gap, interval in [(4, 0), (0, 0), (0, 15)]:
            eco(12, sensor_fps=4, ble_gap_ms=gap, ble_interval_ms=interval)
        for off in ('standby', 'retain'):
            eco(10, camera_off=off, ble_gap_ms=0)
        for size in ('128x128', 'qvga', 'vga'):
            eco(7, size=size, sensor_fps=4, fps=4, wifi_ps='min')
            eco(12, size=size, sensor_fps=4, fps=4, ble_gap_ms=0)
        eco(7, sensor_fps=4, fps=4, wifi_ps='burst')
        eco(7, sensor_fps=4, fps=4, wifi_ps='off')
        eco(15, camera_off='retain', fps=4)
        eco(15, camera_off='retain', fps=4, idle_mhz=80)
        eco(8, camera_off='retain', fps=4, wifi_ps='burst')
        eco(8, camera_off='retain', fps=4, wifi_ps='burst', idle_mhz=80)
        eco(10, camera_off='retain', fps=4, ble_gap_ms=0, ble_interval_ms=15)
        return rows

    if name in ('simple', 'p0', 'p1', 'links') and args.wifi_ps is not None:
        raise ValueError('This suite fixes WiFi power saving. Use run or grid for --wifi-ps.')
    if name in ('simple', 'p0'):
        for off in ('clock', 'standby'):
            add(0, camera_off=off)
        for mode in (2, 5, 7):
            for ps in (False, True):
                add(mode, wifi_sleep=ps)
        for off in ('clock', 'standby'):
            add(8, camera_off=off, wifi_sleep=True)
    if name in ('simple', 'p1'):
        for cpu in (240, 160, 80):
            add(1, cpu_mhz=cpu, camera_off='standby')
        add(13, camera_off='standby')
        for mode in (9, 14):
            add(mode, camera_off='standby', wifi_sleep=True)
        for sensor in (0, 5, 1):
            add(4, sensor_fps=sensor)
        for mode in (8, 10):
            for idle in (240, 80):
                add(mode, camera_off='standby', cpu_mhz=240, idle_mhz=idle,
                    wifi_sleep=mode == 8)
    if name in ('simple', 'links'):
        # Change one axis per pair around VGA / Q10 / 5 fps / 1 upload per second.
        for size, q, sensor, send, cap in [
                ('vga', 10, 5, 1, 0), ('qvga', 10, 5, 1, 0),
                ('vga', 25, 5, 1, 0), ('vga', 10, 1, 1, 0),
                ('vga', 10, 0, 1, 0), ('vga', 10, 5, .5, 0),
                ('vga', 10, 5, 2, 0), ('vga', 10, 5, 2, 64)]:
            for mode in (7, 12):
                add(mode, size=size, quality=q, sensor_fps=sensor,
                    fps=send, max_kbps=cap, wifi_sleep=mode == 7)
    if name == 'grid':
        axes = [grid_values(raw, cast) for raw, cast in [
            (args.sizes, str), (args.qualities, int), (args.sensor_rates, float),
            (args.send_rates, float), (args.budgets, int)]]
        for size, quality, sensor, send, cap in product(*axes):
            if sensor and 0 < sensor < send:
                continue
            for mode in (7, 12):
                add(mode, size=size, quality=quality, sensor_fps=sensor, fps=send,
                    max_kbps=cap, wifi_sleep=mode == 7 and args.wifi_sleep,
                    wifi_ps=args.wifi_ps if mode == 7 else 'off',
                    listen_interval=args.listen_interval if mode == 7 else None,
                    ble_gap_ms=args.ble_gap_ms if mode == 12 else 4,
                    ble_interval_ms=args.ble_interval_ms if mode == 12 else 0)
            if len(rows) > 1024:
                raise ValueError('Split the grid into smaller runs (maximum 1024 cases)')
    if not rows:
        raise ValueError('Empty sweep. Check sensor and send rates.')
    return rows
