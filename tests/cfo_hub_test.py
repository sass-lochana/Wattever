"""Usage: python3 tests/cfo_hub_test.py [snr_db]

Hub RX check: run gnuradio/epy/epy_cfo.py (gr stubbed) on bursts that alternate between three
spokes with different carrier offsets; report the CFO estimate error at the end of each preamble."""
import importlib.util
import sys
import types

import numpy as np

gr = types.ModuleType("gnuradio.gr")


class sync_block:
    def __init__(self, **kw):
        pass


gr.sync_block = sync_block
pkg = types.ModuleType("gnuradio")
pkg.gr = gr
sys.modules["gnuradio"] = pkg
sys.modules["gnuradio.gr"] = gr
import os
EPY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gnuradio", "epy", "epy_cfo.py")
spec = importlib.util.spec_from_file_location("epy_cfo", EPY)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

fs, rs, sps, alpha = 1e6, 50e3, 20, 0.35
rng = np.random.default_rng(1)


def rrc(ntaps):
    t = (np.arange(ntaps) - (ntaps - 1) / 2) / sps
    h = np.zeros_like(t)
    for i, x in enumerate(t):
        if abs(x) < 1e-9:
            h[i] = 1 - alpha + 4 * alpha / np.pi
        elif abs(abs(x) - 1 / (4 * alpha)) < 1e-9:
            h[i] = alpha / np.sqrt(2) * ((1 + 2 / np.pi) * np.sin(np.pi / (4 * alpha)) + (1 - 2 / np.pi) * np.cos(np.pi / (4 * alpha)))
        else:
            h[i] = (np.sin(np.pi * x * (1 - alpha)) + 4 * alpha * x * np.cos(np.pi * x * (1 + alpha))) / (np.pi * x * (1 - (4 * alpha * x) ** 2))
    return h / np.sqrt(np.sum(h ** 2))


taps = rrc(11 * sps + 1)
pre_bits = np.unpackbits(np.frombuffer(bytes([0xAA]) * 64 + bytes.fromhex("1ACFFC1D"), np.uint8))
import json
CFG = json.load(open(os.path.join(os.path.dirname(EPY), "..", "..", "config", "node_a.json")))
MAX_CFO = float(CFG.get("max_cfo_hz", 40000))
# offsets typical of +-20 ppm crystals at the configured RX frequency (~1.4 GHz -> up to ~+-56 kHz)
f_rx = CFG["rx_frequency_hz"]
spokes = {"NODE_B": 33e-6 * f_rx, "NODE_C": -39e-6 * f_rx, "NODE_D": 7e-6 * f_rx}
order = ["NODE_B", "NODE_C", "NODE_B", "NODE_D", "NODE_C", "NODE_D", "NODE_B", "NODE_D", "NODE_C"] * 2
snr_db = float(sys.argv[1]) if len(sys.argv) > 1 else 15.0

sig, marks = [], []
pos = 0
for k, who in enumerate(order):
    gap = int(rng.integers(30000, 120000))
    sig.append(np.zeros(gap, complex))
    pos += gap
    bits = np.concatenate([pre_bits, rng.integers(0, 2, 8 * 30)])
    up = np.zeros(len(bits) * sps, complex)
    up[::sps] = 2 * bits - 1
    b = np.convolve(up, taps)[: len(up)] * 0.7
    n = np.arange(len(b))
    b = b * np.exp(1j * (2 * np.pi * spokes[who] / fs * n + rng.uniform(0, 2 * np.pi)))
    sig.append(b)
    marks.append((who, pos + len(pre_bits) * sps - 32 * sps, pos + len(pre_bits) * sps - 32 * sps - 256 * sps))
    pos += len(b)
sig.append(np.zeros(50000, complex))
x = np.concatenate(sig)
p_sig = np.mean(np.abs(np.concatenate([s for s in sig if np.any(s)])) ** 2)
noise = np.sqrt(p_sig / 10 ** (snr_db / 10) / 2) * (rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x)))
x = x + noise
# RX low-pass exactly as in the flowgraph: cutoff 0.5*Rs*(1+a)+max_cfo+5000, 60 kHz transition, Hamming
cut = 0.5 * rs * (1 + alpha) + MAX_CFO + 5000
nt = int(3.3 * fs / 60000) | 1
tt = np.arange(nt) - (nt - 1) / 2
lpf = 2 * cut / fs * np.sinc(2 * cut / fs * tt) * np.hamming(nt)
x = np.convolve(x, lpf / lpf.sum(), "same").astype(np.complex64)

# finer: re-run sample-accurate trace of estimate at the marks
blk2 = mod.blk(samp_rate=fs, max_cfo=MAX_CFO, fft_size=4096, hop=1024, thresh_db=18.0, smooth=0.6)
trace = np.zeros(len(x))
for i in range(0, len(x), 1024):
    seg = x[i:i + 1024]
    o = np.zeros(len(seg), np.complex64)
    blk2.work([seg], [o])
    trace[i:i + len(seg)] = blk2.cfo
worst = 0
print("RX %.3f MHz, max_cfo %.0f Hz, SNR %.0f dB; spoke offsets %s" % (
    f_rx / 1e6, MAX_CFO, snr_db, {k: round(v) for k, v in spokes.items()}))
for who, at_sync, mid_pre in marks:
    err_sync = trace[at_sync] - spokes[who]
    err_mid = trace[mid_pre] - spokes[who]
    worst = max(worst, abs(err_sync))
    print("  %-7s true %+8.0f Hz | est err halfway through preamble %+8.0f Hz | at sync word %+7.0f Hz"
          % (who, spokes[who], err_mid, err_sync))
print("WORST residual at sync word: %.0f Hz (%.4f rad/symbol)" % (worst, 2 * np.pi * worst / rs))
# pass if every spoke's carrier offset is corrected to within 100 Hz by the sync word (Costas loop pulls in the rest)
ok = worst < 100
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
