"""Receive little-endian (sequence, offset, total) JPEG chunks from PowerBench."""
import asyncio
import re
import struct
import subprocess
import time

CH = 'fdf231ae-0707-4861-bb60-e4b0d7b6f002'
HEADER = struct.Struct('<III')


class Reassembler:
    def __init__(self, on_frame):
        self.on_frame = on_frame
        self.seq = self.length = 0
        self.data = bytearray()

    def feed(self, _sender, packet):
        if len(packet) <= HEADER.size:
            return
        seq, offset, length = HEADER.unpack_from(packet)
        if not 4 <= length <= 2_000_000 or seq < self.seq:
            return
        if not offset and seq > self.seq:
            self.data.clear()
            self.seq, self.length = seq, length
        if seq != self.seq or offset != len(self.data) or length != self.length:
            return
        if offset + len(packet) - HEADER.size > length:
            return
        self.data.extend(packet[HEADER.size:])
        if len(self.data) == length:
            self.on_frame(seq, bytes(self.data))
            self.data.clear()
            self.length = 0


def central_update(device, cfg, method, start):
    """Linux-only opt-in. Change only the current LE link, never BlueZ defaults."""
    path = (device.details or {}).get('path', '')
    adapter = re.fullmatch(r'/org/bluez/(hci[0-9]+)/dev_[0-9A-Fa-f_]+', path)
    if not adapter or not re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', device.address):
        raise ValueError('Missing BlueZ device path or address')
    tool = ['/usr/bin/hcitool', '-i', adapter[1]]
    connections = subprocess.run([*tool, 'con'], capture_output=True, text=True,
                                 timeout=1, check=True).stdout
    pattern = rf'\bLE\s+{re.escape(device.address)}\s+handle\s+([0-9]+)\b'
    handles = re.findall(pattern, connections, re.I)
    if len(handles) != 1 or int(handles[0]) > 0xeff:
        raise ValueError('Expected exactly one matching LE connection handle')
    if time.monotonic() > start - 4:
        raise ValueError('Too late for central update before measurement')
    units = str(cfg['interval'] * 4 // 5)
    prefix = ['/usr/bin/sudo', '-n'] if method == 'sudo' else []
    proc = subprocess.run([*prefix, *tool, 'lecup', '--handle', handles[0],
                           '--min', units, '--max', units, '--latency',
                           str(cfg.get('latency', 0)), '--timeout', '400'],
                          capture_output=True, text=True, timeout=2)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or 'lecup failed').strip()[:180])


async def receive(name, stream, stop, on_frame, central=None):
    from bleak import BleakClient, BleakScanner
    device = await BleakScanner.find_device_by_filter(
        lambda _, adv: adv.local_name == name, timeout=14)
    if device is None:
        raise RuntimeError(f'{name} not found')
    async with BleakClient(device, disconnected_callback=lambda _: stop.set(), timeout=8) as client:
        if stream:
            await client.start_notify(CH, Reassembler(on_frame).feed)
        if central:
            cfg, method, start, log = central
            # Let PHY, DLE and the peripheral's initial request settle first.
            await asyncio.sleep(3)
            try:
                if not client.is_connected or stop.is_set():
                    raise ValueError('Disconnected before central update')
                await asyncio.to_thread(central_update, device, cfg, method, start)
                log['submitted'] = True
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                log['error'] = str(exc)
                print(f'BLE central update failed: {exc}', flush=True)
        await stop.wait()
