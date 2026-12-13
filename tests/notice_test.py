"""Usage: python3 tests/notice_test.py

Cancel / delete notices and the speed features over the simulated 4-node radio (2 % frame loss per hop;
loss robustness itself is covered by sim_files.py / sim_4node.py):
  * the sender cancels a transfer half-way (to one node and to ALL): every receiver is told, sees
    "cancelled by ...", and no partial file is left; the sender gets CANCELLED and the notice is ACKed;
  * "delete for everyone" of a text (unicast, and ALL = one broadcast copy): every receiver gets a delete notice
    whose reference matches the message it displayed;
  * the receiver stops an incoming transfer: the sender gets DECLINED quickly;
  * a message to ALL is sent as ONE broadcast frame; frames sent back to back use the short preamble."""
import os
import random
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_4node as sim  # noqa: E402
import sim_files  # noqa: E402
from src import protocol  # noqa: E402
from src.packet import PREAMBLE, SYNC_WORD, Packet  # noqa: E402
from src.protocol import ALL, CANCELLED, DECLINED, DELIVERED  # noqa: E402

errs = []


def check(ok, what):
    print("  %-70s %s" % (what, "ok" if ok else "FAIL"))
    if not ok:
        errs.append(what)


def until(cond, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


def main():
    random.seed(5)
    with tempfile.TemporaryDirectory() as tmp:
        m, links, got, status = sim_files.build(0.02, tmp)
        A, B, C, D = "NODE_A", "NODE_B", "NODE_C", "NODE_D"
        msgs = {n: [] for n in links}
        ctrls = {n: [] for n in links}
        notices = {n: [] for n in links}
        frames = []
        for n, l in links.items():
            l.max_file_bytes = 10 ** 9
            l.on_message = lambda s_, t, g, ref=None, n=n: msgs[n].append((s_, t, g, ref))
            l.on_control = lambda s_, op, ref, n=n: ctrls[n].append((s_, op, ref))
            l.on_notice = lambda mid, d, op, st, n=n: notices[n].append((mid, d, op, st))
        orig_sender = m.sender

        # 1. unicast cancel half-way
        mid = links[B].send_file(random.randbytes(60000), "half.bin", dest=C)
        until(lambda: any(x for x in links[C]._file_rx.values()), 60)
        time.sleep(1.0 * sim.SCALE)
        links[B].cancel(mid)
        until(lambda: status[B].get((mid, C)) in protocol.FINAL_STATES, 60)
        check(status[B].get((mid, C)) == CANCELLED, "sender: transfer CANCELLED")
        ok = until(lambda: any(x[2] == "half.bin" and not x[6] and "cancelled by NODE_B" in x[7] for x in got[C]), 60)
        check(ok, "receiver C told: 'cancelled by NODE_B'")
        check(not [f for f in os.listdir(os.path.join(tmp, C)) if f.startswith(".part")], "no partial file left at C")
        check(until(lambda: any(n[0] == mid and n[3] == DELIVERED for n in notices[B]), 60), "cancel notice ACKed by C")

        # 2. broadcast (ALL) cancel half-way
        mid = links[A].send_file(random.randbytes(60000), "all_half.bin", dest=ALL)
        until(lambda: all(links[x]._file_rx for x in (B, C, D)), 60)
        time.sleep(1.0 * sim.SCALE)
        links[A].cancel(mid)
        ok = until(lambda: all(any(x[2] == "all_half.bin" and "cancelled by NODE_A" in x[7] for x in got[n])
                               for n in (B, C, D)), 90)
        check(ok, "ALL transfer cancelled: B, C and D all told")

        # 3. delete for everyone: unicast text, then ALL text (one broadcast copy)
        mid = links[B].send_text("secret for C", C)
        until(lambda: status[B].get((mid, C)) in protocol.FINAL_STATES)
        links[B].delete(mid)
        ok = until(lambda: ctrls[C] and ctrls[C][-1][1] == protocol.CTRL_DELETE)
        shown = [x for x in msgs[C] if x[1] == "secret for C"]
        check(ok and shown and tuple(ctrls[C][-1][2]) == tuple(shown[0][3]), "unicast text: delete reaches C, ref matches")
        n0 = len(m.frames_by_src[B]) if hasattr(m, "frames_by_src") else None
        mid = links[B].send_text("hello all, oops", ALL)
        until(lambda: all(status[B].get((mid, d)) in protocol.FINAL_STATES for d in (A, C, D)))
        check(all(status[B].get((mid, d)) == DELIVERED for d in (A, C, D)), "ALL text delivered to A, C, D")
        links[B].delete(mid)
        for n in (A, C, D):
            shown = [x for x in msgs[n] if x[1] == "hello all, oops"]
            ok = until(lambda n=n: any(c[1] == protocol.CTRL_DELETE and shown and tuple(c[2]) == tuple(shown[0][3])
                                       for c in ctrls[n]), 60)
            check(ok and shown and shown[0][2], "ALL text: delete reaches %s, ref matches" % n)

        # 4. receiver stops an incoming transfer
        mid = links[D].send_file(random.randbytes(60000), "unwanted.bin", dest=A)
        until(lambda: links[A]._file_rx, 60)
        t0 = time.time()
        check(links[A].decline(D), "receiver A can stop the transfer from D")
        ok = until(lambda: status[D].get((mid, A)) in protocol.FINAL_STATES, 60)
        dt = (time.time() - t0) / sim.SCALE
        check(ok and status[D].get((mid, A)) == DECLINED and dt < 15, "sender D sees DECLINED (%.1f s)" % dt)

        # 5. one broadcast frame for ALL text, short preamble for back-to-back frames
        sent = []
        real = links[C].send_frame
        links[C].send_frame = lambda f: (sent.append(f), real(f))
        mid = links[C].send_text("one copy please", ALL)
        until(lambda: all(status[C].get((mid, d)) in protocol.FINAL_STATES for d in (A, B, D)))
        data = [Packet.from_body(f[f.find(SYNC_WORD) + 4:]) for f in sent]
        data = [p for p in data if p.ptype in (protocol.TYPE_DATA, protocol.TYPE_FILE)]
        # one copy = one sequence number, first sent as a broadcast (a lost frame may be repeated, same seq)
        check(len({p.seq for p in data}) == 1 and data[0].dst == 0xFF,
              "ALL text = one broadcast copy (%d transmission(s) of %d message(s))" % (len(data), len({p.seq for p in data})))
        sent.clear()
        mid = links[C].send_file(random.randbytes(3000), "burst.bin", dest=A)
        until(lambda: status[C].get((mid, A)) in protocol.FINAL_STATES)
        pre = [f.find(SYNC_WORD) for f in sent if Packet.from_body(f[f.find(SYNC_WORD) + 4:]).ptype == protocol.TYPE_FILE]
        check(pre and pre[0] == len(PREAMBLE) and min(pre) == links[C].short_preamble,
              "burst: first frame 64-byte preamble, following frames %s" % sorted(set(pre)))
        for l in links.values():
            l.stop()
    print("errors:", errs or "none")
    print("RESULT:", "PASS" if not errs else "FAIL")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
