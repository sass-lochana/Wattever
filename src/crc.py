"""CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no xorout).

CRC is an ERROR-DETECTION code only.  It tells the receiver that a frame was damaged; it
cannot repair it.  Damaged frames are dropped and recovered by ACK timeout + retransmission.
"""

CRC_LEN = 2


def _make_table():
    table = []
    for n in range(256):
        c = n << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
        table.append(c)
    return tuple(table)


_TABLE = _make_table()


def crc16_ccitt(data: bytes, init: int = 0xFFFF) -> int:
    crc = init
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _TABLE[((crc >> 8) ^ b) & 0xFF]
    return crc


def append_crc(data: bytes) -> bytes:
    """CRC insertion: data || CRC16 (big endian)."""
    return data + crc16_ccitt(data).to_bytes(CRC_LEN, "big")


def split_crc(frame: bytes):
    """CRC extraction: returns (data, received_crc)."""
    if len(frame) < CRC_LEN:
        raise ValueError("frame shorter than CRC")
    return frame[:-CRC_LEN], int.from_bytes(frame[-CRC_LEN:], "big")


def verify_crc(frame: bytes) -> bool:
    """CRC verification of data||CRC."""
    try:
        data, rx = split_crc(frame)
    except ValueError:
        return False
    return crc16_ccitt(data) == rx
