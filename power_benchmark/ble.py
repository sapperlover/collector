"""Receive little-endian (sequence, offset, total) JPEG chunks from PowerBench."""
import asyncio
import struct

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


async def receive(name, stream, stop, on_frame):
    from bleak import BleakClient, BleakScanner
    device = await BleakScanner.find_device_by_filter(
        lambda _, adv: adv.local_name == name, timeout=14)
    if device is None:
        raise RuntimeError(f'{name} not found')
    async with BleakClient(device, disconnected_callback=lambda _: stop.set(), timeout=8) as client:
        if stream:
            await client.start_notify(CH, Reassembler(on_frame).feed)
        await stop.wait()
