"""TX Burst Source: PDU bytes -> BPSK symbols (complex), idle = 0+0j (no carrier).

Message input 'pdu' : PMT pair(meta, u8vector) holding one complete over-the-air frame
                      (preamble + sync word + body).  Bits are sent MSB first, bit 0 -> -1, bit 1 -> +1.
Output (complex64)  : BPSK symbols at the symbol rate (the RRC interpolator follows).
The block never starves the PlutoSDR Sink: when no frame is queued it emits idle symbols.

LOW-LATENCY NOTE (speed-up version): this block used to output uint8 "bit" symbols into a separate
Chunks-to-Symbols block.  Because a source that fills idle never lets its output buffers drain, every
queued frame had to wait behind two always-full buffers of idle symbols (uint8 buffers are at least
4096 items -> 82 ms, plus 4096 complex items in the mapper -> 82 ms) before reaching the radio, i.e.
~165 ms of extra latency on EVERY transmission.  Mapping to complex here and keeping this block's output
buffer small (maxoutbuf=512 in the flowgraph -> ~10 ms at 50 kBd) removes that delay; the ARQ round trip
(DATA + ACK, and twice that via the hub) shrinks accordingly.  The waveform on the air is identical.
"""
import threading
from collections import deque

import numpy as np
import pmt
from gnuradio import gr

_TABLE = np.array([-1 + 0j, 1 + 0j, 0j], dtype=np.complex64)


class blk(gr.sync_block):
    def __init__(self, guard_bits=32):
        gr.sync_block.__init__(self, name='TX Burst Source', in_sig=None, out_sig=[np.complex64])
        self.guard_bits = int(guard_bits)
        self._q = deque()
        self._cur = None
        self._pos = 0
        self._lock = threading.Lock()
        self.message_port_register_in(pmt.intern('pdu'))
        self.set_msg_handler(pmt.intern('pdu'), self._handle)

    def _handle(self, msg):
        if not pmt.is_pair(msg):
            return
        data = pmt.cdr(msg)
        if not pmt.is_u8vector(data):
            return
        raw = np.array(pmt.u8vector_elements(data), dtype=np.uint8)
        bits = np.concatenate([np.unpackbits(raw), np.full(self.guard_bits, 2, np.uint8)])
        frame = _TABLE[bits]
        with self._lock:
            self._q.append(frame)

    def work(self, input_items, output_items):
        out = output_items[0]
        n = len(out)
        filled = 0
        while filled < n:
            if self._cur is None:
                with self._lock:
                    if not self._q:
                        break
                    self._cur = self._q.popleft()
                    self._pos = 0
            take = min(n - filled, len(self._cur) - self._pos)
            out[filled:filled + take] = self._cur[self._pos:self._pos + take]
            filled += take
            self._pos += take
            if self._pos >= len(self._cur):
                self._cur = None
        if filled < n:
            out[filled:] = 0
        return n
