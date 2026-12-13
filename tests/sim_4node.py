"""Usage: python3 tests/sim_4node.py

Simulated 4-node hub network for the ReliableLink (no SDR, no GNU Radio).

Downlink (hub TX) is heard by all spokes; uplink (spoke TX) is heard by the hub only.
Each frame is serialised to bytes, preamble/sync stripped and re-parsed with CRC (like the receiver).
Model: per-hop latency, random loss, uplink collisions (overlapping air time => both lost).
Time is scaled by SCALE to make the test fast.
"""
import random
import sys
import threading
import time

import types
for _m in ("pmt", "zmq"):          # not needed by the link layer; stubbed so src.node imports
    sys.modules.setdefault(_m, types.ModuleType(_m))
import os
ROOT = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.node import load_config  # noqa
from src.packet import PREAMBLE, SYNC_WORD, Packet, CRCError  # noqa
from src import protocol  # noqa
from src.protocol import ALL, ReliableLink, Stats, DELIVERED, FAILED  # noqa

SCALE = 0.25
T0 = time.time()
BAUD = 50000


class Log:
    def __init__(self, name):
        self.name, self.lines = name, []

    def log(self, d, t):
        self.lines.append("%8.3f %s %s %s" % ((time.time() - T0) / SCALE, self.name, d, t))


class Medium:
    """latency: random extra delay per frame (laptop / libiio jitter).
    tx_latency: fixed TX-pipeline delay (GNU Radio buffers in front of the PlutoSDR Sink); the old
    flowgraph had ~0.2 s here, the low-latency one ~0.04 s.
    Each transmitter sends its frames one after another (as the real TX chain does)."""

    def __init__(self, loss=0.0, latency=(0.05, 0.2), tx_latency=0.0, guard_bits=32):
        self.loss, self.latency, self.tx_latency, self.guard_bits = loss, latency, tx_latency, guard_bits
        self.nodes = {}
        self.hub = None
        self.up = []                # (start, end, id) uplink transmissions
        self.lock = threading.Lock()
        self.busy = {}              # transmitter -> time its last queued frame ends on the air
        self.collisions = 0
        self.frames = 0
        self.airtime = 0.0

    def sender(self, name):
        def send(frame):
            air = (len(frame) * 8 + self.guard_bits) / BAUD * SCALE
            with self.lock:
                self.frames += 1
                self.airtime += air / SCALE
                start = max(time.time() + (self.tx_latency + random.uniform(*self.latency)) * SCALE,
                            self.busy.get(name, 0.0))
                self.busy[name] = start + air
                tid = object()
                if name != self.hub:
                    self.up.append((start, start + air, tid))
            if name == self.hub:
                for n in self.nodes:
                    if n != name:
                        self._schedule(frame, n, start, air, None)
            else:
                self._schedule(frame, self.hub, start, air, tid)
        return send

    def _schedule(self, frame, dst, start, air, tid):
        delay = max(0.0, start + air - time.time()) + random.uniform(0, 0.02) * SCALE   # RX chain
        threading.Timer(delay, self._deliver, (frame, dst, start, air, tid)).start()

    def _deliver(self, frame, dst, start, air, tid):
        if tid is not None:
            with self.lock:
                hit = any(o is not tid and s < start + air and start < e for s, e, o in self.up)
                now = time.time()
                self.up = [u for u in self.up if u[1] > now - 5]
            if hit:
                self.collisions += 1
                return
        if random.random() < self.loss:
            return
        k = frame.find(SYNC_WORD)            # preamble is 64 bytes, or short for back-to-back frames
        assert k >= 4 and set(frame[:k]) == {0xAA}
        body = bytearray(frame[k + len(SYNC_WORD):])
        try:
            pkt = Packet.from_body(bytes(body))
        except CRCError:
            return
        self.nodes[dst].handle_packet(pkt, 15.0)


def build(cfg_dir, medium):
    links, inbox, status = {}, {}, {}
    for n in "abcd":
        cfg = load_config("%s/config/node_%s.json" % (cfg_dir, n))
        nid = cfg["node_id"]
        inbox[nid], status[nid] = [], {}
        if cfg["role"] == "hub":
            medium.hub = nid

        def on_msg(src, text, group, ref=None, nid=nid):
            inbox[nid].append((src, text, group))

        def on_status(mid, dest, st, text, nid=nid):
            status[nid][(mid, dest)] = st
        link = ReliableLink(nid, cfg["address_book"], medium.sender(nid), Log(nid), Stats(), on_msg, on_status,
                            role=cfg["role"], hub_id=cfg["hub_node_id"],
                            ack_timeout=cfg["ack_timeout_s"] * SCALE, max_retries=cfg["max_retries"],
                            max_payload=cfg["max_payload_bytes"],
                            heartbeat_interval=cfg["heartbeat_interval_s"] * SCALE,
                            file_window=cfg["file_window"], file_window_max=cfg["file_window_max"], ack_slot=cfg["ack_slot_s"] * SCALE,
                            symbol_rate=BAUD / SCALE)
        links[nid] = link
        medium.nodes[nid] = link
    for l in links.values():
        l.start()
    return links, inbox, status


