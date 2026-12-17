"""Read local Linux AP station stats via nl80211. No traffic to the station."""
import csv
from datetime import datetime
import errno
import os
import socket
import struct
import sys
import time

FIELDS = ('time', 'inactive_ms', 'rx_signal_dBm', 'rx_avg_dBm', 'rx_Mbps', 'tx_Mbps',
          'rx_packets', 'tx_packets', 'ap_tx_retries', 'ap_tx_failures', 'rx_bytes')


def _attr(key, value):
    return struct.pack('HH', len(value)+4, key) + value + bytes(-len(value) % 4)


def _attrs(data):
    result = {}
    while len(data) >= 4:
        size, key = struct.unpack_from('HH', data)
        if not 4 <= size <= len(data):
            raise ValueError('Invalid netlink attribute')
        result[key & 0x3fff] = data[4:size]
        data = data[(size+3) & ~3:]
    return result


def _num(attrs, key, signed=False):
    if key in attrs:
        return int.from_bytes(attrs[key], sys.byteorder, signed=signed)


def _rate(info, key):
    rate = _attrs(info.get(key, b''))
    units = _num(rate, 5) or _num(rate, 1)  # BITRATE32 or BITRATE, 100 kbit/s
    return units / 10 if units else None


def _query(sock, family, command, attrs):
    msg = struct.pack('BBH', command, 1, 0) + attrs
    sock.send(struct.pack('IHHII', len(msg)+16, family, 1, 1, 0) + msg)
    reply = sock.recv(65536)
    length, kind = struct.unpack_from('IH', reply)
    if kind == 2:  # NLMSG_ERROR
        code = -struct.unpack_from('i', reply, 16)[0]
        raise OSError(code, os.strerror(code))
    return _attrs(reply[20:length])


def record(interface, mac, stream, stop):
    peer = bytes.fromhex(mac.replace(':', ''))
    if len(peer) != 6:
        raise ValueError('Expected a 6-byte station MAC address')
    index = socket.if_nametoindex(interface)
    request = _attr(3, struct.pack('I', index)) + _attr(6, peer)
    writer = csv.writer(stream)
    writer.writerow(FIELDS)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16) as sock:
        sock.settimeout(2)
        family = _num(_query(sock, 16, 3, _attr(2, b'nl80211\0')), 1)
        while not stop.is_set():
            try:
                reply = _query(sock, family, 17, request)  # NL80211_CMD_GET_STATION
                if reply[6] != peer:
                    raise ValueError('Unexpected station MAC')
                info = _attrs(reply[21])  # NL80211_ATTR_STA_INFO
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    raise
                info = {}  # between cases, or while switching listen intervals
            writer.writerow([datetime.now().astimezone().isoformat(),
                             _num(info, 1), _num(info, 7, True), _num(info, 13, True),
                             _rate(info, 14), _rate(info, 8), _num(info, 9), _num(info, 10),
                             _num(info, 11), _num(info, 12),
                             _num(info, 23) if 23 in info else _num(info, 2)])
            stream.flush()
            stop.wait(.02)
