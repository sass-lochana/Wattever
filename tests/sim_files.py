"""Usage: python3 tests/sim_files.py

Off-hardware test of file + voice transfer over the simulated lossy 4-node hub medium
(re-uses Medium from sim_4node.py).  Checks: byte-exact delivery, ALL (one copy per node),
spoke-to-spoke via the hub relay, no duplicated chunks under loss/collisions, seq wrap-around
(> 256 chunks), voice codecs, and rejection of oversized transfers.
"""
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_4node as sim  # noqa: E402
from src import filexfer  # noqa: E402
from src import protocol  # noqa: E402
from src.protocol import ALL, CANCELLED, DELIVERED, FAILED, ReliableLink, Stats  # noqa: E402


def build(loss, tmp):
    m = sim.Medium(loss=loss)
    links, got, status = {}, {}, {}
    for n in "abcd":
        cfg = sim.load_config("%s/config/node_%s.json" % (sim.ROOT, n))
        nid = cfg["node_id"]
        got[nid], status[nid] = [], {}
        if cfg["role"] == "hub":
            m.hub = nid
        links[nid] = ReliableLink(
            nid, cfg["address_book"], m.sender(nid), sim.Log(nid), Stats(), lambda *a: None,
            lambda mid, d, st, t, nid=nid: status[nid].__setitem__((mid, d), st),
            role=cfg["role"], hub_id=cfg["hub_node_id"], ack_timeout=cfg["ack_timeout_s"] * sim.SCALE,
            max_retries=cfg["max_retries"], max_payload=cfg["max_payload_bytes"],
            heartbeat_interval=cfg["heartbeat_interval_s"] * sim.SCALE,
            on_file=lambda *a, nid=nid: got[nid].append(a), file_dir=os.path.join(tmp, nid),
            max_file_bytes=100000, file_max_retries=cfg["file_max_retries"], file_window=cfg["file_window"], file_window_max=cfg["file_window_max"],
            ack_slot=cfg["ack_slot_s"] * sim.SCALE, symbol_rate=sim.BAUD / sim.SCALE)
        m.nodes[nid] = links[nid]
    for l in links.values():
        l.start()
    time.sleep(3.0 * sim.SCALE * 3)
    return m, links, got, status


