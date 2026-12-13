"""Reliable link layer: addressing, ACK, timeout/retransmission, duplicate detection.

4-NODE VERSION (hub / repeater topology, same two RF frequencies as the 2-node system):

    hub   (NODE_A)        : TX f_down (1395.0 MHz)  RX f_up   (1396.2 MHz)
    spokes (NODE_B/C/D)   : TX f_up   (1396.2 MHz)  RX f_down (1395.0 MHz)

  Spokes cannot hear each other (they all listen on f_down), so the hub REPEATS every frame it
  hears on f_up that is not addressed to itself (DATA, ACK, FILE and broadcast frames) on f_down.
  ACKs are end-to-end: B -> (hub relays) -> C, C's ACK -> (hub relays) -> B.  The hub does not
  run ARQ for relayed frames; the end nodes' retransmissions recover any loss on either hop.

TEXT (TYPE_DATA) - stop-and-wait, per destination (unchanged):
    send -> wait ACK_TIMEOUT -> retransmit (<= MAX_RETRIES times) -> FAILED
    A message to "ALL" is sent as one reliable unicast copy per peer (each copy gets its own
    ✓/✗ status) with the GROUP flag set so receivers can display it as a group message.
  Receiver: ALWAYS (re)send ACK -> drop if (SRC, SEQ) already seen -> reassemble -> deliver.

FILES / VOICE (TYPE_FILE) - SPEED-UP VERSION: windowed burst ARQ (selective repeat, block ACK)
    The old version sent one 96-byte chunk and then waited a whole round trip (2 hops each way
    spoke-to-spoke) for its ACK, so the radio was idle most of the time.  Now:
      * the sender transmits a BURST of up to `file_window` chunks back to back; only the last frame
        of the burst carries the POLL flag;
      * the receiver keeps chunks that arrive after a gap and answers each POLL with ONE ACK:
        ACK.seq = last chunk received in order, payload = FILE-ACK marker, status, transfer id,
        seq of the POLL answered, and a bitmap of the chunks it already holds beyond the gap;
      * the next burst carries only chunks somebody is still missing (lost ones first, then new ones),
        so a lost chunk costs one retransmitted frame, not a timeout.  If every receiver has answered
        the POLL the next burst is sent at once; a timeout is only needed when the POLL or its ACK was lost.
    "ALL" transfers are sent ONCE as a broadcast (DST = 0xFF): the hub's downlink reaches every spoke
    at the same time, so the data is on the air once instead of three times.  Every receiver keeps its
    own cumulative ACK; spokes answer in staggered ACK slots (`ack_slot_s`) so their ACKs do not
    collide on the shared uplink.  A receiver that keeps failing is dropped (FAILED) without holding
    up the others.
    Receivers reject a bad / oversized transfer and a CRC-32 mismatch with a REJECT ACK, so the
    sender fails at once instead of retrying 15 times.
    File frames use their own 8-bit sequence counter so a fast transfer (hundreds of chunks in a few
    seconds) can never make a later text message look like a duplicate.
"""
import io
import os
import random
import shutil
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, field

from . import filexfer
from .packet import (ADDR_BROADCAST, Packet, PREAMBLE, SYNC_WORD, TYPE_ACK, TYPE_CTRL, TYPE_DATA, TYPE_FILE,
                     TYPE_HEARTBEAT)

QUEUED, SENDING, RETRANSMITTING, DELIVERED, FAILED = (
    "QUEUED", "SENDING", "RETRANSMITTING", "DELIVERED", "FAILED")
CANCELLED, DECLINED = "CANCELLED", "DECLINED"     # stopped by the sender / refused (stopped) by the receiver
FINAL_STATES = (DELIVERED, FAILED, CANCELLED, DECLINED)
# control messages (TYPE_CTRL payload: op, ref kind, ref seq, ref crc32[4])
CTRL_CANCEL, CTRL_DELETE = 1, 2
REF_TEXT, REF_XFER = 1, 2        # unicast text (seq of 1st fragment, crc32 of text) / windowed transfer (id, crc32 of START)
MAX_TEXT_BYTES = 65536
ALL = "ALL"
ROLE_HUB, ROLE_SPOKE = "hub", "spoke"

# FILE ACK payload: MAGIC, status, transfer id (seq of the START chunk), seq of the POLL frame answered
FACK_MAGIC = 0xF1
FACK_OK, FACK_REJECT, FACK_NOSTATE, FACK_DECLINED = 0, 1, 2, 3
MAX_WINDOW = 64                    # must stay < 128 (8-bit sequence numbers)
FRAME_OVERHEAD = len(PREAMBLE) + len(SYNC_WORD) + 5 + 2


class Stats:
    FIELDS = ("packets_sent", "packets_received", "acks_received", "acks_sent", "crc_errors",
              "retransmissions", "packets_dropped", "duplicates", "stray_acks",
              "relayed", "overheard", "tx_bytes", "rx_bytes")

    def __init__(self):
        self._lock = threading.Lock()
        for f in self.FIELDS:
            setattr(self, f, 0)
        self.last_snr_db = float("nan")

    def inc(self, name, n=1):
        with self._lock:
            setattr(self, name, getattr(self, name) + n)

    def snapshot(self) -> dict:
        with self._lock:
            d = {f: getattr(self, f) for f in self.FIELDS}
            d["last_snr_db"] = self.last_snr_db
            return d


def split_utf8(text: str, limit: int):
    """Split text into UTF-8 chunks <= limit bytes without cutting a character."""
    chunks, cur, size = [], [], 0
    for ch in text:
        b = len(ch.encode("utf-8"))
        if size + b > limit and cur:
            chunks.append("".join(cur).encode("utf-8"))
            cur, size = [], 0
        cur.append(ch)
        size += b
    if cur or not chunks:
        chunks.append("".join(cur).encode("utf-8"))
    return chunks


@dataclass
class _OutMsg:
    msg_id: int
    chunks: list
    text: str = ""
    dests: list = field(default_factory=list)     # node names
    group: bool = False
    kind: int = 0                                  # 0 = text, else filexfer.KIND_FILE / KIND_AUDIO / KIND_TEXT
    ctrl: tuple = None                             # control message: (op, msg_id it refers to)


class RateMeter:
    """Live transfer speed: exponentially smoothed bytes/s, updated at most every 0.4 s."""

    def __init__(self, now=None):
        self.t0 = time.time() if now is None else now
        self.last_t, self.last_b, self.rate = self.t0, 0, 0.0

    def update(self, done, now=None):
        now = time.time() if now is None else now
        dt = now - self.last_t
        if dt >= 0.4:
            inst = max(0.0, (done - self.last_b) / dt)
            self.rate = inst if self.rate == 0 else 0.6 * self.rate + 0.4 * inst
            self.last_t, self.last_b = now, done
        elif self.rate == 0 and now > self.t0:
            self.rate = done / max(now - self.t0, 1e-3) if done else 0.0
        return self.rate

    def average(self, done, now=None):
        now = time.time() if now is None else now
        return done / max(now - self.t0, 1e-3)


