"""Usage: python3 tests/gui_logic_test.py

Runs the GUI logic (src/gui.py) with Qt stubbed out (no display / PySide6 needed) and drives it with the same
events the node produces: own messages on the right / others on the left in node colours, delivery ticks, live
speed + ETA while sending and receiving, cancel / resend / play / open buttons, voice recording -> encode in a
worker thread, drag & drop, the large-file question, and the arecord microphone backend."""
import os
import queue
import stat
import sys
import tempfile
import threading
import time
import types
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class Stub:
    def __init__(self, *a, **k):
        pass

    def __getattr__(self, n):
        m = MagicMock(name=n)
        object.__setattr__(self, n, m)
        return m


class _Meta(type):
    def __getattr__(cls, n):
        return MagicMock(name=n)


def mod(name):
    m = types.ModuleType(name)
    m.__getattr__ = lambda n: _Meta(n, (Stub,), {})
    return m


sys.modules["PySide6"] = mod("PySide6")
for sub in ("QtCore", "QtGui", "QtWidgets", "QtMultimedia"):
    sys.modules["PySide6." + sub] = mod("PySide6." + sub)
for _m in ("pmt", "zmq"):
    sys.modules.setdefault(_m, types.ModuleType(_m))

from src import filexfer, gui  # noqa: E402
from src.protocol import ALL, CANCELLED, DECLINED, DELIVERED, FAILED, QUEUED, SENDING  # noqa: E402
gui.SETTINGS = os.path.join(tempfile.mkdtemp(), "settings.json")     # do not touch the real ~/.config

gui.QUrl.fromLocalFile = staticmethod(lambda p: types.SimpleNamespace(toString=lambda: "file://" + p, p=p))
opened = []
gui.QDesktopServices.openUrl = staticmethod(lambda u: opened.append(u.p))
BOOK = {"NODE_A": 1, "NODE_B": 2, "NODE_C": 3, "NODE_D": 4}


class Node:
    cfg = {"node_id": "NODE_B", "role": "spoke", "hub_node_id": "NODE_A", "tx_frequency_hz": 1.3962e9,
           "rx_frequency_hz": 1.395e9, "symbol_rate_baud": 50000, "pluto_uri": "ip:x", "default_destination": "ALL",
           "max_voice_seconds": 20, "address_book": BOOK, "max_file_bytes": filexfer.MAX_FILE_BYTES}
    peers = ["NODE_A", "NODE_C", "NODE_D"]

    def __init__(self):
        self.events = queue.Queue()
        self.sent, self.cancelled, self.resent, self.deleted, self.declined = [], [], [], [], []
        self.connected = True
        self.outgoing = {}
        self.mid = 0
        self.last_voice_path = "/tmp/sent/voice_NODE_B_1.ogg"

    def _new(self, what):
        self.mid += 1
        self.outgoing[self.mid] = what
        return self.mid

    def status(self):
        return {"connected": self.connected, "tx_active": True, "rx_active": True,
                "peers": {p: {"online": p != "NODE_D", "snr_db": 15.0} for p in self.peers},
                "stats": dict({k: 0 for k in ("packets_sent", "packets_received", "acks_received", "acks_sent",
                                              "crc_errors", "retransmissions", "packets_dropped", "duplicates",
                                              "relayed", "overheard")}, last_snr_db=12.0, tx_bytes=5000, rx_bytes=900)}

    def send(self, text, dest):
        self.sent.append(("text", text, dest))
        return self._new(("text", text))

    def send_file(self, path, dest):
        self.sent.append(("file", path, dest))
        return self._new(("file", path))

    def resend(self, mid, dest):
        self.resent.append((mid, dest))
        return self._new(self.outgoing[mid])

    def cancel(self, mid):
        self.cancelled.append(mid)

    def delete(self, mid):
        self.deleted.append(mid)
        return 2

    def decline(self, src):
        self.declined.append(src)
        return True

    def estimate_seconds(self, n, dest=None):
        return n / 1500.0

    def send_voice_capture(self, raw, rate, ch, fmt, dest):
        if not raw:
            raise ValueError("the recording is only noise, no speech")
        pcm, info, problem = filexfer.prepare_voice(raw, rate, ch, fmt)
        mid = self._new(("voice", b"x", "v.ogg", 0))
        for d in self.peers:            # the link reports statuses BEFORE the GUI learns the id
            self.events.put(("status", mid, d, SENDING, "v", 0))
        self.events.put(("status", mid, "NODE_A", DELIVERED, "v", 0))
        time.sleep(0.05)
        return mid, len(pcm) / 16000.0


