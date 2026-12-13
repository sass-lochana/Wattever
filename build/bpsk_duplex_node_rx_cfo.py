"""Coarse CFO corrector for BPSK bursts.

Two independent E200 oscillators differ by up to tens of ppm, i.e. tens of kHz at VHF/UHF,
far more than a Costas loop can pull in.  BPSK squared is a tone at 2*df, so this block
squares a sliding window, FFTs it, finds the tone, and derotates the stream by the estimate.
The estimate is held between bursts (oscillator offsets are quasi-static).
"""
import numpy as np
from gnuradio import gr


class blk(gr.sync_block):
    def __init__(self, samp_rate=1000000.0, max_cfo=40000.0, fft_size=4096, hop=1024,
                 thresh_db=18.0, smooth=0.6):
        gr.sync_block.__init__(self, name='Coarse CFO Corrector',
                               in_sig=[np.complex64], out_sig=[np.complex64])
        self.fs = float(samp_rate)
        self.N = int(fft_size)
        self.hop = int(hop)
        self.thresh_db = float(thresh_db)
        self.smooth = float(smooth)
        self.win = np.hanning(self.N).astype(np.float32)
        freqs = np.fft.fftfreq(self.N, 1.0 / self.fs)
        self.idx = np.nonzero(np.abs(freqs) <= 2.0 * float(max_cfo))[0]
        self.hist = np.zeros(0, np.complex64)
        self.cfo = 0.0
        self.have_est = False
        self.phase = 0.0
        self.since = 0

    def _estimate(self):
        h = self.hist - self.hist.mean()
        sp = np.abs(np.fft.fft((h * h) * self.win)) ** 2
        sub = sp[self.idx]
        pk = int(np.argmax(sub))
        ratio_db = 10.0 * np.log10((sub[pk] + 1e-30) / (np.median(sp) + 1e-30))
        if ratio_db < self.thresh_db:
            return
        g = int(self.idx[pk])
        a, b, c = (np.log(sp[(g - 1) % self.N] + 1e-30), np.log(sp[g] + 1e-30),
                   np.log(sp[(g + 1) % self.N] + 1e-30))
        den = a - 2.0 * b + c
        delta = 0.5 * (a - c) / den if den != 0 else 0.0
        k = g + delta
        if k > self.N / 2:
            k -= self.N
        est = 0.5 * k * self.fs / self.N
        if self.have_est:
            self.cfo = (1 - self.smooth) * self.cfo + self.smooth * est
        else:
            self.cfo = est
            self.have_est = True

    def work(self, input_items, output_items):
        x = input_items[0]
        y = output_items[0]
        n = len(x)
        i = 0
        while i < n:
            m = min(self.hop - self.since, n - i)
            seg = x[i:i + m]
            w = 2.0 * np.pi * self.cfo / self.fs
            rot = np.exp(-1j * (self.phase + w * np.arange(m))).astype(np.complex64)
            y[i:i + m] = seg * rot
            self.phase = (self.phase + w * m) % (2.0 * np.pi)
            self.hist = np.concatenate([self.hist, seg])[-self.N:]
            self.since += m
            i += m
            if self.since >= self.hop:
                self.since = 0
                if len(self.hist) == self.N:
                    self._estimate()
        return n
