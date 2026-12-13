"""Node: wires config, logger, modem (GNU Radio), transmitter, receiver and the reliable link.

4-node version: one hub (repeater) + three spokes, see src/protocol.py."""
import json
import os
import queue
import time

from . import filexfer
from .logger import CommLogger
from .modem import Modem
from .protocol import ALL, CTRL_CANCEL, CTRL_DELETE, ROLE_HUB, ROLE_SPOKE, ReliableLink, Stats

# --speed / "speed" profiles: symbol rate on the air (all four nodes must use the same one)
SPEED_PROFILES = {"normal": 50000, "fast": 100000, "turbo": 125000}
from .receiver import Receiver
from .transmitter import Transmitter

REQUIRED = ["node_id", "role", "hub_node_id", "address_book", "pluto_uri", "tx_frequency_hz",
            "rx_frequency_hz", "sample_rate_hz", "symbol_rate_baud", "rf_bandwidth_hz",
            "tx_attenuation_db", "rx_gain_db", "rrc_rolloff", "tx_digital_amplitude",
            "pluto_buffer_samples", "max_payload_bytes", "ack_timeout_s", "max_retries",
            "heartbeat_interval_s", "zmq_tx_port", "zmq_rx_port", "log_dir"]


def load_config(path: str, speed: str = None) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if speed:
        cfg["speed"] = speed
    missing = [k for k in REQUIRED if k not in cfg]
    if missing:
        raise ValueError("config %s missing keys: %s" % (path, ", ".join(missing)))
    book = cfg["address_book"]
    for k in ("node_id", "hub_node_id"):
        if cfg[k] not in book:
            raise ValueError("%s=%s not in address_book" % (k, cfg[k]))
    addrs = list(book.values())
    if len(set(addrs)) != len(addrs) or not all(isinstance(a, int) and 1 <= a <= 254 for a in addrs):
        raise ValueError("address_book addresses must be unique integers 1..254 (255 = broadcast)")
    if cfg["role"] not in (ROLE_HUB, ROLE_SPOKE):
        raise ValueError("role must be 'hub' or 'spoke'")
    if (cfg["role"] == ROLE_HUB) != (cfg["node_id"] == cfg["hub_node_id"]):
        raise ValueError("role='hub' exactly when node_id == hub_node_id")
    cfg.setdefault("default_destination", cfg.get("remote_node_id", ALL))
    if cfg["default_destination"] != ALL and (cfg["default_destination"] not in book or
                                               cfg["default_destination"] == cfg["node_id"]):
        raise ValueError("default_destination must be 'ALL' or another node in address_book")
    cfg.setdefault("received_dir", "received")          # where incoming files / voice messages are saved
    cfg.setdefault("max_file_bytes", filexfer.MAX_FILE_BYTES)   # 4 GiB - 1 = protocol maximum (32-bit size field)
    if not 1 <= int(cfg["max_file_bytes"]) <= filexfer.MAX_FILE_BYTES:
        raise ValueError("max_file_bytes must be 1 .. %d (4 GiB - 1, the protocol maximum)" % filexfer.MAX_FILE_BYTES)
    cfg.setdefault("file_max_retries", 15)               # per-chunk retries for files / voice (text uses max_retries)
    cfg.setdefault("voice_bitrate", "12k")               # Opus bitrate when ffmpeg is installed (6k is hissy)
    cfg.setdefault("sent_dir", "sent")                   # local copy of every voice message sent (to play back)
    cfg.setdefault("voice_input", "auto")                # auto | arecord | qt  (GUI microphone backend)
    cfg.setdefault("max_voice_seconds", 20)              # recorder auto-stops here
    cfg.setdefault("file_window", 8)                     # file / voice: chunks per burst before one ACK
    cfg.setdefault("ack_slot_s", 0.06)                   # broadcast (ALL) transfers: per-spoke ACK slot
    cfg.setdefault("file_window_max", 32)                # burst grows up to this many chunks (big files)
    cfg.setdefault("short_preamble_bytes", 16)           # preamble of frames that follow without a gap (64 = off)
    if not 4 <= int(cfg["short_preamble_bytes"]) <= 64:
        raise ValueError("short_preamble_bytes must be 4..64")
    speed = cfg.get("speed")
    if speed is not None:
        if speed not in SPEED_PROFILES:
            raise ValueError("speed must be one of %s" % ", ".join(SPEED_PROFILES))
        cfg["symbol_rate_baud"] = SPEED_PROFILES[speed]
    if not 1 <= int(cfg["file_window"]) <= int(cfg["file_window_max"]) <= 64:
        raise ValueError("need 1 <= file_window <= file_window_max <= 64")
    return cfg


