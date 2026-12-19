"""Describe an Ogg Opus byte stream without decoding it (measurement, #334).

Discord voice sends one Opus packet per 20 ms tick, so whether a provider's
packets are 20 ms long decides whether its output can be played as-is. This
reads only container framing and each packet's one-byte table of contents
(RFC 6716 section 3.1, RFC 7845 section 5.1).
"""

_HEADER_BYTES = 27


def _frame_us(config: int) -> int:
    if config < 12:  # SILK
        return (10_000, 20_000, 40_000, 60_000)[config & 3]
    if config < 16:  # hybrid
        return (10_000, 20_000)[config & 1]
    return (2_500, 5_000, 10_000, 20_000)[config & 3]  # CELT


def _packet_us(packet: bytes) -> int:
    code = packet[0] & 3
    if code == 0:
        frames = 1
    elif code < 3:
        frames = 2
    else:
        if len(packet) < 2:
            raise ValueError("truncated Opus packet")
        frames = packet[1] & 0x3F
    return frames * _frame_us(packet[0] >> 3)


def _packets(data: bytes) -> list[bytes]:
    packets: list[bytes] = []
    partial = b""
    position = 0
    while position < len(data):
        header = data[position : position + _HEADER_BYTES]
        if len(header) < _HEADER_BYTES or header[:4] != b"OggS":
            raise ValueError("not an Ogg page")
        segments = data[position + _HEADER_BYTES : position + _HEADER_BYTES + header[26]]
        if len(segments) < header[26]:
            raise ValueError("truncated Ogg page")
        position += _HEADER_BYTES + header[26]
        for length in segments:
            partial += data[position : position + length]
            position += length
            if length < 255:
                packets.append(partial)
                partial = b""
        if position > len(data):
            raise ValueError("truncated Ogg page")
    return packets


def inspect_ogg_opus(data: bytes) -> dict:
    """Packet count, distinct packet durations (microseconds), channel count
    and total audio length of an Ogg Opus stream. Raises ValueError if it is
    not one."""
    packets = _packets(data)
    if len(packets) < 2 or packets[0][:8] != b"OpusHead" or len(packets[0]) < 19:
        raise ValueError("missing Opus identification header")
    audio = [packet for packet in packets[2:] if packet]
    durations = [_packet_us(packet) for packet in audio]
    return {
        "packets": len(audio),
        "packet_us": sorted(set(durations)),
        "channels": packets[0][9],
        "audio_ms": round(sum(durations) / 1000),
    }