def pump(w, cond, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        w.poll()
        if cond():
            return True
        time.sleep(0.01)
    return False


errs = []


def check(ok, what):
    if not ok:
        errs.append(what)
        print("  FAIL:", what)


node = Node()
w = gui.ChatWindow(node)

# node colours: 4 distinct colours, own node's colour for own bubbles
cols = gui.node_colors(BOOK)
check(len({cols[n][0] for n in BOOK}) == 4, "nodes do not have 4 distinct colours")

# own text to C: right side, own colour; status ticks; failure -> resend button
w.set_dest("NODE_C")
w.input.toPlainText.return_value = "hello C"
w.send()
b = w.by_id[1]
check(b.mine and b.strong == cols["NODE_B"][0], "own message not right-aligned in own colour")
check(w.chat.bubbles[-1] is b, "own bubble not in chat")
node.events.put(("status", 1, "NODE_C", FAILED, "hello C", 0))
w.poll()
check("Not delivered" in b.info_text and "resend" in b.buttons, "failed message has no resend")
b.click("resend")
check(node.resent == [(1, "NODE_C")] and 2 in w.by_id and w.by_id[2].text == "hello C", "resend did not work")

# message from D: left side, D's colour, ALL tag
node.events.put(("rx", time.time(), "NODE_D", "hi everyone", True))
w.poll()
bd = w.chat.bubbles[-1]
check(not bd.mine and bd.strong == cols["NODE_D"][0] and bd.text == "hi everyone", "incoming not left / colour")

# group message status with node-coloured ticks
w.set_dest(ALL)
w.input.toPlainText.return_value = "to all"
w.send()
ball = w.chat.bubbles[-1]
for d, s in (("NODE_A", DELIVERED), ("NODE_C", SENDING)):
    node.events.put(("status", ball.msg_id, d, s, "", 0))
w.poll()
check(cols["NODE_A"][0] in ball.info_text and cols["NODE_C"][0] in ball.info_text, "ALL ticks not node-coloured")

# file send: large file asks first (No -> not sent, Yes -> sent), live speed + ETA, cancel, final summary
tmp = tempfile.mkdtemp()
big = os.path.join(tmp, "video.mp4")
with open(big, "wb") as f:
    f.truncate(5 * 1024 * 1024)
gui.QMessageBox = types.SimpleNamespace(question=MagicMock(return_value="NO"),
                                        StandardButton=types.SimpleNamespace(Yes="YES"))
n0 = len(node.sent)
w.send_path(big)
check(len(node.sent) == n0 and gui.QMessageBox.question.called, "large file sent without asking")
gui.QMessageBox.question.return_value = "YES"
fb = w.send_path(big)
check(fb is not None and node.sent[-1][0] == "file" and "cancel" in fb.buttons, "file not sent after Yes")
node.events.put(("progress", fb.msg_id, ALL, 1048576, 5242880, 3500.0, 1200.0))
w.poll()
check(fb.progress is not None and abs(fb.progress - 0.2) < 1e-6, "progress bar not updated")
check("20 %" in fb.info_text and "3.4 kB/s" in fb.info_text and "20:00 left" in fb.info_text,
      "speed / ETA not shown: %r" % fb.info_text)
fb.click("cancel")
check(node.cancelled == [fb.msg_id] and "cancel" not in fb.buttons, "cancel button")
small = os.path.join(tmp, "notes.txt")
with open(small, "w") as f:
    f.write("x" * 3000)
sb = w.send_path(small)
check(not gui.QMessageBox.question.call_count > 2, "small file asked")
node.events.put(("progress", sb.msg_id, ALL, 3000, 3000, 2000.0, 0.0))
for d in node.peers:
    node.events.put(("status", sb.msg_id, d, DELIVERED, "", 0))
w.poll()
check(sb.progress is None and "avg" in sb.info_text and "cancel" not in sb.buttons, "final transfer summary")

# early progress (before the bubble exists) is kept
node.events.put(("progress", 99, ALL, 10, 100, 50.0, 2.0))
w.poll()
check(99 in w.early_progress, "early progress lost")

# receiving: live progress bubble on the left in the sender's colour, then Play / Open / Folder
node.events.put(("file_progress", "NODE_C", filexfer.KIND_AUDIO, "voice_NODE_C_1.ogg", 4000, 15000, 2100.0))
w.poll()
rb = w.incoming[("NODE_C", "voice_NODE_C_1.ogg")]
check(not rb.mine and rb.strong == cols["NODE_C"][0] and rb.progress and "2.1 kB/s" in rb.info_text,
      "incoming transfer progress")
path = "/tmp/a b/100%/voice #1.ogg"
node.events.put(("file", time.time(), "NODE_C", filexfer.KIND_AUDIO, "voice_NODE_C_1.ogg", path, 15000, True, True, ""))
w.poll()
check(("NODE_C", "voice_NODE_C_1.ogg") not in w.incoming and "play" in rb.buttons and "folder" in rb.buttons,
      "received voice has no Play / Folder")
gui.HAVE_AUDIO = True
w.player = MagicMock()
rb.click("play")
check(w._last_play == path, "Play did not use the received file")
node.events.put(("file", time.time(), "NODE_A", filexfer.KIND_FILE, "doc.pdf", "/tmp/r/doc.pdf", 900, False, True, ""))
w.poll()
rf = w.chat.bubbles[-1]
rf.click("open")
check(opened and opened[-1] == "/tmp/r/doc.pdf", "Open did not open the file")
node.events.put(("file", time.time(), "NODE_A", filexfer.KIND_FILE, "bad.bin", None, 9, False, False, "CRC mismatch"))
w.poll()
check("could not be received" in w.chat.bubbles[-1].text and "CRC" in w.chat.bubbles[-1].info_text, "failed file not shown")

# voice: record -> encode in a worker thread -> own bubble with Play + statuses that arrived early
import numpy as np  # noqa: E402
raw = (np.sin(np.arange(48000 * 2) / 7) * 10000 * (np.arange(96000) % 24000 < 12000)).astype("<i2").tobytes()
w.recorder = types.SimpleNamespace(recording=True, stop=lambda: (raw, 48000, 1, "int16"))
w.finish_voice()
check(pump(w, lambda: any(b.kind == "voice" and b.mine for b in w.chat.bubbles)), "voice bubble not created")
vb = [b for b in w.chat.bubbles if b.kind == "voice" and b.mine][-1]
check(vb.dests.get("NODE_A") == DELIVERED and vb.dests.get("NODE_C") == SENDING, "early voice statuses lost")
check("play" in vb.buttons and vb.path == node.last_voice_path, "own voice has no Play what was sent")
w.recorder = types.SimpleNamespace(recording=True, stop=lambda: (b"", 48000, 1, "int16"))
w.finish_voice()
check(pump(w, lambda: any("NOT sent" in n for n in w.chat.notes)), "voice error not shown in chat")

# drag & drop a file
url = types.SimpleNamespace(toLocalFile=lambda: small)
ev = MagicMock()
ev.mimeData.return_value.urls.return_value = [url]
n0 = len(node.sent)
w.dropEvent(ev)
check(len(node.sent) == n0 + 1 and node.sent[-1][1] == small, "drag & drop did not send")

# chips: offline node greyed, selected node filled
w.set_dest("NODE_A")
w.poll()
check(w.dest_name == "NODE_A", "chip selection")

# helpers
check(gui.fmt_duration(3725) == "1:02:05" and gui.fmt_duration(65) == "1:05" and gui.fmt_duration(None) == "?",
      "duration format")
check(gui.human_rate(512) == "512 B/s" and gui.human_rate(3500) == "3.4 kB/s", "rate format")

# arecord backend against a fake `arecord` that streams a 440 Hz tone (int16, 16 kHz, mono)
d = tempfile.mkdtemp()
fake = os.path.join(d, "arecord")
with open(fake, "w") as f:
    f.write("#!%s\nimport sys, math, time, struct\n" % sys.executable +
            "out = sys.stdout.buffer\ni = 0\nwhile True:\n"
            "    out.write(b''.join(struct.pack('<h', int(12000 * math.sin(2 * math.pi * 440 * (i + k) / 16000))) "
            "for k in range(800)))\n    out.flush(); i += 800; time.sleep(0.05)\n")
os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
mics = gui.microphones("auto")
check(mics and mics[0][0].startswith("System default (arecord)"), "arecord not offered")
r = mics[0][1]()
r.start()
time.sleep(0.6)
lvl = r.level_db()
raw, rate, ch, fmt = r.stop()
print("  arecord backend: %d bytes, %d Hz %d ch %s, level %.1f dBFS" % (len(raw), rate, ch, fmt, lvl))
check(rate == 16000 and ch == 1 and fmt == "int16" and len(raw) > 8000 and -12 < lvl < -6, "arecord capture")

# ---- delete for everyone (asks first), notices per node
gui.QMessageBox.question.return_value = "NO"
w.delete(1)
check(node.deleted == [], "deleted without asking")
gui.QMessageBox.question.return_value = "YES"
w.delete(1)
b1 = w.by_id[1]
check(node.deleted == [1] and b1.deleted and "deleted" in b1.text and not b1.buttons, "delete for everyone")
node.events.put(("notice", 1, "NODE_C", "delete", DELIVERED))
w.poll()
check("removed at" in b1.notice_part and cols["NODE_C"][0] in b1.notice_part, "delete notice ticks")

# ---- receiver side: a message from C is deleted by C, a transfer is cancelled by C
ref = (1, 77, 12345)
node.events.put(("rx", time.time(), "NODE_C", "oops wrong text", False, ref))
w.poll()
rc = w.chat.bubbles[-1]
node.events.put(("control", "NODE_C", "delete", ref))
w.poll()
check(rc.deleted and "NODE_C deleted this message" in rc.text, "receiver did not see the delete")
node.events.put(("file_progress", "NODE_C", filexfer.KIND_FILE, "movie.avi", 5000, 900000, 3000.0))
w.poll()
inc = w.incoming[("NODE_C", "movie.avi")]
check("stop" in inc.buttons, "incoming transfer has no Stop button")
node.events.put(("file", time.time(), "NODE_C", filexfer.KIND_FILE, "movie.avi", None, 5000, False, False,
                 "cancelled by NODE_C", (2, 9, 1)))
w.poll()
check(inc.deleted and "cancelled" in inc.text and "partial file was removed" in inc.info_text and not inc.buttons,
      "receiver did not see the cancel")
# receiver stops an incoming transfer
node.events.put(("file_progress", "NODE_A", filexfer.KIND_AUDIO, "voice_A.ogg", 100, 9000, 800.0))
w.poll()
inc2 = w.incoming[("NODE_A", "voice_A.ogg")]
inc2.click("stop")
check(node.declined == ["NODE_A"], "Stop did not decline")
node.events.put(("file", time.time(), "NODE_A", filexfer.KIND_AUDIO, "voice_A.ogg", None, 100, False, False,
                 "you stopped this transfer", (2, 3, 4)))
w.poll()
check(inc2.deleted and "stopped" in inc2.text, "stopped transfer not shown")
# sender sees DECLINED -> resend offered
node.events.put(("status", fb.msg_id, "NODE_A", DECLINED, "", 0))
w.poll()
check("Stopped by the receiver" in fb.info_text or "⊘" in fb.info_text, "declined not shown")

# ---- theme + text size (saved), banner, unread counter, shortcuts
light_bg = rc.styleSheet.call_args[0][0] if rc.styleSheet.call_args else ""
w.toggle_theme()
check(w.theme["name"] == "day" and gui.load_settings().get("theme") == "day", "theme not toggled / saved")
w.set_zoom(1.3)
check(abs(w.zoom - 1.3) < 1e-9 and gui.load_settings().get("zoom") == 1.3, "zoom not saved")
w.set_zoom(5)
check(w.zoom == 1.6, "zoom not clamped")
w.toggle_theme()
node.connected = False
w.poll()
check("Can't hear the hub" in w.banner_text, "no connection banner")
node.connected = True
w.poll()
check(w.banner_text == "", "banner not cleared")
w.isActiveWindow = MagicMock(return_value=False)
node.events.put(("rx", time.time(), "NODE_A", "ping", False, (1, 5, 5)))
w.poll()
check(w.unread == 1, "unread counter")
w.isActiveWindow = MagicMock(return_value=True)
w.poll()
check(w.unread == 0, "unread not reset")
keys = [k for k, _ in w.shortcuts]
check(all(k in keys for k in ("Ctrl+O", "Ctrl+R", "Escape", "Ctrl+T", "F1", "Ctrl+1", "Ctrl+4")), "shortcuts: %r" % keys)
dict(w.shortcuts)["Ctrl+3"]()
check(w.dest_name == node.peers[1], "Ctrl+3 did not choose a node")
check(gui._mix("#000000", "#ffffff", 0.5) == "#808080", "colour mix")
dark = gui.node_colors(BOOK, gui.THEMES["day"])
check(all(dark[n][1] != cols[n][1] for n in BOOK), "day theme bubble colours")

# ---- long messages: shown in full (text kept whole, widget sized to its text), too long -> refused
long_text = ("This is a long message. " * 120) + "x" * 900          # long words too
n0 = len(node.sent)
w.input.toPlainText.return_value = long_text
w.send()
lb = w.chat.bubbles[-1]
check(lb.text == long_text.strip() and lb.body.plain == long_text.strip() and node.sent[-1][1] == long_text.strip(),
      "long message not kept whole")
check(lb.body.setFixedSize.called, "long message widget not sized to its text")
w.input.toPlainText.return_value = "y" * (gui.MAX_TEXT_BYTES + 1)
w.send()
check(len(node.sent) == n0 + 1 and "too long" in w.chat.notes[-1], "over-long message not refused")
check(gui.APP_NAME == "Wattever" and "Wattever" in w.title_base, "app name")
check(os.path.exists(gui.ICON_PATH) and os.path.exists(gui.LOGO_PATH), "logo / icon assets missing")
check(gui.THEMES["night"]["chat"] == "#0a2035", "Night theme is not the logo navy")

print("bubbles:", len(w.chat.bubbles), "notes:", len(w.chat.notes))
print("RESULT:", "PASS" if not errs else "FAIL")
sys.exit(1 if errs else 0)