def wait(status, keys, timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if all(status[n].get(k) in protocol.FINAL_STATES for n, k in keys):
            return
        time.sleep(0.05)


def run(loss, label):
    random.seed(7)
    errs = []
    with tempfile.TemporaryDirectory() as tmp:
        m, links, got, status = build(loss, tmp)
        A, B, C, D = "NODE_A", "NODE_B", "NODE_C", "NODE_D"
        blob = random.randbytes(60000)            # 60000/200 = 300 chunks -> sequence numbers wrap past 255
        small = b"hello file\n"
        pcm = filexfer.to_mono_8k(b"".join(int(8000 * __import__("math").sin(i / 9.0)).to_bytes(2, "little", signed=True)
                                           for i in range(16000)), 8000, 1)
        vdata, codec, ext = filexfer.encode_voice(pcm)
        jobs = [
            (B, links[B].send_file(blob, "big.bin", dest=C), [C]),            # spoke -> spoke through the hub
            (A, links[A].send_file(small, "../../evil name?.txt", dest=ALL), [B, C, D]),   # ALL + name sanitising
            (D, links[D].send_file(vdata, "v" + ext, filexfer.KIND_AUDIO, codec, dest=A), [A]),
            (C, links[C].send_file(vdata, "all" + ext, filexfer.KIND_AUDIO, codec, dest=ALL), [A, B, D]),  # spoke->ALL
        ]
        try:
            links[B].send_file(b"x" * 100001, "toolarge.bin", dest=C)
            errs.append("oversized file was accepted")
        except ValueError:
            pass
        wait(status, [(s, (mid, d)) for s, mid, ds in jobs for d in ds])
        time.sleep(1.0)
        for l in links.values():
            l.stop()
        for s, mid, ds in jobs:
            for d in ds:
                if status[s].get((mid, d)) != DELIVERED:
                    errs.append("not delivered %s -> %s (%s)" % (s, d, status[s].get((mid, d))))
        def files(n):
            return [x for x in got[n]]
        rx = files(C)
        big = [x for x in rx if x[2] == "big.bin"]
        if len(big) != 1 or not big[0][6] or open(big[0][3], "rb").read() != blob:
            errs.append("big.bin corrupted / duplicated at C: %r" % [(x[2], x[6]) for x in rx])
        for n in (B, C, D):
            sm = [x for x in files(n) if x[2].startswith("evil")]
            if len(sm) != 1 or not sm[0][6] or open(sm[0][3], "rb").read() != small or not sm[0][5]:
                errs.append("small ALL file wrong at %s: %r" % (n, sm))
            elif os.path.dirname(sm[0][3]) != os.path.join(tmp, n):
                errs.append("path traversal! %s" % sm[0][3])
        v = [x for x in files(A) if x[2].startswith("v")]
        if len(v) != 1 or not v[0][6] or v[0][1] != filexfer.KIND_AUDIO:
            errs.append("voice message not received at A: %r" % v)
        for n in (A, B, D):                          # spoke -> ALL broadcast voice, exactly one copy each
            va = [x for x in files(n) if x[2].startswith("all")]
            if len(va) != 1 or not va[0][6] or not va[0][5]:
                errs.append("broadcast voice wrong at %s: %r" % (n, va))
            elif codec == filexfer.CODEC_RAW and open(va[0][3], "rb").read() != vdata:
                errs.append("broadcast voice corrupted at %s" % n)
        if v and codec == filexfer.CODEC_ADPCM and not v[0][3].endswith(".wav"):
            errs.append("adpcm voice not converted to wav")
        st = {n: links[n].stats.snapshot() for n in links}
        print("== %s: loss/hop=%.0f%% frames=%d collisions=%d retransmissions=%s dup_suppressed=%s voice=%s/%dB" % (
            label, loss * 100, m.frames, m.collisions, {n: st[n]["retransmissions"] for n in st},
            {n: st[n]["duplicates"] for n in st}, "opus" if codec == filexfer.CODEC_RAW else "adpcm", len(vdata)))
        print("   errors:", errs or "none")
    return errs


def edge_cases():
    """REJECT fails fast, an offline node does not block an ALL transfer, cancel works, voice decodes."""
    errs = []
    with tempfile.TemporaryDirectory() as tmp:
        m, links, got, status = build(0.0, tmp)
        A, B, C, D = "NODE_A", "NODE_B", "NODE_C", "NODE_D"
        links[C].max_file_bytes = 1000                       # C refuses big files
        t0 = time.time()
        mid = links[B].send_file(b"y" * 5000, "refused.bin", dest=C)
        wait(status, [(B, (mid, C))], 60)
        dt = (time.time() - t0) / sim.SCALE
        if status[B].get((mid, C)) != FAILED or dt > 6.0:       # one lost REJECT costs one timeout
            errs.append("REJECT not fast: %s after %.1f s" % (status[B].get((mid, C)), dt))
        links[C].max_file_bytes = 100000
        # D goes offline: A -> ALL must still deliver to B and C quickly, then fail D
        links[D].stop()
        m.nodes[D] = type("Off", (), {"handle_packet": lambda *a: None})()   # radio off
        time.sleep(3.0 * sim.SCALE * 5)                      # let D's heartbeat age out
        t0 = time.time()
        mid = links[A].send_file(random.randbytes(4000), "to_all.bin", dest=ALL)
        wait(status, [(A, (mid, B)), (A, (mid, C))], 120)
        t_bc = (time.time() - t0) / sim.SCALE
        wait(status, [(A, (mid, D))], 300)
        if status[A].get((mid, B)) != DELIVERED or status[A].get((mid, C)) != DELIVERED or t_bc > 10:
            errs.append("ALL with offline node: B/C %s/%s after %.1f s" % (
                status[A].get((mid, B)), status[A].get((mid, C)), t_bc))
        if status[A].get((mid, D)) != FAILED:
            errs.append("offline node not marked failed: %s" % status[A].get((mid, D)))
        # cancel a long transfer
        mid = links[B].send_file(random.randbytes(80000), "cancel.bin", dest=C)
        time.sleep(1.0 * sim.SCALE)
        links[B].cancel(mid)
        wait(status, [(B, (mid, C))], 60)
        if status[B].get((mid, C)) != CANCELLED:
            errs.append("cancel did not stop the transfer: %s" % status[B].get((mid, C)))
        # a text message right after a fast transfer must not be taken for a duplicate
        inbox = []
        links[C].on_message = lambda s_, t, g, ref=None: inbox.append(t)
        mid = links[B].send_text("after-file", C)
        wait(status, [(B, (mid, C))], 60)
        time.sleep(0.5)
        if inbox != ["after-file"]:
            errs.append("text after file transfer: %r" % inbox)
        for l in links.values():
            l.stop()
    # received voice must be a valid, decodable recording of the right length
    import shutil, subprocess, math
    pcm = filexfer.to_mono_8k(b"".join(int(9000 * math.sin(i / 5.0)).to_bytes(2, "little", signed=True)
                                       for i in range(48000 * 3)), 48000, 1, trim_silence=True, normalize=True)
    data, codec, ext = filexfer.encode_voice(pcm)
    with tempfile.TemporaryDirectory() as tmp:
        path = filexfer.finalize_received(filexfer.KIND_AUDIO, codec, data, "v" + ext, tmp)
        if shutil.which("ffmpeg"):
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "8000", "-"],
                               capture_output=True)
            secs = len(r.stdout) / 16000.0
            if r.returncode or abs(secs - 3.0) > 0.15:
                errs.append("received voice not decodable / wrong length (%.2f s) %s" % (secs, r.stderr[:200]))
        adp = filexfer.finalize_received(filexfer.KIND_AUDIO, filexfer.CODEC_ADPCM, filexfer.adpcm_encode(pcm),
                                         "a.wav", tmp)
        rd = filexfer.read_wav(adp)
        if rd[1:] != (8000, 1, "int16") or abs(len(rd[0]) - len(pcm)) > 4:
            errs.append("ADPCM voice wav wrong: %r" % (rd[1:],))
    print("== edge cases: reject / offline node / cancel / text-after-file / voice decode:", errs or "ok")
    return errs


