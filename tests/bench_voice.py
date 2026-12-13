"""Usage: python3 tests/bench_voice.py [tx_latency_s=0.04] [loss_per_hop=0] [project_root]

Off-hardware timing of a text message and a 10 s Opus voice message (B->C, B->ALL, A->ALL) on the simulated
4-node medium (time scaled x4, results printed in real seconds).  tx_latency_s models the GNU Radio TX chain:
~0.20 s for the old flowgraph, ~0.04 s for the low-latency one.  Pass the root of another copy of the project
to compare versions (the old version's ReliableLink has no file_window argument; that is detected)."""
import os, sys, time, random, threading, types, tempfile, inspect, subprocess, shutil
txlat = float(sys.argv[1]) if len(sys.argv) > 1 else 0.04
loss = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0
root = sys.argv[3] if len(sys.argv) > 3 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _m in ("pmt", "zmq"):
    sys.modules.setdefault(_m, types.ModuleType(_m))
sys.path.insert(0, root)
from src.node import load_config
from src.packet import PREAMBLE, SYNC_WORD, Packet, CRCError
from src.protocol import ALL, ReliableLink, Stats, DELIVERED, FAILED
SCALE, BAUD = 0.25, 50000

class Log:
    def log(self, d, t): pass

class Medium:                       # same model as the new tests/sim_4node.py
    def __init__(s, loss, tx_latency, jitter=(0.0, 0.03)):
        s.loss, s.txl, s.jit = loss, tx_latency, jitter
        s.nodes, s.hub, s.up, s.lock, s.busy = {}, None, [], threading.Lock(), {}
        s.frames = s.coll = 0; s.air = 0.0
    def sender(s, name):
        def send(frame):
            air = (len(frame) * 8 + 32) / BAUD * SCALE
            with s.lock:
                s.frames += 1; s.air += air / SCALE
                start = max(time.time() + (s.txl + random.uniform(*s.jit)) * SCALE, s.busy.get(name, 0))
                s.busy[name] = start + air
                tid = object()
                if name != s.hub: s.up.append((start, start + air, tid))
            dsts = [n for n in s.nodes if n != name] if name == s.hub else [s.hub]
            for d in dsts:
                threading.Timer(max(0, start + air - time.time()) + random.uniform(0, .02) * SCALE,
                                s.deliver, (frame, d, start, air, None if name == s.hub else tid)).start()
        return send
    def deliver(s, frame, dst, start, air, tid):
        if tid is not None:
            with s.lock:
                hit = any(o is not tid and a < start + air and start < e for a, e, o in s.up)
            if hit: s.coll += 1; return
        if random.random() < s.loss: return
        try: pkt = Packet.from_body(bytes(frame[frame.find(SYNC_WORD) + len(SYNC_WORD):]))
        except CRCError: return
        s.nodes[dst].handle_packet(pkt, 15.0)

def build(tmp):
    m = Medium(loss, txlat); links, st = {}, {}
    params = inspect.signature(ReliableLink.__init__).parameters
    for n in "abcd":
        cfg = load_config("%s/config/node_%s.json" % (root, n)); nid = cfg["node_id"]; st[nid] = {}
        if cfg["role"] == "hub": m.hub = nid
        kw = dict(role=cfg["role"], hub_id=cfg["hub_node_id"], ack_timeout=cfg["ack_timeout_s"] * SCALE,
                  max_retries=cfg["max_retries"], max_payload=cfg["max_payload_bytes"],
                  heartbeat_interval=cfg["heartbeat_interval_s"] * SCALE, file_dir=os.path.join(tmp, nid),
                  max_file_bytes=cfg["max_file_bytes"], file_max_retries=cfg["file_max_retries"])
        if "file_window" in params:
            kw.update(file_window=cfg["file_window"], file_window_max=cfg.get("file_window_max", 8), ack_slot=cfg["ack_slot_s"] * SCALE, symbol_rate=BAUD / SCALE)
        links[nid] = ReliableLink(nid, cfg["address_book"], m.sender(nid), Log(), Stats(), lambda *a: None,
                                  lambda mid, d, s_, t, nid=nid: st[nid].__setitem__((mid, d), (s_, time.time())), **kw)
        m.nodes[nid] = links[nid]
    for l in links.values(): l.start()
    time.sleep(3.0 * SCALE * 3)
    return m, links, st

def timed(links, st, src, fn, dests):
    t0 = time.time(); mid = fn()
    while not all(st[src].get((mid, d), ("",))[0] in (DELIVERED, FAILED) for d in dests):
        time.sleep(0.005)
        if time.time() - t0 > 900: break
    ok = all(st[src].get((mid, d), ("",))[0] == DELIVERED for d in dests)
    return (max(st[src][(mid, d)][1] for d in dests) - t0) / SCALE, ok

# 10 s "speech": band-limited noise with syllable envelope, Opus 6 kbit/s like the app
import numpy as np
rng = np.random.default_rng(3); n = 80000
x = np.convolve(rng.standard_normal(n), np.ones(4) / 4, "same") * (0.5 + 0.5 * np.sin(np.arange(n) / 8000 * 2 * np.pi * 4) ** 2)
pcm = (x / np.abs(x).max() * 12000).astype(np.int16).tobytes()
voice = random.Random(5).randbytes(6961) if not shutil.which("ffmpeg") else subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", "8000", "-ac", "1", "-i", "-", "-c:a", "libopus",
                        "-b:a", "6k", "-application", "voip", "-f", "ogg", "-"], input=pcm, capture_output=True).stdout
random.seed(11)
res = {}
with tempfile.TemporaryDirectory() as tmp:
    m, links, st = build(tmp)
    B, C = "NODE_B", "NODE_C"
    res["text B->C"] = timed(links, st, B, lambda: links[B].send_text("hello there", C), [C])
    res["voice B->C"] = timed(links, st, B, lambda: links[B].send_file(voice, "v.ogg", 2, 0, C), [C])
    res["voice B->ALL"] = timed(links, st, B, lambda: links[B].send_file(voice, "v.ogg", 2, 0, ALL), ["NODE_A", C, "NODE_D"])
    res["voice A->ALL"] = timed(links, st, "NODE_A", lambda: links["NODE_A"].send_file(voice, "v.ogg", 2, 0, ALL), [B, C, "NODE_D"])
    for l in links.values(): l.stop()
print("voice=%dB txlat=%.2fs loss=%.0f%% | " % (len(voice), txlat, loss * 100) +
      "  ".join("%s %.1fs%s" % (k, t, "" if ok else "(FAIL)") for k, (t, ok) in res.items()))