class Node:
    def __init__(self, cfg: dict, project_root: str):
        self.cfg = cfg
        self.root = project_root
        log_dir = cfg["log_dir"]
        if not os.path.isabs(log_dir):
            log_dir = os.path.join(project_root, log_dir)
        self.received_dir = cfg["received_dir"]
        if not os.path.isabs(self.received_dir):
            self.received_dir = os.path.join(project_root, self.received_dir)
        self.sent_dir = cfg["sent_dir"]
        if not os.path.isabs(self.sent_dir):
            self.sent_dir = os.path.join(project_root, self.sent_dir)
        self.last_voice_path = None
        self.log = CommLogger(log_dir)
        self.stats = Stats()
        self.events = queue.Queue()          # consumed by the GUI / CLI: ("rx"|"status"|"log", ...)
        self.log.listeners.append(lambda line: self.events.put(("log", line)))
        self.modem = Modem(cfg, project_root, self.log)
        self.tx = Transmitter(cfg["zmq_tx_port"], self.log)
        self.link = ReliableLink(
            cfg["node_id"], cfg["address_book"], self.tx.send_frame, self.log,
            self.stats, on_message=self._on_message, on_status=self._on_status,
            role=cfg["role"], hub_id=cfg["hub_node_id"], ack_timeout=cfg["ack_timeout_s"], max_retries=cfg["max_retries"],
            max_payload=cfg["max_payload_bytes"], heartbeat_interval=cfg["heartbeat_interval_s"],
            on_file=self._on_file, on_progress=self._on_progress, on_file_progress=self._on_file_progress,
            file_dir=self.received_dir, max_file_bytes=cfg["max_file_bytes"],
            file_max_retries=cfg["file_max_retries"], file_window=cfg["file_window"],
            ack_slot=cfg["ack_slot_s"], symbol_rate=cfg["symbol_rate_baud"], file_window_max=cfg["file_window_max"],
            short_preamble=cfg["short_preamble_bytes"], on_notice=self._on_notice, on_control=self._on_control)
        self.rx = Receiver(cfg["zmq_rx_port"], self.link.handle_packet, self._on_crc_error,
                           self._on_bad_frame, self.log)
        self.running = False
        self.outgoing = {}                   # msg_id -> what was sent (for "resend")

    # callbacks -> event queue
    def _on_message(self, src, text, group=False, ref=None):
        self.events.put(("rx", time.time(), src, text, group, ref))

    def _on_notice(self, msg_id, dest, op, status):
        self.events.put(("notice", msg_id, dest, "cancel" if op == CTRL_CANCEL else "delete", status))

    def _on_control(self, src, op, ref):
        self.events.put(("control", src, "cancel" if op == CTRL_CANCEL else "delete", ref))

    def _on_status(self, msg_id, dest, status, text):
        self.events.put(("status", msg_id, dest, status, text, time.time()))

    def _on_file(self, src, kind, name, path, size, group, ok, note, ref=None):
        self.events.put(("file", time.time(), src, kind, name, path, size, group, ok, note, ref))

    def _on_progress(self, msg_id, dest, done, total, rate=0.0, eta=None):
        self.events.put(("progress", msg_id, dest, done, total, rate, eta))

    def _on_file_progress(self, src, kind, name, done, total, rate=0.0):
        self.events.put(("file_progress", src, kind, name, done, total, rate))

    def _on_crc_error(self, nbytes, snr):
        self.stats.inc("crc_errors")
        self.log.log("RX", "CRC ERROR frame discarded (%d bytes, snr=%.1fdB)" % (nbytes, snr))

    def _on_bad_frame(self, why):
        self.stats.inc("packets_dropped")
        self.log.log("RX", "DROP malformed frame: %s" % why)

    # lifecycle
    def start(self):
        self.log.log("SYSTEM", "Wattever node %s starting (role %s, hub %s, peers %s)" % (
            self.cfg["node_id"], self.cfg["role"], self.cfg["hub_node_id"], ", ".join(self.link.peers)))
        self.modem.start()
        self.tx.start()
        self.rx.start()
        self.link.start()
        self.running = True

    def stop(self):
        if not self.running:
            self.log.close()
            return
        self.running = False
        self.link.stop()
        self.tx.stop()
        self.rx.stop()
        self.modem.stop()
        self.log.log("SYSTEM", "node stopped")
        self.log.close()

    @property
    def peers(self):
        return list(self.link.peers)

    def send(self, text: str, dest: str = None) -> int:
        mid = self.link.send_text(text, dest or self.cfg["default_destination"])
        self.outgoing[mid] = ("text", text)
        return mid

    def send_file(self, path: str, dest: str = None) -> int:
        """Send any file up to max_file_bytes (default 4 GiB - 1).  It is streamed from disk while sending,
        never loaded into memory.  Raises ValueError / OSError on bad input."""
        if not os.path.isfile(path):
            raise ValueError("not a file: %s" % path)
        size = os.path.getsize(path)
        if size > self.cfg["max_file_bytes"]:
            raise ValueError("file too large: %s (limit %s; raise max_file_bytes in the config)" % (
                filexfer.human_size(size), filexfer.human_size(self.cfg["max_file_bytes"])))
        mid = self.link.send_path(path, os.path.basename(path), filexfer.KIND_FILE, filexfer.CODEC_RAW,
                                  dest or self.cfg["default_destination"])
        self.outgoing[mid] = ("file", path)
        return mid

    def resend(self, msg_id: int, dest: str) -> int:
        """Send a previous message again (e.g. after "✗ Delivery failed") to one destination."""
        what = self.outgoing.get(msg_id)
        if what is None:
            raise ValueError("message %d cannot be resent" % msg_id)
        if what[0] == "text":
            return self.send(what[1], dest)
        if what[0] == "file":
            return self.send_file(what[1], dest)
        _, data, name, codec = what
        mid = self.link.send_file(data, name, filexfer.KIND_AUDIO, codec, dest)
        self.outgoing[mid] = what
        return mid

    def estimate_seconds(self, nbytes: int, dest: str = None) -> float:
        """Rough transfer time for the GUI (measured speed of the last transfer, else ~1.5 kB/s)."""
        rate = self.link.measured_rate or 1500.0
        return nbytes / rate

    def send_voice(self, pcm8k: bytes, dest: str = None) -> int:
        """Send a voice message: 16-bit mono 8 kHz PCM, compressed with Opus (ffmpeg) or ADPCM."""
        if len(pcm8k) < filexfer.VOICE_RATE * 2 * 0.3:
            raise ValueError("voice message too short (< 0.3 s of sound)")
        data, codec, ext = filexfer.encode_voice(pcm8k, self.cfg["voice_bitrate"])
        if len(data) > self.cfg["max_file_bytes"]:
            raise ValueError("voice message is %s after compression, limit %s (%s); record a shorter message%s" % (
                filexfer.human_size(len(data)), filexfer.human_size(self.cfg["max_file_bytes"]),
                "Opus" if codec == filexfer.CODEC_RAW else "ADPCM",
                "" if codec == filexfer.CODEC_RAW else " or install ffmpeg (Opus is 5x smaller)"))
        name = "voice_%s_%s%s" % (self.cfg["node_id"], time.strftime("%H%M%S"), ext)
        self.log.log("MESSAGE", "voice %.1f s -> %s %s" % (
            len(pcm8k) / 2.0 / filexfer.VOICE_RATE, "Opus %s" % self.cfg["voice_bitrate"]
            if codec == filexfer.CODEC_RAW else "ADPCM", filexfer.human_size(len(data))))
        try:      # keep exactly what goes on the air, decoded the same way as on the receiver -> local ▶ Play
            self.last_voice_path = filexfer.finalize_received(filexfer.KIND_AUDIO, codec, data, name, self.sent_dir)
        except OSError as e:
            self.last_voice_path = None
            self.log.log("ERROR", "could not keep a copy of the voice message: %s" % e)
        mid = self.link.send_file(data, name, filexfer.KIND_AUDIO, codec, dest or self.cfg["default_destination"])
        self.outgoing[mid] = ("voice", data, name, codec)
        return mid

    def send_voice_capture(self, raw: bytes, rate: int, channels: int, sample_format: str, dest: str = None):
        """Microphone capture / WAV samples -> cleaned 8 kHz voice -> send.  Slow-ish (ffmpeg): call it from a
        worker thread, never the GUI thread.  Returns (msg_id, seconds_of_audio)."""
        pcm, info, problem = filexfer.prepare_voice(raw, rate, channels, sample_format)
        self.log.log("MESSAGE", "voice capture %d Hz %d ch %s: peak %s dBFS, noise %s dBFS, speech/noise %s dB" % (
            rate, channels, info.get("format"), info.get("peak_dbfs"), info.get("noise_dbfs"), info.get("contrast_db")))
        if problem:
            raise ValueError(problem)
        return self.send_voice(pcm, dest), len(pcm) / 2.0 / filexfer.VOICE_RATE

    def send_voice_wav(self, path: str, dest: str = None):
        return self.send_voice_capture(*filexfer.read_wav(path), dest=dest)

    def cancel(self, msg_id: int):
        """Stop a transfer; receivers that already got part of it are told (their partial file is removed)."""
        self.link.cancel(msg_id)

    def delete(self, msg_id: int) -> int:
        """Delete for everyone: stop it if still going and tell every node that received (part of) it."""
        self.outgoing.pop(msg_id, None)
        return self.link.delete(msg_id)

    def decline(self, src: str) -> bool:
        """Stop the file / voice message currently arriving from src (the sender sees 'Declined')."""
        return self.link.decline(src)

    def status(self) -> dict:
        alive = self.modem.alive
        peers = {p: {"online": self.link.peer_online(p),
                     "snr_db": self.link.peer_snr.get(p, float("nan"))} for p in self.link.peers}
        return {"connected": self.link.connected, "tx_active": alive, "rx_active": alive,
                "peers": peers, "stats": self.stats.snapshot()}
