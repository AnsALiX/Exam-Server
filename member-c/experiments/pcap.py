"""Cuts packet captures down to their headers, so that no payload is kept.

Owner: Member C

    python -m experiments.pcap in.pcap out.pcap

Design
------
tcpdump can only keep the first N bytes of a packet. Any N large enough for the longest
TCP header (with options) also keeps the start of the payload of other packets, and the
payload holds answers and, in some messages, tokens. So we capture 128 bytes, then rewrite
the file: each TCP/IPv4 packet is cut after its TCP header, any other IPv4 packet after its
IP header. The original length stays in the record, so Wireshark still shows how large each
packet was, and sequence numbers, flags, windows and options are all there.

Only the classic pcap format with Ethernet frames is supported, which is what
"tcpdump -i eth0 -w" writes. Anything else is an error, never silently copied.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

_MAGIC = {
    b"\xd4\xc3\xb2\xa1": "<",  # microseconds, little-endian
    b"\xa1\xb2\xc3\xd4": ">",
    b"\x4d\x3c\xb2\xa1": "<",  # nanoseconds
    b"\xa1\xb2\x3c\x4d": ">",
}
_ETHERNET = 1
_IPV4 = 0x0800
_TCP = 6


class PcapError(Exception):
    pass


def header_length(frame: bytes) -> int:
    """How many bytes of this Ethernet frame are headers."""
    if len(frame) < 14 or int.from_bytes(frame[12:14], "big") != _IPV4:
        return min(len(frame), 14)  # ARP and the like: keep the Ethernet header only
    ip = 14
    if len(frame) < ip + 20:
        return len(frame)
    ip_length = (frame[ip] & 0x0F) * 4
    if frame[ip + 9] != _TCP:
        return min(len(frame), ip + ip_length)
    tcp = ip + ip_length
    if len(frame) < tcp + 13:
        return len(frame)
    return min(len(frame), tcp + (frame[tcp + 12] >> 4) * 4)


def strip_payload(source: Path, target: Path) -> tuple[int, int]:
    """Write target with headers only. Returns (packets, payload bytes removed)."""
    data = source.read_bytes()
    if len(data) < 24 or data[:4] not in _MAGIC:
        raise PcapError(f"{source}: not a pcap file")
    order = _MAGIC[data[:4]]
    if struct.unpack(order + "I", data[20:24])[0] != _ETHERNET:
        raise PcapError(f"{source}: not an Ethernet capture")
    out = bytearray(data[:24])
    position, packets, removed = 24, 0, 0
    while position + 16 <= len(data):
        seconds, fraction, captured, original = struct.unpack(order + "IIII", data[position : position + 16])
        frame = data[position + 16 : position + 16 + captured]
        if len(frame) < captured:
            break  # the last packet of a ring file that was still being written
        keep = header_length(frame)
        out += struct.pack(order + "IIII", seconds, fraction, keep, original) + frame[:keep]
        removed += captured - keep
        packets += 1
        position += 16 + captured
    target.write_bytes(bytes(out))
    return packets, removed


if __name__ == "__main__":
    count, cut = strip_payload(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"{count} packets, {cut} payload bytes removed")
