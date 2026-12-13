"""Receiver: GNU Radio 'ZMQ PUSH Message Sink' -> ZeroMQ PULL -> Packet parsing (CRC) -> callback."""
import threading

import pmt
import zmq

from .packet import CRCError, Packet, PacketError


class Receiver:
    def __init__(self, port: int, on_packet, on_crc_error, on_bad_frame, log):
        self.addr = "tcp://127.0.0.1:%d" % port
        self.on_packet = on_packet
        self.on_crc_error = on_crc_error
        self.on_bad_frame = on_bad_frame
        self.log = log
        self._stop = threading.Event()
        self._ctx = zmq.Context.instance()
        self._sock = self._ctx.socket(zmq.PULL)
        self._sock.setsockopt(zmq.LINGER, 0)
        self._sock.connect(self.addr)
        self._thread = threading.Thread(target=self._run, name="rx", daemon=True)

    def start(self):
        self._thread.start()

    def _run(self):
        poller = zmq.Poller()
        poller.register(self._sock, zmq.POLLIN)
        while not self._stop.is_set():
            if not dict(poller.poll(200)):
                continue
            try:
                p = pmt.deserialize_str(self._sock.recv())
                body = bytes(pmt.u8vector_elements(pmt.cdr(p)))
                meta = pmt.to_python(pmt.car(p)) if pmt.is_dict(pmt.car(p)) else {}
                snr = float(dict(meta).get("snr_db", float("nan")))
            except Exception as e:
                self.log.log("ERROR", "rx pdu decode failed: %s" % e)
                continue
            try:
                pkt = Packet.from_body(body)
            except CRCError:
                self.on_crc_error(len(body), snr)
                continue
            except PacketError as e:
                self.on_bad_frame(str(e))
                continue
            try:
                self.on_packet(pkt, snr)
            except Exception as e:  # never kill the RX thread
                self.log.log("ERROR", "rx handler exception: %r" % e)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1.5)
        self._sock.close(0)
