"""Over-the-air frame format.

On air (MSB first):
    PREAMBLE  64 x 0xAA        clock/AGC/carrier acquisition; its last 16 bits are part of the
                               48-bit correlation pattern used by the GNU Radio Frame Sync block
    SYNC      0x1ACFFC1D       32-bit frame delimiter (CCSDS attached sync marker)
  ---- body (what the Frame Sync block hands to Python) ----
    TYPE      1 byte  low nibble = packet type, bit 4 = MORE-FRAGMENTS flag,
                      bit 5 = GROUP flag (4-node: message was sent to ALL)
                      bit 6 = START flag (TYPE_FILE: first packet of a file / voice transfer)
                      bit 7 = POLL flag  (TYPE_FILE: last frame of a burst, receiver answers with one
                              cumulative ACK for the whole burst - see protocol.py)
    SOURCE    1 byte  sender address
    DEST      1 byte  intended receiver address
    SEQ       1 byte  sequence number (stop-and-wait, wraps at 256)
    LENGTH    1 byte  payload length (0..MAX_PAYLOAD)
    PAYLOAD   LENGTH bytes (UTF-8 text fragment for DATA, file bytes for FILE, empty for ACK/HEARTBEAT)
    CRC16     2 bytes CRC-16/CCITT over TYPE..PAYLOAD
LENGTH is at fixed body offset 4: src/gnuradio/epy/epy_frame_sync.py relies on that.
"""
from dataclasses import dataclass

from .crc import CRC_LEN, append_crc, split_crc, crc16_ccitt

PREAMBLE = bytes([0xAA]) * 64
SYNC_WORD = bytes.fromhex("1ACFFC1D")

TYPE_DATA = 1
TYPE_ACK = 2
TYPE_CTRL = 3              # control message (reliable, ACKed like DATA): cancel / delete notices, see protocol.py
TYPE_HEARTBEAT = 4
TYPE_FILE = 8              # file / voice-message chunk (reliable, ACKed exactly like DATA; see filexfer.py)
TYPE_MASK = 0x0F
FLAG_MORE = 0x10
FLAG_START = 0x40          # TYPE_FILE: first chunk of a transfer (carries the transfer header)
FLAG_GROUP = 0x20          # 4-node: payload belongs to a message sent to ALL nodes
FLAG_POLL = 0x80           # TYPE_FILE: "ACK now" (last frame of a windowed burst)
ADDR_BROADCAST = 0xFF      # 4-node: DEST for heartbeats (every node processes, hub relays)
TYPE_NAMES = {TYPE_DATA: "DATA", TYPE_ACK: "ACK", TYPE_CTRL: "CTRL", TYPE_HEARTBEAT: "HEARTBEAT", TYPE_FILE: "FILE"}

HEADER_LEN = 5
ABS_MAX_PAYLOAD = 200


class PacketError(Exception):
    """Malformed frame (length inconsistency, unknown type)."""


class CRCError(PacketError):
    """CRC mismatch: the frame was damaged on the air."""


@dataclass
class Packet:
    ptype: int
    src: int
    dst: int
    seq: int
    payload: bytes = b""
    more: bool = False
    group: bool = False
    start: bool = False
    poll: bool = False

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.ptype, "TYPE%d" % self.ptype)

    def to_body(self) -> bytes:
        if len(self.payload) > ABS_MAX_PAYLOAD:
            raise PacketError("payload too long")
        t = (self.ptype & TYPE_MASK) | (FLAG_MORE if self.more else 0) | (FLAG_GROUP if self.group else 0) \
            | (FLAG_START if self.start else 0) | (FLAG_POLL if self.poll else 0)
        head = bytes([t, self.src & 0xFF, self.dst & 0xFF, self.seq & 0xFF, len(self.payload)])
        return append_crc(head + self.payload)

    def to_frame(self, preamble_bytes: int = len(PREAMBLE)) -> bytes:
        """preamble_bytes < 64 is used for frames that follow the previous one without a gap (receiver loops
        are still locked); the frame sync only needs the last 2 preamble bytes + the sync word."""
        return PREAMBLE[:max(4, preamble_bytes)] + SYNC_WORD + self.to_body()

    @staticmethod
    def from_body(body: bytes) -> "Packet":
        if len(body) < HEADER_LEN + CRC_LEN:
            raise PacketError("body too short (%d bytes)" % len(body))
        data, rx_crc = split_crc(body)
        if crc16_ccitt(data) != rx_crc:
            raise CRCError("CRC mismatch")
        t, src, dst, seq, length = data[:HEADER_LEN]
        payload = data[HEADER_LEN:]
        if length != len(payload):
            raise PacketError("length field %d != payload %d" % (length, len(payload)))
        ptype = t & TYPE_MASK
        if ptype not in TYPE_NAMES:
            raise PacketError("unknown packet type %d" % ptype)
        return Packet(ptype, src, dst, seq, payload, bool(t & FLAG_MORE), bool(t & FLAG_GROUP), bool(t & FLAG_START),
                      bool(t & FLAG_POLL))