def wait_done(status, expected, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        done = sum(1 for nid, k in expected if status[nid].get(k) in protocol.FINAL_STATES)
        if done == len(expected):
            return True
        time.sleep(0.05)
    return False


def run(cfg_dir, loss, rounds, label):
    random.seed(hash(label) & 0xFFFF)
    m = Medium(loss=loss)
    links, inbox, status = build(cfg_dir, m)
    names = sorted(links)
    time.sleep(3.0 * SCALE * 3)      # heartbeats
    online = {n: {p: links[n].peer_online(p) for p in links[n].peers} for n in names}
    expected, sent = [], []          # sent: (src, dest-or-ALL, text)
    long_txt = "🚀 multi-fragment ✓ " * 18          # ~ 300+ bytes UTF-8 -> 4 fragments
    for r in range(rounds):
        for s in names:              # every node sends concurrently
            for d in [p for p in names if p != s] + [ALL]:
                txt = "%s->%s #%d %s" % (s, d, r, long_txt if (r == 0 and d == ALL) else "")
                mid = links[s].send_text(txt, d)
                for dd in ([p for p in names if p != s] if d == ALL else [d]):
                    expected.append((s, (mid, dd)))
                sent.append((s, d, txt.strip()))
    ok = wait_done(status, expected, timeout=600)
    time.sleep(1.0)
    for l in links.values():
        l.stop()

    delivered = sum(1 for nid, k in expected if status[nid].get(k) == DELIVERED)
    failed = [(nid, k) for nid, k in expected if status[nid].get(k) == FAILED]
    errors = []
    # every DELIVERED copy must have been received exactly once at its destination; never twice
    for (s, d, txt) in sent:
        for dd in ([p for p in names if p != s] if d == ALL else [d]):
            got = [x for x in inbox[dd] if x[0] == s and x[1] == txt]
            if len(got) > 1:
                errors.append("DUPLICATE delivered %s -> %s: %r" % (s, dd, txt[:30]))
            if got and got[0][2] != (d == ALL):
                errors.append("group flag wrong %s -> %s" % (s, dd))
    # check: DELIVERED implies received
    by_src = {}
    for (s, d, txt) in sent:
        by_src.setdefault(s, []).append((d, txt))
    for s in names:
        mid = 0
        for d, txt in by_src[s]:
            mid += 1
            for dd in ([p for p in names if p != s] if d == ALL else [d]):
                st = status[s].get((mid, dd))
                rx = any(x[0] == s and x[1] == txt for x in inbox[dd])
                if st == DELIVERED and not rx:
                    errors.append("DELIVERED but not received %s -> %s msg %d" % (s, dd, mid))
    stats = {n: links[n].stats.snapshot() for n in names}
    print("== %s: loss/hop=%.0f%%  copies=%d  delivered=%d  failed=%d  finished=%s  frames=%d  uplink collisions=%d"
          % (label, loss * 100, len(expected), delivered, len(failed), ok, m.frames, m.collisions))
    print("   online after heartbeats:", {n: sum(v.values()) for n, v in online.items()}, "(of 3 peers)")
    print("   hub relayed=%d  retransmissions=%s  duplicates_suppressed=%s" % (
        stats[m.hub]["relayed"], {n: stats[n]["retransmissions"] for n in names},
        {n: stats[n]["duplicates"] for n in names}))
    print("   errors:", errors[:10] or "none")
    return delivered, len(expected), errors, online


if __name__ == "__main__":
    d = ROOT
    res = []
    res.append(run(d, 0.0, 1, "clean"))
    res.append(run(d, 0.10, 2, "10% loss"))
    res.append(run(d, 0.25, 1, "25% loss"))
    bad = [r for r in res if r[2]] + [r for r in res[:1] if r[0] != r[1]]
    bad += [r for r in res[:1] if not all(all(v.values()) for v in r[3].values())]
    print("RESULT:", "PASS" if not bad else "FAIL")
