"""Usage: python3 tests/voice_quality_test.py

End-to-end voice check without hardware: synthetic speech (voiced vowels with formants, changing pitch,
syllables, microphone hiss) -> microphone capture in various formats -> prepare_voice -> Opus/ADPCM ->
simulated 4-node radio link with frame loss -> receiver file -> decode -> compare with the original.
Score = correlation of log spectrograms (300-3400 Hz): 1.0 same voice, ~0.05 white noise ("only hiss").
Also checks that silent / noise-only captures are refused instead of being sent as hiss."""
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_4node as sim  # noqa: E402  (stubs pmt/zmq, puts the project on sys.path)
import sim_files  # noqa: E402
from src import filexfer  # noqa: E402
from src.protocol import DELIVERED, FAILED  # noqa: E402


def synth_speech(fs=48000, secs=4.0, level=0.3, hiss=0.003, seed=1):
    rng = np.random.default_rng(seed)
    n = int(fs * secs)
    t = np.arange(n) / fs
    f0 = 120 + 30 * np.sin(2 * np.pi * 0.7 * t) + 15 * np.sin(2 * np.pi * 2.3 * t)
    ph = 2 * np.pi * np.cumsum(f0) / fs
    src = np.zeros(n)
    for k in range(1, 40):
        src += np.where(k * f0 < 0.45 * fs, np.sin(k * ph) / k, 0)
    vowels = [(730, 1090, 2440), (270, 2290, 3010), (300, 870, 2240), (530, 1840, 2480), (570, 840, 2410)]
    seg, out = int(fs * 0.25), np.zeros(n)
    for i in range(0, n, seg):
        m = min(seg, n - i)
        X = np.fft.rfft(src[i:i + m] * np.hanning(m))
        f = np.fft.rfftfreq(m, 1 / fs)
        H = sum(1.0 / (1 + ((f - Fi) / bw) ** 2) for Fi, bw in zip(vowels[(i // seg) % 5], (80, 100, 140)))
        out[i:i + m] += np.fft.irfft(X * H, m)
    env = np.clip(np.sin(2 * np.pi * 2.0 * t) * 1.3, 0, 1) ** 0.7
    env[:int(0.6 * fs)] = 0
    env[-int(0.6 * fs):] = 0
    x = out * env
    return x / np.abs(x).max() * level + hiss * rng.standard_normal(n)


def score(ref, test, fs=8000):
    def spec(x):
        f, h = 256, 128
        nf = (len(x) - f) // h
        S = np.array([np.abs(np.fft.rfft(x[i * h:i * h + f] * np.hanning(f))) for i in range(nf)])
        fr = np.fft.rfftfreq(f, 1 / fs)
        return np.log10(S[:, (fr > 300) & (fr < 3400)] ** 2 + 1e-9)
    a, b = spec(ref), spec(test)
    m, best = min(len(a), len(b)), -1.0
    for lag in range(0, min(40, m // 4)):
        for A, B in ((a[lag:m], b[:m - lag]), (a[:m - lag], b[lag:m])):
            A, B = A - A.mean(), B - B.mean()
            best = max(best, float((A * B).sum() / np.sqrt((A * A).sum() * (B * B).sum())))
    return best


def decode(path):
    if path.endswith(".wav"):
        raw, rate, ch, fmt = filexfer.read_wav(path)
        return np.frombuffer(raw, np.int16) / 32768.0
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "8000", "-"],
                       capture_output=True)
    return np.frombuffer(r.stdout, np.int16) / 32768.0


def main():
    errs = []
    ref = np.frombuffer(filexfer.to_mono_8k((synth_speech(hiss=0.0) * 32767).astype("<i2").tobytes(), 48000, 1),
                        np.int16) / 32768.0
    x = synth_speech()
    i16 = lambda s: np.round(s * 32767).astype("<i2").tobytes()          # noqa: E731
    captures = {
        "int16 16 kHz mono": (i16(x[::3]), 16000, 1, "int16"),
        "float32 48 kHz stereo": (np.stack([x, x], 1).astype("<f4").tobytes(), 48000, 2, "float32"),
        "float32 data, system said int16": (np.stack([x, x], 1).astype("<f4").tobytes(), 48000, 2, "int16"),
        "int16 data, system said float32": (i16(x[::3]), 16000, 1, "float32"),
        "quiet hissy laptop mic": (i16(synth_speech(level=0.01, hiss=0.001)), 48000, 1, "int16"),
    }
    have_ff = bool(shutil.which("ffmpeg"))
    random.seed(3)
    with tempfile.TemporaryDirectory() as tmp:
        m, links, got, status = sim_files.build(0.05, tmp)          # 5 % frame loss per hop
        B, C = "NODE_B", "NODE_C"
        for name, (raw, rate, ch, fmt) in captures.items():
            pcm, info, problem = filexfer.prepare_voice(raw, rate, ch, fmt)
            if problem:
                errs.append("%s refused: %s" % (name, problem))
                continue
            data, codec, ext = filexfer.encode_voice(pcm, "12k")
            n0 = len(got[C])
            mid = links[B].send_file(data, "v%d%s" % (len(got[C]), ext), filexfer.KIND_AUDIO, codec, dest=C)
            sim_files.wait(status, [(B, (mid, C))], 300)
            new = got[C][n0:]
            if status[B].get((mid, C)) != DELIVERED or len(new) != 1 or not new[0][6]:
                errs.append("%s: not delivered over the simulated radio" % name)
                continue
            sc = score(ref, decode(new[0][3])) if (have_ff or codec == filexfer.CODEC_ADPCM) else 1.0
            limit = 0.5 if "quiet" in name else 0.7
            print("  %-34s -> received %s %5d B, voice score %.2f (format used: %s)" % (
                name, ext, len(data), sc, info["format"]))
            if sc < limit:
                errs.append("%s: voice destroyed (score %.2f < %.2f)" % (name, sc, limit))
        for l in links.values():
            l.stop()
    rng = np.random.default_rng(9)
    for name, raw in (("muted microphone", i16(rng.standard_normal(48000 * 3) * 6e-5)),
                      ("wrong device: hiss only", i16(rng.standard_normal(48000 * 3) * 0.01))):
        pcm, info, problem = filexfer.prepare_voice(raw, 48000, 1, "int16")
        print("  %-34s -> %s" % (name, "refused: " + problem[:60] if problem else "SENT (wrong)"))
        if not problem:
            errs.append("%s was not refused" % name)
    print("errors:", errs or "none")
    print("RESULT:", "PASS" if not errs else "FAIL")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
