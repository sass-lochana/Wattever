"""Frame Sync: locate preamble-tail + sync word in the sliced bit stream, cut out one frame body.

Inputs : 0 = complex symbols (after Costas), 1 = hard bits (uint8 0/1), same rate.
Output : message port 'frames' -> PMT pair(dict{snr_db, inverted}, u8vector(body)).
Body layout: TYPE SRC DST SEQ LEN PAYLOAD[LEN] CRC16(2).  LEN is byte 4, so the block can
find the frame end without understanding the rest.  CRC/address checks happen in Python.
The 48-bit pattern 0xAAAA1ACFFC1D is matched with up to `tolerance` bit errors, in normal and
inverted polarity (Costas loop for BPSK has a 180 degree ambiguity).
"""
import numpy as np
import pmt
from gnuradio import gr

PATTERN_HEX = 'AAAA1ACFFC1D'
HDR_BYTES = 5
CRC_BYTES = 2


class blk(gr.sync_block):
    def __init__(self, tolerance=4, max_payload=96):
        gr.sync_block.__init__(self, name='Frame Sync', in_sig=[np.complex64, np.uint8], out_sig=None)
        self.tol = int(tolerance)
        self.max_payload = int(max_payload)
        pat = np.unpackbits(np.frombuffer(bytes.fromhex(PATTERN_HEX), np.uint8))
        self.pat = pat.astype(np.float32) * 2 - 1
        self.plen = len(self.pat)
        self.bits = np.zeros(0, np.uint8)
        self.syms = np.zeros(0, np.complex64)
        self.state = 0          # 0 search, 1 header, 2 body
        self.inv = 0
        self.total = 0
        self.message_port_register_out(pmt.intern('frames'))

    def _emit(self, bits, syms):
        data = np.packbits(bits ^ self.inv).tobytes()
        mag = np.abs(syms.real)
        noise = float(np.var(mag) + np.mean(syms.imag ** 2))
        snr = 10.0 * np.log10(max(float(np.mean(mag)) ** 2, 1e-12) / max(noise, 1e-12))
        meta = pmt.make_dict()
        meta = pmt.dict_add(meta, pmt.intern('snr_db'), pmt.from_double(float(snr)))
        meta = pmt.dict_add(meta, pmt.intern('inverted'), pmt.from_bool(bool(self.inv)))
        self.message_port_pub(pmt.intern('frames'),
                              pmt.cons(meta, pmt.init_u8vector(len(data), list(data))))

    def work(self, input_items, output_items):
        n = len(input_items[0])
        self.syms = np.concatenate([self.syms, input_items[0]])
        self.bits = np.concatenate([self.bits, input_items[1]])
        while True:
            if self.state == 0:
                if len(self.bits) < self.plen:
                    break
                corr = np.correlate(self.bits.astype(np.float32) * 2 - 1, self.pat, 'valid')
                match = (self.plen + corr) / 2.0
                cand = np.nonzero((match >= self.plen - self.tol) | (match <= self.tol))[0]
                if len(cand) == 0:
                    keep = self.plen - 1
                    self.bits = self.bits[-keep:]
                    self.syms = self.syms[-keep:]
                    break
                c = int(cand[0])
                self.inv = 1 if match[c] <= self.tol else 0
                cut = c + self.plen
                self.bits = self.bits[cut:]
                self.syms = self.syms[cut:]
                self.state = 1
            if self.state == 1:
                if len(self.bits) < HDR_BYTES * 8:
                    break
                hdr = np.packbits(self.bits[:HDR_BYTES * 8] ^ self.inv)
                length = int(hdr[4])
                if length > self.max_payload:
                    self.state = 0
                    continue
                self.total = (HDR_BYTES + length + CRC_BYTES) * 8
                self.state = 2
            if self.state == 2:
                if len(self.bits) < self.total:
                    break
                self._emit(self.bits[:self.total], self.syms[:self.total])
                self.bits = self.bits[self.total:]
                self.syms = self.syms[self.total:]
                self.state = 0
        return n
