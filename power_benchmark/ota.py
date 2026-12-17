"""Authenticated, explicitly enabled Arduino OTA with slot verification."""
import asyncio
import importlib.util
import os
from pathlib import Path
import secrets
import time

import aiohttp


async def update(client, host, status, request, secret, local_address, pm_build=False):
    core = Path.home()/'.arduino15/packages/esp32/hardware/esp32/3.3.10-cn'
    path = Path(os.getenv('ESPOTA', core/'tools/espota.py'))
    build = Path(__file__).resolve().parents[1]/'build'
    app = build/'power/PowerBench.ino.bin'
    if pm_build:
        app = build/'pm/build/PowerBench.bin'
        if ((build/'power/PowerBench.ino.partitions.bin').read_bytes() !=
                (app.parent/'partition_table/partition-table.bin').read_bytes()):
            raise RuntimeError('PM partition layout differs from PowerBench')
    if not path.is_file() or not app.is_file():
        raise RuntimeError('Check ESPOTA and run bash firmware/build.sh first')
    if not 0 < app.stat().st_size <= 0x330000:
        raise RuntimeError('Invalid app size')
    spec = importlib.util.spec_from_file_location('espota', path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.PROGRESS, tool.TIMEOUT = False, 8
    password = secret('OTA_PASSWORD')
    await request(client, host, 'ota', {})
    result = await asyncio.to_thread(tool.serve, host, local_address(host), 3232,
                                     10000 + secrets.randbelow(50000), password, False, str(app))
    if result:
        raise RuntimeError('Update failed. Maintenance expires automatically in 120 seconds.')
    until = time.monotonic() + 40
    while time.monotonic() < until:
        await asyncio.sleep(2)
        try:
            after = await request(client, host, 'status')
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            continue
        if not after['ota'] and after['slot'] != status['slot'] and after['protocol'] == 1:
            if pm_build and not after.get('pm_available'):
                raise RuntimeError('New slot booted without power management')
            print(f"OTA verified: {status['slot']} -> {after['slot']}, {after['build']}")
            return
    raise RuntimeError('Could not confirm boot into the new OTA slot')