def unit():
    errs = []
    pcm = b"".join(int(12000 * __import__("math").sin(i / 7.0)).to_bytes(2, "little", signed=True) for i in range(4000))
    back = filexfer.adpcm_decode(filexfer.adpcm_encode(pcm))
    import array
    a, b = array.array("h", pcm), array.array("h", back)
    err = sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    if len(a) != len(b) or err > 600:
        errs.append("ADPCM round trip too lossy (mean err %.0f)" % err)
    h = filexfer.pack_header(filexfer.KIND_FILE, 0, b"abc", "dir/ünï.txt")
    k, c, sz, crc, nm, hl = filexfer.parse_header(h + b"abc")
    if (k, sz, nm, hl) != (1, 3, "ünï.txt", len(h)):
        errs.append("header round trip")
    r = filexfer.to_mono_8k(b"\x00\x10" * 2 * 480, 48000, 2)
    if len(r) != 2 * 80:
        errs.append("resample length %d" % len(r))
    print("== unit: adpcm mean abs err %.0f, header/resample ok=%s" % (err, not errs))
    return errs


if __name__ == "__main__":
    import types
    for _m in ("pmt", "zmq"):
        sys.modules.setdefault(_m, types.ModuleType(_m))
    bad = unit() + edge_cases() + run(0.0, "clean") + run(0.10, "10% loss")
    print("RESULT:", "PASS" if not bad else "FAIL")
    sys.exit(1 if bad else 0)
