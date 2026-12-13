"""Usage: python3 tests/tx_burst_test.py

Checks the low-latency TX Burst Source (gnuradio/epy/epy_tx_burst.py, gr + pmt stubbed): its complex output
must be exactly the old chain's waveform input, i.e. bits MSB first mapped 0 -> -1, 1 -> +1, then 32 guard
symbols and idle = 0+0j, for frames queued back to back and split across arbitrary work() calls."""
import importlib.util
import os
import sys
import types

import numpy as np

gr = types.ModuleType("gnuradio.gr")


class sync_block:
    def __init__(self, **kw):
        pass

    def message_port_register_in(self, *a):
        pass

    def set_msg_handler(self, *a):
        pass


gr.sync_block = sync_block
pkg = types.ModuleType("gnuradio")
pkg.gr = gr
sys.modules["gnuradio"], sys.modules["gnuradio.gr"] = pkg, gr
pm = types.ModuleType("pmt")
pm.intern = lambda x: x
pm.is_pair = lambda m: True
pm.cdr = lambda m: m[1]
pm.is_u8vector = lambda d: True
pm.u8vector_elements = lambda d: d
sys.modules["pmt"] = pm
EPY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gnuradio", "epy", "epy_tx_burst.py")
spec = importlib.util.spec_from_file_location("epy_tx_burst", EPY)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

rng = np.random.default_rng(0)
frames = [list(rng.integers(0, 256, n)) for n in (75, 171, 275)]
blk = mod.blk(guard_bits=32)
for f in frames:
    blk._handle((None, f))
expect = np.concatenate([np.concatenate([np.unpackbits(np.array(f, np.uint8)).astype(np.float32) * 2 - 1,
                                         np.zeros(32)]) for f in frames]).astype(np.complex64)
got = []
total = len(expect) + 500
while sum(map(len, got)) < total:
    buf = np.full(int(rng.integers(1, 700)), 9 + 9j, np.complex64)
    assert blk.work([], [buf]) == len(buf)
    got.append(buf)
got = np.concatenate(got)
ok = np.array_equal(got[:len(expect)], expect) and not np.any(got[len(expect):total])
print("tx_burst: %d symbols, BPSK mapping + guard + idle %s" % (len(expect), "OK" if ok else "WRONG"))
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
