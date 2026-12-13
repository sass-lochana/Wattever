#!/usr/bin/env python3
"""Run every Wattever off-hardware test and print a summary.

    python3 tests/run_all.py            # all tests (about 5 minutes; the radio simulations run in scaled real time)
    python3 tests/run_all.py --quick    # only the fast unit / GUI / DSP tests (under a minute)

No SDR, GNU Radio or display is needed: the radio link is simulated, GNU Radio / ZeroMQ / Qt are stubbed where
they would be needed.  Tests run one after another (the simulations are timing based and must not compete for CPU).
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

TESTS = [  # (file, what it checks, quick?)
    ("tx_burst_test.py", "TX burst block: same BPSK symbols as the reference chain", True),
    ("cfo_hub_test.py", "hub receiver: coarse carrier-offset correction on alternating spoke bursts", True),
    ("gui_logic_test.py", "GUI logic (Qt stubbed): bubbles, colours, notices, themes, long messages", True),
    ("sim_4node.py", "text chat: 4 nodes, hub relay, loss 0/10/25 %, collisions, duplicates", False),
    ("fragment_test.py", "long text: a half-failed message never corrupts the next one", False),
    ("sim_files.py", "files + voice: windowed ARQ, broadcast to ALL, >256 chunks, reject, cancel, offline node", False),
    ("large_file_test.py", "large files streamed from disk, live speed / ETA, disk-full, 4 GiB limit", False),
    ("voice_quality_test.py", "voice: capture formats, hiss removal, codecs, lossy link -> recognisable speech", False),
    ("notice_test.py", "cancel / delete reach the receivers, receiver stop, one-copy ALL text, short preamble", False),
]


def main():
    quick = "--quick" in sys.argv
    rows, failed = [], 0
    t_all = time.time()
    for name, what, is_quick in TESTS:
        if quick and not is_quick:
            continue
        print("running %-24s %s ..." % (name, what), flush=True)
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, os.path.join(HERE, name)], cwd=ROOT, capture_output=True, text=True,
                               timeout=1800)
            out = (r.stdout + r.stderr).strip().splitlines()
            ok = r.returncode == 0 and not any(line.startswith("RESULT: FAIL") for line in out)
            last = next((l for l in reversed(out) if l.strip()), "")
        except subprocess.TimeoutExpired:
            ok, last, out = False, "timeout", []
        failed += not ok
        rows.append((name, "PASS" if ok else "FAIL", time.time() - t0, last if not ok else ""))
        print("   -> %s (%.0f s)%s" % ("PASS" if ok else "FAIL", time.time() - t0, "" if ok else ": " + last), flush=True)
        if not ok:                                  # show what went wrong
            print("      " + "\n      ".join(out[-25:] if "out" in dir() else []), flush=True)
    print("\n%-26s %-6s %8s" % ("test", "result", "time"))
    print("-" * 44)
    for name, res, dt, _ in rows:
        print("%-26s %-6s %7.0fs" % (name, res, dt))
    print("-" * 44)
    print("%d passed, %d failed, %.1f min" % (len(rows) - failed, failed, (time.time() - t_all) / 60))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
