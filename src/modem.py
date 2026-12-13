"""Modem manager: compiles gnuradio/bpsk_duplex_node.grc with grcc and runs it as a subprocess.

All RF/DSP work (PlutoSDR Source/Sink, RRC, timing/carrier recovery, frame sync) lives in the GNU
Radio flowgraph.  This module only (1) validates the radio parameters, (2) builds the flowgraph
script, (3) starts/stops it, passing the node JSON values as command-line parameters.
"""
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

GRC_NAME = "bpsk_duplex_node"
AD9361_MIN_HZ, AD9361_MAX_HZ = 70e6, 6e9
AD9361_MIN_RATE_WITH_FIR = 520833


def validate_radio_config(cfg: dict):
    """Raises ValueError for parameter combinations that cannot work; returns derived values."""
    fs, rs = int(cfg["sample_rate_hz"]), int(cfg["symbol_rate_baud"])
    if fs % rs:
        raise ValueError("sample_rate_hz must be an integer multiple of symbol_rate_baud")
    sps = fs // rs
    if sps < 8:
        raise ValueError("samples/symbol = %d; need >= 8 for the timing loop" % sps)
    if fs < AD9361_MIN_RATE_WITH_FIR:
        raise ValueError("sample_rate_hz below AD9361 minimum (%d) with decimation FIR" % AD9361_MIN_RATE_WITH_FIR)
    if int(cfg["rf_bandwidth_hz"]) < 200000:
        raise ValueError("rf_bandwidth_hz below AD9361 minimum 200 kHz")
    for k in ("tx_frequency_hz", "rx_frequency_hz"):
        if not AD9361_MIN_HZ <= cfg[k] <= AD9361_MAX_HZ:
            raise ValueError("%s outside 70 MHz..6 GHz (AD9361 range; AD9363 is 325 MHz..3.8 GHz)" % k)
    if abs(cfg["tx_frequency_hz"] - cfg["rx_frequency_hz"]) < 2 * cfg["rf_bandwidth_hz"]:
        raise ValueError("TX/RX frequency spacing must be >= 2 x rf_bandwidth_hz (FDD self-interference)")
    if not 0 <= cfg["tx_attenuation_db"] <= 89.75:
        raise ValueError("tx_attenuation_db must be 0..89.75")
    if int(cfg["max_payload_bytes"]) > 200:
        raise ValueError("max_payload_bytes must be <= 200")
    max_cfo = float(cfg.get("max_cfo_hz", 40000))
    lpf_cut = 0.5 * rs * (1 + float(cfg["rrc_rolloff"])) + max_cfo + 5000
    if not 1000 <= max_cfo <= fs / 8:
        raise ValueError("max_cfo_hz must be 1 kHz .. sample_rate/8 (CFO search covers +-2*max_cfo_hz)")
    if lpf_cut + 30000 > cfg["rf_bandwidth_hz"] / 2:
        raise ValueError("rf_bandwidth_hz too narrow for max_cfo_hz (RX low-pass edge %.0f Hz)" % (lpf_cut + 30000))
    return {"sps": sps, "occupied_bw_hz": rs * (1 + float(cfg["rrc_rolloff"]))}


class Modem:
    def __init__(self, cfg: dict, project_root: str, log):
        self.cfg, self.root, self.log = cfg, project_root, log
        self.derived = validate_radio_config(cfg)
        self.grc = os.path.join(project_root, "gnuradio", GRC_NAME + ".grc")
        self.build_dir = os.path.join(project_root, "build")
        self.script = os.path.join(self.build_dir, GRC_NAME + ".py")
        self.proc = None
        self._reader = None

    # ----------------------------------------------------------- build
    def _sources(self):
        d = os.path.join(self.root, "gnuradio")
        return [self.grc] + [os.path.join(d, "epy", f) for f in os.listdir(os.path.join(d, "epy"))]

    def prepare(self):
        """Compile the .grc (only when missing or older than the .grc / embedded block sources)."""
        if os.path.exists(self.script) and \
                os.path.getmtime(self.script) >= max(os.path.getmtime(p) for p in self._sources()):
            return
        grcc = shutil.which("grcc")
        if not grcc:
            raise RuntimeError("grcc not found: install GNU Radio 3.10 (see README, section 4)")
        os.makedirs(self.build_dir, exist_ok=True)
        r = subprocess.run([grcc, "-o", self.build_dir, self.grc], capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(self.script):
            raise RuntimeError("grcc failed:\n%s%s" % (r.stdout, r.stderr))
        self.log.log("SYSTEM", "flowgraph compiled -> %s" % self.script)

    # ----------------------------------------------------------- run
    def command(self):
        c = self.cfg
        return [sys.executable, "-u", self.script,
                "--pluto-uri", str(c["pluto_uri"]),
                "--tx-freq", str(int(c["tx_frequency_hz"])),
                "--rx-freq", str(int(c["rx_frequency_hz"])),
                "--samp-rate", str(int(c["sample_rate_hz"])),
                "--symbol-rate", str(int(c["symbol_rate_baud"])),
                "--rf-bw", str(int(c["rf_bandwidth_hz"])),
                "--tx-atten", str(float(c["tx_attenuation_db"])),
                "--rx-gain", str(float(c["rx_gain_db"])),
                "--rrc-alpha", str(float(c["rrc_rolloff"])),
                "--tx-amp", str(float(c["tx_digital_amplitude"])),
                "--tx-port", str(int(c["zmq_tx_port"])),
                "--rx-port", str(int(c["zmq_rx_port"])),
                "--max-payload", str(int(c["max_payload_bytes"])),
                "--buf-size", str(int(c["pluto_buffer_samples"])),
                "--max-cfo", str(float(c.get("max_cfo_hz", 40000)))]

    def start(self):
        self.prepare()
        self.proc = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1, cwd=self.root)
        self._reader = threading.Thread(target=self._pump, name="fg-log", daemon=True)
        self._reader.start()
        self.log.log("SYSTEM", "flowgraph started pid=%d uri=%s tx=%.6fMHz rx=%.6fMHz" % (
            self.proc.pid, self.cfg["pluto_uri"], self.cfg["tx_frequency_hz"] / 1e6,
            self.cfg["rx_frequency_hz"] / 1e6))
        time.sleep(1.5)
        if self.proc.poll() is not None:
            raise RuntimeError("flowgraph exited immediately (code %s). Check the PlutoSDR URI/network; "
                               "see logs/communication.log" % self.proc.returncode)

    def _pump(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            if line:
                self.log.log("GNURADIO", line)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
