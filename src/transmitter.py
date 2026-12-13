"""Transmitter: frames -> PMT PDU -> ZeroMQ PUSH -> GNU Radio 'ZMQ PULL Message Source'."""
import queue
import threading

import pmt
import zmq


class Transmitter:
    def __init__(self, port: int, log):
        self.addr = "tcp://127.0.0.1:%d" % port
        self.log = log
        self._q = queue.Queue()
        self._stop = threading.Event()
        self._ctx = zmq.Context.instance()
        self._sock = self._ctx.socket(zmq.PUSH)
        self._sock.setsockopt(zmq.LINGER, 200)
        self._sock.setsockopt(zmq.SNDTIMEO, 1000)
        self._sock.connect(self.addr)
        self._thread = threading.Thread(target=self._run, name="tx", daemon=True)
        self.frames_sent = 0

    def start(self):
        self._thread.start()

    def send_frame(self, frame: bytes):
        """Non-blocking: queue one complete over-the-air frame (preamble+sync+body)."""
        self._q.put(frame)

    def _run(self):
        while not self._stop.is_set():
            try:
                frame = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            msg = pmt.serialize_str(pmt.cons(pmt.PMT_NIL, pmt.init_u8vector(len(frame), list(frame))))
            while not self._stop.is_set():
                try:
                    self._sock.send(msg)
                    self.frames_sent += 1
                    break
                except zmq.Again:
                    continue
                except zmq.ZMQError as e:
                    self.log.log("ERROR", "tx zmq error: %s" % e)
                    break

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1.5)
        self._sock.close(0)
