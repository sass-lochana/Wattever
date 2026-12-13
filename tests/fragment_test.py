"""Usage: python3 tests/fragment_test.py

Text reassembly under heavy loss (25 % per hop): when a long (multi-fragment) message fails half-way, the next
message from the same node must be shown exactly as sent - it used to be glued onto the leftover fragments."""
import sys, random, time, threading
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.argv = sys.argv[:1]
import sim_4node as sim
from src.protocol import ALL, DELIVERED, FAILED
found = 0
for trial in range(3):
    random.seed(100 + trial)
    m = sim.Medium(loss=0.25)
    links, inbox, status = sim.build(sim.ROOT, m)
    time.sleep(3.0 * sim.SCALE * 3)
    C, B = "NODE_C", "NODE_B"
    long_txt = "LONG " + "x" * 600          # 4 fragments
    sent = []
    for i in range(6):
        sent.append((links[C].send_text(long_txt + str(i), B), long_txt + str(i)))
        sent.append((links[C].send_text("short %d" % i, B), "short %d" % i))
    sim.wait_done(status, [(C, (mid, B)) for mid, _ in sent], 600)
    for l in links.values(): l.stop()
    texts = [x[1] for x in inbox[B] if x[0] == C]
    for mid, t in sent:
        if status[C].get((mid, B)) == DELIVERED and t not in texts:
            glued = [x for x in texts if x.endswith(t) and x != t]
            print("trial %d: %r DELIVERED but shown as %r" % (trial, t, (glued[0][:20] + "..." + glued[0][-12:]) if glued else None))
            found += 1
print("bad deliveries:", found)
print("RESULT:", "PASS" if found == 0 else "FAIL")
sys.exit(1 if found else 0)