class _FileTx:
    """Sender-side state of one windowed transfer (shared with the RX thread under ReliableLink._fcv)."""

    def __init__(self, seq0, total, receivers):
        self.seq0 = seq0
        self.total = total
        self.cum = {a: -1 for a in receivers}      # receiver addr -> highest chunk index ACKed in order
        self.have = {a: set() for a in receivers}  # receiver addr -> chunk indexes held beyond the gap
        self.rejected = set()
        self.declined = set()
        self.responded = set()                     # receivers that answered the current POLL
        self.heard = set()                         # receivers that sent any valid ACK during this burst
        self.first_resp = None                     # time of the first answer to the current POLL
        self.poll_seq = None
        self.sent_max = -1


class ReliableLink:
    def __init__(self, local_id, address_book, send_frame, log, stats,
                 on_message, on_status, role=ROLE_SPOKE, hub_id=None, ack_timeout=1.5,
                 max_retries=5, max_payload=96, heartbeat_interval=3.0, dup_window=60.0,
                 on_file=None, on_progress=None, on_file_progress=None, file_dir="received",
                 max_file_bytes=100000, file_max_retries=15, file_window=8, ack_slot=0.06,
                 symbol_rate=50000, file_window_max=32, short_preamble=16, on_notice=None, on_control=None):
        self.local_id = local_id
        self.local_addr = address_book[local_id]
        self.addr_of = dict(address_book)                         # name -> address
        self.name_of = {v: k for k, v in address_book.items()}    # address -> name
        self.peers = [n for n in address_book if n != local_id]
        self.role = role
        self.is_hub = role == ROLE_HUB
        self.hub_id = hub_id
        self.hub_addr = address_book.get(hub_id) if hub_id else None
        self.send_frame = send_frame
        self.log = log
        self.stats = stats
        self.on_message = on_message          # (src_name, text, group)
        self.on_status = on_status            # (msg_id, dest_name, status, text)
        self.ack_timeout = float(ack_timeout)
        self.max_retries = int(max_retries)
        self.max_payload = int(max_payload)
        self.heartbeat_interval = float(heartbeat_interval)
        self.dup_window = float(dup_window)
        self.on_file = on_file or (lambda *a: None)                    # (src, kind, name, path, size, group, ok, note)
        self.on_progress = on_progress or (lambda *a: None)            # (msg_id, dest, bytes_done, bytes_total, B/s, eta_s)
        self.on_file_progress = on_file_progress or (lambda *a: None)  # (src, kind, name, bytes_done, bytes_total, B/s)
        self.measured_rate = 0.0                   # file bytes/s of the last finished transfer (ETA estimates)
        self.on_notice = on_notice or (lambda *a: None)      # (msg_id, dest, op, status): cancel/delete notice sent?
        self.on_control = on_control or (lambda *a: None)    # (src, op, ref): a peer cancelled / deleted a message
        self.sent_refs = {}                        # msg_id -> {dest name: ref} (to cancel / delete it later)
        self.short_preamble = max(4, min(len(PREAMBLE), int(short_preamble)))
        self._tx_lock = threading.Lock()
        self._tx_busy_until = 0.0                  # estimated end of what this node has queued for the air
        self.file_dir = file_dir
        self.max_file_bytes = int(max_file_bytes)
        self.file_max_retries = int(file_max_retries)    # bursts without progress before a receiver fails
        self.file_window = max(1, min(MAX_WINDOW, int(file_window)))
        # bursts grow 8 -> 16 -> 32 chunks while the receivers keep answering (amortises the round trip:
        # ~80 % of the raw channel for large files) and fall back to file_window after an unanswered burst
        self.file_window_max = max(self.file_window, min(MAX_WINDOW, int(file_window_max)))
        self.ack_slot = float(ack_slot)
        self.symbol_rate = float(symbol_rate)
        self._cancelled = set()
        self._file_rx = {}                         # src addr -> in-progress incoming transfer
        self._file_done = {}                       # src addr -> last finished/rejected transfer (duplicates)

        self._cv = threading.Condition()
        self._out = deque()
        self._msg_counter = 0
        self._seq = random.randrange(256)          # text: random start, a restarted node never collides
        self._fseq = random.randrange(256)         # files: separate counter (see module docstring)
        self._hb_seq = 0
        self._inflight = None                      # (dest_addr, seq) text frame waiting for ACK
        self._ack_evt = threading.Event()
        self._fcv = threading.Condition()          # file transfer: sender <-> RX thread
        self._ftx = None
        self._srtt = {}                            # file transfers: (smoothed round trip, variance) per destination
        self._recent = {}                          # (src, seq) -> time first seen (text duplicates)
        self._frag = {}                            # src -> [chunks]
        self._frag_t = {}                          # src -> time of last chunk
        self._frag_first = {}                      # src -> seq of the first fragment (message reference)
        self._rx_lock = threading.Lock()
        self.last_rx = {}                          # peer name -> time last heard (directly or relayed)
        self.peer_snr = {}                         # peer name -> SNR of last frame from it (last hop)
        self.last_tx = 0.0                         # own-originated frames only (relays don't count)
        self._uplink_busy_until = 0.0              # spoke: uplink in use by another node (see _defer_uplink)
        self._uplink_data = {}                     # spoke: src addr -> until when its burst occupies the uplink
        self._other_spoke_seen = 0.0               # spoke: last frame heard from another spoke (uplink shared)
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._worker, name="arq", daemon=True),
                         threading.Thread(target=self._heartbeat, name="hb", daemon=True)]

    # ------------------------------------------------------------ public
    def start(self):
        for t in self._threads:
            t.start()

    def stop(self):
        self._stop.set()
        self._ack_evt.set()
        with self._cv:
            self._cv.notify_all()
        with self._fcv:
            self._fcv.notify_all()
        for t in self._threads:
            t.join(timeout=2.0)
        with self._rx_lock:                      # unfinished incoming transfers: remove partial files
            for st in list(self._file_rx.values()):
                self._drop_partial(st)
            self._file_rx.clear()

    def _fresh(self, t) -> bool:
        return t > 0 and (time.time() - t) < 4 * self.heartbeat_interval

    def peer_online(self, name) -> bool:
        return self._fresh(self.last_rx.get(name, 0.0))

    @property
    def connected(self) -> bool:
        """Hub: at least one spoke heard.  Spoke: the hub (repeater) is heard."""
        if self.is_hub:
            return any(self.peer_online(p) for p in self.peers)
        return self.peer_online(self.hub_id)

    def _resolve(self, dest):
        if dest == ALL:
            return list(self.peers), True
        if dest in self.peers:
            return [dest], False
        raise ValueError("unknown destination %r (choose %s)" % (dest, ", ".join([ALL] + self.peers)))

    def send_text(self, text: str, dest: str = ALL) -> int:
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        dests, group = self._resolve(dest)
        data = text.encode("utf-8")
        if len(data) > MAX_TEXT_BYTES:
            raise ValueError("message too long (max %d bytes; send it as a file)" % MAX_TEXT_BYTES)
        with self._cv:
            self._msg_counter += 1
            mid = self._msg_counter
            if group and len(dests) > 1:
                # SPEED: a message to ALL goes on the air ONCE (broadcast, every node ACKs in its slot)
                # instead of one stop-and-wait copy per node
                chunks = filexfer.ChunkSource(filexfer.KIND_TEXT, filexfer.CODEC_RAW, "msg", self.max_payload, data=data)
                self._out.append(_OutMsg(mid, chunks, text, dests, group, filexfer.KIND_TEXT))
            else:
                self._out.append(_OutMsg(mid, split_utf8(text, self.max_payload), text, dests, group))
            self._cv.notify()
        for d in dests:
            self.on_status(mid, d, QUEUED, text)
        return mid

    def send_file(self, data: bytes, name: str, kind: int = filexfer.KIND_FILE,
                  codec: int = filexfer.CODEC_RAW, dest: str = ALL) -> int:
        """Queue a file / voice message held in memory (reliable, windowed).  Returns the message id."""
        return self._queue_file(filexfer.ChunkSource(kind, codec, name, self.max_payload, data=data), dest)

    def send_path(self, path: str, name: str = None, kind: int = filexfer.KIND_FILE,
                  codec: int = filexfer.CODEC_RAW, dest: str = ALL) -> int:
        """Queue a file on disk; it is read chunk by chunk while sending (up to 4 GiB)."""
        return self._queue_file(filexfer.ChunkSource(kind, codec, name or os.path.basename(path), self.max_payload,
                                                     path=path), dest)

    def _queue_file(self, chunks, dest):
        if not chunks.size:
            raise ValueError("empty file")
        if chunks.size > self.max_file_bytes:
            raise ValueError("file too large: %s (limit %s; raise max_file_bytes in the config)" % (
                filexfer.human_size(chunks.size), filexfer.human_size(self.max_file_bytes)))
        kind, name = chunks.kind, chunks.name
        dests, group = self._resolve(dest)
        label = "%s %s (%s)" % ("[voice]" if kind == filexfer.KIND_AUDIO else "[file]", name,
                                filexfer.human_size(chunks.size))
        with self._cv:
            self._msg_counter += 1
            mid = self._msg_counter
            self._out.append(_OutMsg(mid, chunks, label, dests, group, kind))
            self._cv.notify()
        for d in dests:
            self.on_status(mid, d, QUEUED, label)
        return mid

    def cancel(self, msg_id: int):
        """Abort a queued / running transfer.  Remaining destinations become CANCELLED; receivers that had
        already started receiving it get a cancel notice (their partial file is removed)."""
        self._cancelled.add(msg_id)
        with self._fcv:
            self._fcv.notify_all()

    def delete(self, msg_id: int) -> int:
        """'Delete for everyone': stop the message if it is still going and tell every node that got (part of)
        it.  Returns the number of notices queued; their delivery is reported through on_notice."""
        self.cancel(msg_id)
        refs = dict(self.sent_refs.get(msg_id, {}))
        for dest, ref in refs.items():
            self._queue_ctrl(CTRL_DELETE, msg_id, dest, ref)
        return len(refs)

    def _queue_ctrl(self, op, msg_id, dest, ref):
        kind, seq, crc = ref
        payload = bytes([op, kind, seq & 0xFF]) + (crc & 0xFFFFFFFF).to_bytes(4, "big")
        m = _OutMsg(0, [payload], "", [dest], False, 0, (op, msg_id))
        with self._cv:
            self._out.appendleft(m)                # notices jump the queue
            self._cv.notify()

    def decline(self, src_name: str) -> bool:
        """Receiver: stop the transfer currently coming from src_name; the sender is told at once (DECLINED)."""
        addr = self.addr_of.get(src_name)
        with self._rx_lock:
            st = self._file_rx.pop(addr, None)
            if st is None:
                return False
            self._drop_partial(st)
            last = (st["next"] - 1) & 0xFF
            self._file_done[addr] = {"xid": st["xid"], "last": last, "status": FACK_DECLINED, "t": time.time(),
                                     "hdr": st["hdr"]}
        ack = Packet(TYPE_ACK, self.local_addr, addr, last, bytes([FACK_MAGIC, FACK_DECLINED, st["xid"], 0]))
        self._tx(ack)
        self.log.log("MESSAGE", "FILE from %s %s: stopped by this node (declined)" % (src_name, st["name"]))
        self.on_file(src_name, st["kind"], st["name"], None, st["written"], st["group"], False,
                     "you stopped this transfer", (REF_XFER, st["xid"], st["hdr"]))
        return True

    # ------------------------------------------------------------ TX side
    def _emit(self, pkt: Packet) -> bytes:
        """Hand a frame to the radio.  SPEED: when this node's transmitter is still busy with earlier frames
        (a burst, or the hub repeating a burst), the new frame follows without a gap, the receiver's AGC /
        timing / carrier loops are still locked, and a short preamble (short_preamble bytes instead of 64) is
        enough - about 20 % more file data per second.  After a gap the full 64-byte preamble is used."""
        body = pkt.to_body()
        with self._tx_lock:
            now = time.time()
            pre = self.short_preamble if now < self._tx_busy_until - 0.005 else len(PREAMBLE)
            frame = pkt.to_frame(pre)
            self._tx_busy_until = max(now, self._tx_busy_until) + (len(frame) * 8 + 32) / self.symbol_rate
            self.send_frame(frame)
        self.stats.inc("tx_bytes", len(frame))
        return frame

    def _tx(self, pkt: Packet, note=""):
        self._emit(pkt)
        self.last_tx = time.time()
        if pkt.ptype in (TYPE_DATA, TYPE_FILE, TYPE_CTRL):
            self.stats.inc("packets_sent")
        elif pkt.ptype == TYPE_ACK:
            self.stats.inc("acks_sent")
        if pkt.ptype != TYPE_HEARTBEAT:
            self.log.log("TX", "%s seq=%d src=%s dest=%s len=%d%s" % (
                pkt.type_name, pkt.seq, self._name(pkt.src), self._name(pkt.dst), len(pkt.payload), note))

    def _relay(self, pkt: Packet):
        """Hub only: repeat a frame heard on the uplink onto the downlink (unchanged)."""
        self._emit(pkt)
        self.stats.inc("relayed")
        if pkt.ptype != TYPE_HEARTBEAT:
            self.log.log("RELAY", "%s seq=%d src=%s dest=%s len=%d" % (
                pkt.type_name, pkt.seq, self._name(pkt.src), self._name(pkt.dst), len(pkt.payload)))

    def _name(self, addr):
        if addr == ADDR_BROADCAST:
            return ALL
        return self.name_of.get(addr, "0x%02X" % addr)

    def _airtime(self, payload_len: int) -> float:
        return ((FRAME_OVERHEAD + payload_len) * 8 + 32) / self.symbol_rate

    def _worker(self):
        while not self._stop.is_set():
            with self._cv:
                while not self._out and not self._stop.is_set():
                    self._cv.wait(0.5)
                if self._stop.is_set():
                    return
                msg = self._out.popleft()
            try:
                self._deliver(msg)
            except Exception as e:           # never kill the ARQ thread
                self.log.log("ERROR", "send msg=%d failed: %r" % (msg.msg_id, e))
                for d in msg.dests:
                    self.on_status(msg.msg_id, d, FAILED, msg.text)

    def _deliver(self, msg: _OutMsg):
        if msg.kind:
            try:
                msg.chunks.prepare()             # CRC-32 of the whole file (streamed from disk)
                if msg.group and len(msg.dests) > 1:
                    self._send_file_windowed(msg, msg.dests, multicast=True)
                else:
                    for d in msg.dests:
                        if self._stop.is_set():
                            return
                        self._send_file_windowed(msg, [d], multicast=False)
            finally:
                msg.chunks.close()
            return
        for dest in msg.dests:
            if self._stop.is_set():
                return
            self._deliver_to(msg, dest)

    # ---- text: stop-and-wait (unchanged behaviour)
    def _status(self, msg: _OutMsg, dest: str, status: str):
        if msg.ctrl:                              # cancel / delete notice: reported against the message it refers to
            self.on_notice(msg.ctrl[1], dest, msg.ctrl[0], status)
        else:
            self.on_status(msg.msg_id, dest, status, msg.text)

    def _deliver_to(self, msg: _OutMsg, dest: str):
        self._status(msg, dest, SENDING)
        dst = self.addr_of[dest]
        total = len(msg.chunks)
        ptype = TYPE_CTRL if msg.ctrl else TYPE_DATA
        for i, chunk in enumerate(msg.chunks):
            if not msg.ctrl and msg.msg_id in self._cancelled:
                self.log.log("MESSAGE", "CANCELLED msg=%d dest=%s" % (msg.msg_id, dest))
                self._status(msg, dest, CANCELLED)
                if i:                            # part of it is already there: tell the receiver to drop it
                    self._queue_ctrl(CTRL_CANCEL, msg.msg_id, dest, self.sent_refs[msg.msg_id][dest])
                return
            seq = self._seq
            self._seq = (self._seq + 1) & 0xFF
            if i == 0 and not msg.ctrl:          # reference to this copy, for "delete for everyone"
                self.sent_refs.setdefault(msg.msg_id, {})[dest] = (
                    REF_TEXT, seq, zlib.crc32(msg.text.encode("utf-8")))
            # START marks the first fragment: the receiver then discards leftovers of an earlier message from
            # us that failed half-way (they used to be glued in front of the next message)
            pkt = Packet(ptype, self.local_addr, dst, seq, chunk, more=i < total - 1, group=msg.group,
                         start=(i == 0))
            if not self._send_reliable(pkt, msg, dest):
                self.log.log("MESSAGE", "DELIVERY FAILED seq=%d dest=%s after %d retries" % (
                    seq, dest, self.max_retries))
                self._status(msg, dest, FAILED)
                return
        self.log.log("MESSAGE", "DELIVERED %s=%d dest=%s" % ("notice for msg" if msg.ctrl else "msg",
                                                            msg.ctrl[1] if msg.ctrl else msg.msg_id, dest))
        self._status(msg, dest, DELIVERED)

    def _send_reliable(self, pkt: Packet, msg: _OutMsg, dest: str) -> bool:
        self._ack_evt.clear()
        self._inflight = (pkt.dst, pkt.seq)
        try:
            retries = self.max_retries
            for attempt in range(retries + 1):
                if self._stop.is_set():
                    return False
                if attempt:
                    self.stats.inc("retransmissions")
                    self._status(msg, dest, RETRANSMITTING)
                    self.log.log("RETRY", "seq=%d dest=%s attempt=%d/%d" % (
                        pkt.seq, dest, attempt, retries))
                self._tx(pkt, " retry=%d" % attempt if attempt else "")
                # random jitter also de-synchronises spokes that collided on the shared uplink
                if self._ack_evt.wait(self.ack_timeout * (1.0 + 0.25 * random.random())):
                    return not self._stop.is_set()
            return False
        finally:
            self._inflight = None

    # ---- files / voice: windowed burst ARQ
    def _n_uplink_ackers(self, receivers):
        """How many receivers answer on the shared uplink (spokes) -> number of ACK slots needed."""
        return sum(1 for a in receivers if a != self.hub_addr)

    def _defer_uplink(self):
        """Spoke only, before a burst: the spokes cannot hear each other's uplink, but they DO hear the hub
        repeat it.  While another spoke's frames are being repeated the shared uplink is busy, so wait
        (bounded) instead of colliding with its burst ("carrier sense through the repeater")."""
        if self.is_hub:
            return
        give_up = time.time() + 2.0 * self.ack_timeout
        while not self._stop.is_set() and time.time() < give_up and time.time() < self._uplink_busy_until:
            time.sleep(max(0.001, self._uplink_busy_until - time.time()) + random.uniform(0, 0.5) * self._airtime(0))

    def _note_uplink(self, pkt: Packet, now: float):
        if pkt.src not in (self.hub_addr, self.local_addr) and pkt.dst != self.local_addr:
            self._other_spoke_seen = now         # another spoke talking to someone else: uplink is shared
        """Spoke: a downlink frame tells us the uplink is busy - the hub repeating another spoke's frame
        (more may follow), or a POLL / file frame that other spokes are about to answer in their ACK slots."""
        if pkt.dst == self.local_addr:
            # addressed to me: its sender is now waiting for MY answer - never a reason to hold back
            if pkt.poll:
                self._uplink_data.pop(pkt.src, None)
            return
        busy = 0.0
        if pkt.src != self.hub_addr:
            busy = 3.0 * self._airtime(self.max_payload)
            if pkt.poll:                         # last frame of that spoke's burst: its data is over
                self._uplink_data.pop(pkt.src, None)
            else:
                self._uplink_data[pkt.src] = now + busy
        if pkt.ptype == TYPE_FILE and pkt.poll:
            n_spokes = sum(1 for a in self.name_of if a != self.hub_addr)
            busy = max(busy, (n_spokes + 1) * self.ack_slot + 2.0 * self._airtime(12))
        if busy:
            self._uplink_busy_until = max(self._uplink_busy_until, now + busy)

    def _send_file_windowed(self, msg: _OutMsg, dests, multicast: bool):
        recv = {self.addr_of[d]: d for d in dests}
        total = len(msg.chunks)
        seq0 = self._fseq
        self._fseq = (self._fseq + total) & 0xFF
        st = _FileTx(seq0, total, recv)
        active = set(recv)
        responsive = set(recv)                    # answered the last POLL: these drive retransmissions
        t0 = time.time()
        meter = RateMeter(t0)
        src = msg.chunks
        size = src.size

        def report(final=False):
            if msg.kind == filexfer.KIND_TEXT:   # chat text: no progress bar
                return 0
            done = size if final else src.data_bytes(min(st.cum[a] for a in active) + 1) if active else size
            rate = meter.update(done)
            eta = (size - done) / rate if rate > 0 and not final else (0.0 if final else None)
            self.on_progress(msg.msg_id, label, done, size, rate, eta)
            return done
        last_progress = {a: t0 for a in recv}
        silent_at_start = {a for a in recv if not self.peer_online(recv[a])}   # (probably) offline peers
        backoff = 0
        window = self.file_window
        dst = ADDR_BROADCAST if multicast else next(iter(recv))
        label = ALL if multicast else dests[0]
        ref = (REF_XFER, seq0, zlib.crc32(msg.chunks[0]))
        for d in dests:
            self.sent_refs.setdefault(msg.msg_id, {})[d] = ref
            self.on_status(msg.msg_id, d, SENDING, msg.text)
        with self._fcv:
            self._ftx = st
        self.log.log("MESSAGE", "FILE msg=%d -> %s: %d chunks, window %d..%d, id=%d%s" % (
            msg.msg_id, label, total, self.file_window, self.file_window_max, seq0,
            " (one broadcast copy)" if multicast else ""))
        try:
            while active and not self._stop.is_set():
                if msg.msg_id in self._cancelled:
                    self.log.log("MESSAGE", "CANCELLED msg=%d" % msg.msg_id)
                    for a in sorted(active):
                        self.on_status(msg.msg_id, recv[a], CANCELLED, msg.text)
                        if st.sent_max >= 0:     # it had started: tell the receiver to drop the partial file
                            self._queue_ctrl(CTRL_CANCEL, msg.msg_id, recv[a], ref)
                    return
                # A receiver that did not answer the last POLL (offline / out of range) must not hold the
                # others back: only responsive receivers choose what is (re)sent.  Being a broadcast, the
                # silent one still hears every frame and catches up as soon as it answers again.
                drivers = [a for a in active if a in responsive] or sorted(active)
                with self._fcv:
                    base = min(st.cum[a] for a in drivers) + 1
                    before = {a: (st.cum[a], len(st.have[a])) for a in active}
                    span_end = min(total, base + min(2 * window, 64))        # ACK bitmap covers 64 chunks
                    burst = [i for i in range(base, span_end)
                             if any(i > st.cum[a] and i not in st.have[a] for a in drivers)][:window]
                    if not burst:                # cannot happen; be safe
                        burst = [min(base, total - 1)]
                    st.poll_seq = (seq0 + burst[-1]) & 0xFF
                    st.responded = set()
                    st.heard = set()
                    st.first_resp = None
                report()
                resent = sum(1 for i in burst if i <= st.sent_max)
                if resent:
                    self.stats.inc("retransmissions", resent)
                    for a in drivers:
                        if st.cum[a] < st.sent_max:
                            self.on_status(msg.msg_id, recv[a], RETRANSMITTING, msg.text)
                self._defer_uplink()
                # last receiver of a broadcast transfer still missing chunks: address it directly, so it ACKs
                # at once (no ACK slot) and the other nodes are not disturbed
                to = next(iter(active)) if multicast and len(active) == 1 else dst
                air = 0.0
                for i in burst:
                    pkt = Packet(TYPE_FILE, self.local_addr, to, (seq0 + i) & 0xFF, msg.chunks[i],
                                 more=i < total - 1, group=msg.group, start=(i == 0), poll=(i == burst[-1]))
                    self._tx(pkt, " chunk=%d/%d%s%s" % (i + 1, total, " POLL" if pkt.poll else "",
                                                       " retry" if i <= st.sent_max else ""))
                    air += self._airtime(len(msg.chunks[i]))
                st.sent_max = max(st.sent_max, burst[-1])
                # Wait for the ACKs.  The burst is on the air for `air` seconds (+ one frame when the hub
                # repeats it, frame by frame).  Adaptive timeout as in TCP: smoothed round trip + 4 x its
                # variation (never more than ack_timeout_s), doubled after each unanswered POLL, so a lost
                # POLL / ACK costs a fraction of a second instead of the full fixed timeout.
                via_hub = not self.is_hub and any(a != self.hub_addr for a in active)
                fixed = air + (self._airtime(self.max_payload) if via_hub else 0.0) + (
                    self.ack_slot * self._n_uplink_ackers(active) if to == ADDR_BROADCAST else 0.0)
                srtt = self._srtt.get(label)
                rto = self.ack_timeout if srtt is None else max(0.15 * self.ack_timeout,
                                                                srtt[0] + max(4 * srtt[1], 0.05 * self.ack_timeout))
                rto = min(self.ack_timeout, rto * (2 ** backoff))
                t_sent = time.time()
                deadline = t_sent + fixed + rto * (1.0 + 0.25 * random.random())
                # every receiver gets the POLL at the same moment (downlink broadcast): once the first one
                # has answered, the others are due within their ACK slots - do not wait the full timeout
                late = (self.ack_slot * (self._n_uplink_ackers(active) + 1) if to == ADDR_BROADCAST else 0.0) \
                    + 0.15 * self.ack_timeout
                with self._fcv:
                    while not self._stop.is_set() and msg.msg_id not in self._cancelled:
                        pending = [a for a in active if a not in st.rejected and
                                   not all(i <= st.cum[a] or i in st.have[a] for i in burst)]
                        if not pending or all(a in st.responded for a in pending):
                            break            # all done, or all answered (some lost chunks): next burst now
                        until = deadline if st.first_resp is None else min(deadline, st.first_resp + late)
                        rem = until - time.time()
                        if rem <= 0:
                            break
                        self._fcv.wait(rem)
                    answered = st.first_resp is not None
                    if answered:
                        r = max(0.005 * self.ack_timeout, st.first_resp - t_sent - fixed +
                                (self.ack_slot * self._n_uplink_ackers(active) if to == ADDR_BROADCAST else 0.0))
                        if srtt is None:
                            self._srtt[label] = (r, r / 2.0)
                        else:
                            self._srtt[label] = (0.875 * srtt[0] + 0.125 * r, 0.75 * srtt[1] + 0.25 * abs(r - srtt[0]))
                    cum = dict(st.cum)
                    held = {a: len(st.have[a]) for a in active}
                    rejected = set(st.rejected)
                    declined = set(st.declined)
                    responded = set(st.responded) | set(st.heard)
                backoff = 0 if answered else min(backoff + 1, 5)
                # fairness: while other spokes are also using the shared uplink, bursts stay <= 16 chunks
                cap = self.file_window_max
                if not self.is_hub and time.time() - self._other_spoke_seen < 3.0:
                    cap = min(cap, max(self.file_window, 16))
                window = min(cap, window * 2) if answered else self.file_window
                if not answered and not self.is_hub:
                    # ALOHA back-off: two spokes whose bursts collided must not retry in lock step
                    self._stop.wait(min(2.0 * self.ack_timeout, air * random.uniform(0.0, 1.0) * (2 ** backoff)))
                now = time.time()
                for a in sorted(active):
                    if a in declined:
                        self.log.log("MESSAGE", "FILE msg=%d stopped by the receiver %s" % (msg.msg_id, recv[a]))
                        self.on_status(msg.msg_id, recv[a], DECLINED, msg.text)
                        active.discard(a)
                    elif a in rejected:
                        self.log.log("MESSAGE", "FILE msg=%d REJECTED by %s" % (msg.msg_id, recv[a]))
                        self.on_status(msg.msg_id, recv[a], FAILED, msg.text)
                        active.discard(a)
                    elif cum[a] >= total - 1:
                        self.log.log("MESSAGE", "DELIVERED msg=%d dest=%s (%d chunks, %.1f s)" % (
                            msg.msg_id, recv[a], total, now - t0))
                        self.on_status(msg.msg_id, recv[a], DELIVERED, msg.text)
                        active.discard(a)
                    elif (cum[a], held[a]) != before[a]:
                        last_progress[a] = now
                    else:
                        # fail after about the same total wait as the old per-chunk retry limit (15 x 3 s);
                        # a peer silent since before the transfer gets the shorter text limit (offline node)
                        limit = self.file_max_retries
                        if cum[a] < 0 and a in silent_at_start and not self.peer_online(recv[a]):
                            limit = min(limit, self.max_retries)
                        if now - last_progress[a] > 1.5 * (limit + 1) * self.ack_timeout:
                            self.log.log("MESSAGE", "DELIVERY FAILED msg=%d dest=%s at chunk %d/%d (no progress "
                                         "for %.1f s)" % (msg.msg_id, recv[a], cum[a] + 1, total,
                                                          now - last_progress[a]))
                            self.on_status(msg.msg_id, recv[a], FAILED, msg.text)
                            active.discard(a)
                        elif a in drivers:
                            self.log.log("RETRY", "FILE msg=%d dest=%s from chunk %d" % (
                                msg.msg_id, recv[a], cum[a] + 2))
                responsive = {a for a in active if a in responded}
                if active:
                    report()
            report(final=True)
            if msg.kind != filexfer.KIND_TEXT and size > 2000 and any(st.cum[a] >= total - 1 for a in recv):
                self.measured_rate = meter.average(size)
        finally:
            with self._fcv:
                self._ftx = None

    def _on_file_ack(self, pkt: Packet, src: str):
        p = pkt.payload
        status, xid, poll = p[1], p[2], p[3]
        with self._fcv:
            st = self._ftx
            if st is None or xid != st.seq0 or pkt.src not in st.cum:
                self.stats.inc("stray_acks")
                return
            self.stats.inc("acks_received")
            st.heard.add(pkt.src)
            if poll == st.poll_seq and st.first_resp is None:
                st.first_resp = time.time()
            if status == FACK_DECLINED:
                st.declined.add(pkt.src)
                st.rejected.add(pkt.src)
            elif status == FACK_REJECT:
                st.rejected.add(pkt.src)
            elif status == FACK_NOSTATE:
                if poll == st.poll_seq:          # receiver has nothing (lost START / restarted)
                    st.cum[pkt.src] = -1
                    st.have[pkt.src] = set()
                    st.responded.add(pkt.src)
            else:
                c = st.cum[pkt.src]
                d = (pkt.seq - (st.seq0 + c)) & 0xFF
                if 0 < d < 128 and c + d <= st.sent_max:
                    st.cum[pkt.src] = c = c + d
                bitmap = int.from_bytes(p[4:12], "little") if len(p) > 4 else 0
                have = st.have[pkt.src]
                k = 0
                while bitmap:
                    if bitmap & 1 and c + 2 + k <= st.sent_max:
                        have.add(c + 2 + k)
                    bitmap >>= 1
                    k += 1
                st.have[pkt.src] = {i for i in have if i > c}
                if poll == st.poll_seq:
                    st.responded.add(pkt.src)
            self._fcv.notify_all()
        self.log.log("RX", "FILE ACK seq=%d src=%s status=%d" % (pkt.seq, src, status))

    def _heartbeat(self):
        # +-20 % jitter so the three spokes' heartbeats do not lock into colliding on the uplink
        while not self._stop.wait(self.heartbeat_interval * random.uniform(0.8, 1.2)):
            if time.time() - self.last_tx >= self.heartbeat_interval * 0.9:
                self._hb_seq = (self._hb_seq + 1) & 0xFF
                self._tx(Packet(TYPE_HEARTBEAT, self.local_addr, ADDR_BROADCAST, self._hb_seq))

    # ------------------------------------------------------------ RX side
    def handle_packet(self, pkt: Packet, snr_db: float):
        """Called by the receiver thread with a CRC-valid packet."""
        if pkt.src == self.local_addr:
            return                       # spoke hears its own frame repeated by the hub: ignore
        src = self.name_of.get(pkt.src)
        if src is None:
            self.stats.inc("packets_dropped")
            self.log.log("RX", "DROP %s seq=%d unknown source 0x%02X" % (pkt.type_name, pkt.seq, pkt.src))
            return
        now = time.time()
        self.stats.inc("rx_bytes", FRAME_OVERHEAD + len(pkt.payload))
        self.last_rx[src] = now
        self.peer_snr[src] = snr_db
        if not self.is_hub and self.hub_id:
            self.last_rx[self.hub_id] = now          # every downlink frame is transmitted by the hub
            self._note_uplink(pkt, now)
        self.stats.last_snr_db = snr_db

        broadcast_file = pkt.dst == ADDR_BROADCAST and pkt.ptype == TYPE_FILE
        if self.is_hub and pkt.dst != self.local_addr:
            if pkt.dst == ADDR_BROADCAST or pkt.dst in self.name_of:
                self._relay(pkt)
            else:
                self.stats.inc("packets_dropped")
                self.log.log("RX", "DROP %s seq=%d unknown destination 0x%02X" % (
                    pkt.type_name, pkt.seq, pkt.dst))
            if not broadcast_file:
                return               # heartbeats / other nodes' traffic: nothing more to do locally
        elif pkt.dst != self.local_addr and not broadcast_file:
            if pkt.dst != ADDR_BROADCAST:
                self.stats.inc("overheard")      # spoke: relayed traffic between other nodes
            return

        if pkt.ptype == TYPE_HEARTBEAT:
            return
        if pkt.ptype == TYPE_ACK:
            if len(pkt.payload) >= 4 and pkt.payload[0] == FACK_MAGIC:
                self._on_file_ack(pkt, src)
            elif self._inflight is not None and (pkt.src, pkt.seq) == self._inflight:
                self.stats.inc("acks_received")
                self.log.log("RX", "ACK seq=%d src=%s crc=OK snr=%.1fdB" % (pkt.seq, src, snr_db))
                self._ack_evt.set()
            else:
                self.stats.inc("stray_acks")
                self.log.log("RX", "DUPLICATE/STRAY ACK seq=%d src=%s ignored" % (pkt.seq, src))
            return
        if pkt.ptype == TYPE_FILE:
            self._handle_file(pkt, src, snr_db, now)
            return
        if pkt.ptype == TYPE_CTRL:
            self._handle_ctrl(pkt, src, now)
            return
        if pkt.ptype == TYPE_DATA:
            self.stats.inc("packets_received")
            self.log.log("RX", "DATA seq=%d src=%s dest=%s len=%d crc=OK snr=%.1fdB" % (
                pkt.seq, src, self.local_id, len(pkt.payload), snr_db))
            self._tx(Packet(TYPE_ACK, self.local_addr, pkt.src, pkt.seq))   # always ACK
            with self._rx_lock:
                self._recent = {k: t for k, t in self._recent.items() if now - t < self.dup_window}
                key = (pkt.src, pkt.seq)
                if key in self._recent:
                    self.stats.inc("duplicates")
                    self.log.log("RX", "DUPLICATE DATA seq=%d src=%s: ACK re-sent, payload NOT delivered" % (
                        pkt.seq, src))
                    return
                self._recent[key] = now
                frag = self._frag.get(pkt.src, [])
                if pkt.start or (frag and now - self._frag_t.get(pkt.src, 0.0) > 60):
                    if frag and pkt.start:
                        self.log.log("RX", "discarding %d fragment(s) of an incomplete message from %s" % (
                            len(frag), src))
                    frag = []
                if not frag:
                    self._frag_first[pkt.src] = pkt.seq
                frag.append(pkt.payload)
                self._frag_t[pkt.src] = now
                if pkt.more:
                    self._frag[pkt.src] = frag
                    return
                self._frag.pop(pkt.src, None)
                data = b"".join(frag)
            text = data.decode("utf-8", errors="replace")
            self.log.log("MESSAGE", "RECEIVED from %s%s (%d bytes)" % (
                src, " (to ALL)" if pkt.group else "", len(data)))
            self.on_message(src, text, pkt.group, (REF_TEXT, self._frag_first.get(pkt.src, pkt.seq), zlib.crc32(data)))

    def _handle_ctrl(self, pkt: Packet, src: str, now: float):
        """A cancel / delete notice from src (reliable: ACKed, duplicates ignored)."""
        self.stats.inc("packets_received")
        self._tx(Packet(TYPE_ACK, self.local_addr, pkt.src, pkt.seq))
        with self._rx_lock:
            self._recent = {k: t for k, t in self._recent.items() if now - t < self.dup_window}
            if (pkt.src, pkt.seq) in self._recent:
                self.stats.inc("duplicates")
                return
            self._recent[(pkt.src, pkt.seq)] = now
        if len(pkt.payload) < 7:
            return
        op, kind, seq = pkt.payload[0], pkt.payload[1], pkt.payload[2]
        ref = (kind, seq, int.from_bytes(pkt.payload[3:7], "big"))
        self.log.log("MESSAGE", "%s notice from %s for %s" % (
            {CTRL_CANCEL: "CANCEL", CTRL_DELETE: "DELETE"}.get(op, "CTRL%d" % op), src, ref))
        if kind == REF_XFER:                     # stop an incoming transfer that the sender cut off
            with self._rx_lock:
                st = self._file_rx.get(pkt.src)
                if st is not None and st["xid"] == seq and st["hdr"] == ref[2]:
                    self._file_rx.pop(pkt.src, None)
                    self._drop_partial(st)
                    self._file_done[pkt.src] = {"xid": st["xid"], "last": (st["next"] - 1) & 0xFF, "t": now,
                                                "status": FACK_REJECT, "hdr": st["hdr"]}
                else:
                    st = None
            if st is not None:
                self.on_file(src, st["kind"], st["name"], None, st["written"], st["group"], False,
                             "cancelled by %s" % src, ref)
        self.on_control(src, op, ref)

    # ------------------------------------------------------------ file / voice RX
    def _ack_delay(self, pkt: Packet, src_addr: int) -> float:
        """Broadcast transfer: spokes answer in fixed slots (by address) so their uplink ACKs don't collide."""
        if pkt.dst != ADDR_BROADCAST or self.is_hub:
            return 0.0
        spokes = sorted(a for a in self.name_of if a not in (src_addr, self.hub_addr))
        return spokes.index(self.local_addr) * self.ack_slot if self.local_addr in spokes else 0.0

    def _send_file_ack(self, pkt: Packet, cum_seq: int, status: int, xid: int, bitmap: int = 0):
        payload = bytes([FACK_MAGIC, status, xid & 0xFF, pkt.seq])
        if bitmap:
            payload += bitmap.to_bytes(8, "little")
        ack = Packet(TYPE_ACK, self.local_addr, pkt.src, cum_seq & 0xFF, payload)
        delay = self._ack_delay(pkt, pkt.src)
        give_up = time.time() + delay + 0.5 * self.ack_timeout
        if delay > 0 or self._uplink_data_busy() > time.time():
            t = threading.Timer(delay, self._ack_when_clear, (ack, give_up))
            t.daemon = True
            t.start()
        else:
            self._tx(ack)

    def _uplink_data_busy(self) -> float:
        if self.is_hub or not self._uplink_data:
            return 0.0
        return max(self._uplink_data.values())

    def _ack_when_clear(self, ack: Packet, give_up: float):
        """Spoke: do not send an ACK into another spoke's burst (we hear the hub repeating it); wait for
        the gap after it, bounded so the sender's timeout is not missed by much."""
        now = time.time()
        if self._stop.is_set():
            return
        busy = self._uplink_data_busy()
        if now < busy and now < give_up:
            t = threading.Timer(busy - now + random.uniform(0, 0.3) * self._airtime(0),
                                self._ack_when_clear, (ack, give_up))
            t.daemon = True
            t.start()
            return
        self._tx(ack)

    def _drop_partial(self, st):
        """Abandoned / failed incoming transfer: close and delete its partial file."""
        try:
            st["fh"].close()
        except Exception:
            pass
        if st.get("part"):
            try:
                os.unlink(st["part"])
            except OSError:
                pass

    def _rx_progress(self, src, st, now, final=False):
        """Receiver side progress with live speed; throttled to 4 updates/s (a big file has 100 000s of chunks)."""
        if not final and now - st["t_prog"] < 0.25:
            return None
        st["t_prog"] = now
        rate = st["rate"].update(st["written"], now)
        return (src, st["kind"], st["name"], st["written"], st["size"], rate)

    def _handle_file(self, pkt: Packet, src: str, snr_db: float, now: float):
        """One TYPE_FILE chunk for me (unicast or broadcast).  Chunks are written to disk strictly in order
        (chunks after a gap wait in memory, at most ~2 bursts); a POLL frame is answered with one ACK.
        The file is streamed to a partial file with a running CRC-32, so its size is limited by the disk,
        not by memory.  Duplicates are never appended twice."""
        self.stats.inc("packets_received")
        finished = None
        progress = None
        ack = None                                   # (cum_seq, status, xid[, bitmap]) to send
        with self._rx_lock:
            st = self._file_rx.get(pkt.src)
            if st is not None and now - st["t"] > 300:
                self._file_rx.pop(pkt.src, None)
                self._drop_partial(st)
                st = None
            done = self._file_done.get(pkt.src)
            if done is not None and now - done["t"] > 300:
                self._file_done.pop(pkt.src, None)
                done = None
            hdr = zlib.crc32(pkt.payload) if pkt.start else None      # identifies a START chunk exactly
            if pkt.start and not (st and st["xid"] == pkt.seq and st["hdr"] == hdr) and \
                    not (done and done["xid"] == pkt.seq and done["hdr"] == hdr):
                try:
                    kind, codec, size, crc, name, hlen = filexfer.parse_header(pkt.payload)
                    if size > self.max_file_bytes:
                        raise filexfer.TransferError("incoming file %s exceeds this node's limit %s" % (
                            filexfer.human_size(size), filexfer.human_size(self.max_file_bytes)))
                    if kind == filexfer.KIND_TEXT:       # chat message to ALL: kept in memory
                        if size > MAX_TEXT_BYTES:
                            raise filexfer.TransferError("text message too long")
                        part, fh = None, io.BytesIO()
                    else:
                        os.makedirs(self.file_dir, exist_ok=True)
                        free = shutil.disk_usage(self.file_dir).free
                        if size + 20 * 1024 * 1024 > free:
                            raise filexfer.TransferError("not enough disk space for %s (%s free)" % (
                                filexfer.human_size(size), filexfer.human_size(free)))
                        part = os.path.join(self.file_dir, ".part_%s_%d_%d.tmp" % (src, pkt.seq, int(now * 1000)))
                        fh = open(part, "wb")
                except (filexfer.TransferError, OSError) as e:
                    if st is not None:
                        self._file_rx.pop(pkt.src, None)
                        self._drop_partial(st)
                    self.stats.inc("packets_dropped")
                    self.log.log("MESSAGE", "FILE from %s rejected: %s" % (src, e))
                    done = self._file_done[pkt.src] = {"xid": pkt.seq, "last": pkt.seq, "status": FACK_REJECT,
                                                       "t": now, "hdr": hdr}
                    st = None
                    ack = (pkt.seq, FACK_REJECT, pkt.seq)
                else:
                    if st is not None:
                        self.log.log("MESSAGE", "FILE from %s: previous transfer %s abandoned" % (src, st["name"]))
                        self._drop_partial(st)
                    first = pkt.payload[hlen:]
                    fh.write(first)
                    st = {"xid": pkt.seq, "next": (pkt.seq + 1) & 0xFF, "ooo": {}, "kind": kind, "codec": codec,
                          "size": size, "crc": crc, "name": name, "fh": fh, "part": part, "written": len(first),
                          "crc_run": zlib.crc32(first), "group": pkt.group, "t": now, "hdr": hdr,
                          "t_prog": 0.0, "rate": RateMeter(now)}
                    self._file_rx[pkt.src] = st
                    if kind != filexfer.KIND_TEXT:
                        self.log.log("MESSAGE", "FILE START from %s: %s (%d bytes)%s" % (
                            src, name, size, " to ALL" if pkt.group else ""))
                        progress = self._rx_progress(src, st, now, final=True)
                    if not pkt.more:
                        finished = st
            elif st is not None and not pkt.start and pkt.seq == st["next"]:
                chunk, more = pkt.payload, pkt.more
                try:
                    while True:                      # write, then drain chunks that were held after a gap
                        st["fh"].write(chunk)
                        st["written"] += len(chunk)
                        st["crc_run"] = zlib.crc32(chunk, st["crc_run"])
                        st["next"] = (st["next"] + 1) & 0xFF
                        if not more:
                            finished = st
                            break
                        if st["next"] not in st["ooo"]:
                            break
                        chunk, more = st["ooo"].pop(st["next"])
                except OSError as e:                 # disk full / removed: give up, tell the sender
                    self.log.log("ERROR", "writing file from %s failed: %s" % (src, e))
                    self._file_rx.pop(pkt.src, None)
                    self._drop_partial(st)
                    done = self._file_done[pkt.src] = {"xid": st["xid"], "last": pkt.seq, "status": FACK_REJECT,
                                                       "t": now, "hdr": st["hdr"]}
                    ack = (pkt.seq, FACK_REJECT, st["xid"])
                    self.on_file(src, st["kind"], st["name"], None, st["written"], st["group"], False, str(e),
                                 (REF_XFER, st["xid"], st["hdr"]))
                    st = None
                    finished = None
                else:
                    st["t"] = now
                    if st["kind"] != filexfer.KIND_TEXT:
                        progress = self._rx_progress(src, st, now, final=finished is not None)
            elif st is not None and not pkt.start and 0 < ((pkt.seq - st["next"]) & 0xFF) < 128 \
                    and pkt.seq not in st["ooo"]:
                st["ooo"][pkt.seq] = (pkt.payload, pkt.more)   # after a gap: keep it, ACK bitmap reports it
                st["t"] = now
            else:
                self.stats.inc("duplicates")         # repeat of a chunk already held

            if finished is not None:
                self._file_rx.pop(pkt.src, None)
                if finished["part"] is None:
                    finished["text"] = finished["fh"].getvalue()
                try:
                    finished["fh"].close()
                except OSError:
                    pass
                ok = finished["written"] == finished["size"] and \
                    (finished["crc_run"] & 0xFFFFFFFF) == finished["crc"]
                last = (finished["next"] - 1) & 0xFF
                done = self._file_done[pkt.src] = {"xid": finished["xid"], "last": last, "t": now,
                                                   "hdr": finished["hdr"], "status": FACK_OK if ok else FACK_REJECT}
                finished = (finished, ok)
            if pkt.poll and ack is None:
                st = self._file_rx.get(pkt.src)
                if st is not None:
                    bitmap = 0
                    for k in range(64):
                        if ((st["next"] + 1 + k) & 0xFF) in st["ooo"]:
                            bitmap |= 1 << k
                    ack = ((st["next"] - 1) & 0xFF, FACK_OK, st["xid"], bitmap)
                elif done is not None:
                    ack = (done["last"], done["status"], done["xid"])
                else:
                    ack = (pkt.seq, FACK_NOSTATE, 0)
        if ack is not None:
            self._send_file_ack(pkt, *ack)
        if progress is not None:
            self.on_file_progress(*progress)
        if finished is None:
            return
        st, ok = finished
        ref = (REF_XFER, st["xid"], st["hdr"])
        if not ok:
            note = "size/CRC-32 mismatch (%d of %d bytes)" % (st["written"], st["size"])
            self.log.log("MESSAGE", "FILE from %s FAILED: %s" % (src, note))
            self._drop_partial(st)
            if st["kind"] != filexfer.KIND_TEXT:
                self.on_file(src, st["kind"], st["name"], None, st["written"], st["group"], False, note, ref)
            return
        if st["kind"] == filexfer.KIND_TEXT:
            data = st["text"]
            self.log.log("MESSAGE", "RECEIVED from %s%s (%d bytes, one broadcast copy)" % (
                src, " (to ALL)" if st["group"] else "", len(data)))
            self.on_message(src, data.decode("utf-8", errors="replace"), st["group"], ref)
            return
        try:
            if st["kind"] == filexfer.KIND_AUDIO and st["codec"] == filexfer.CODEC_ADPCM:
                with open(st["part"], "rb") as f:
                    data = f.read()
                path = filexfer.finalize_received(st["kind"], st["codec"], data, st["name"], self.file_dir)
                os.unlink(st["part"])
            else:
                path = filexfer.unique_path(self.file_dir, st["name"])
                os.replace(st["part"], path)
        except Exception as e:
            self.log.log("ERROR", "saving file from %s failed: %r" % (src, e))
            self._drop_partial(st)
            self.on_file(src, st["kind"], st["name"], None, st["written"], st["group"], False, str(e), ref)
            return
        self.log.log("MESSAGE", "FILE RECEIVED from %s%s -> %s (%d bytes, %.1f s)" % (
            src, " (to ALL)" if st["group"] else "", path, st["written"], now - st["rate"].t0))
        self.on_file(src, st["kind"], st["name"], path, st["written"], st["group"], True, "", ref)
