"""Wattever - chat GUI (PySide6).  Friendly bubble layout in the Wattever look (neon blue / cyan on navy).

* your own messages on the RIGHT, the other nodes' messages on the LEFT, every node in its own colour;
* long messages are shown in full (the bubble grows; long words / links wrap anywhere); the input box grows to
  several lines (Shift+Enter = new line);
* files and voice messages: progress bar with LIVE speed and time left on sender and receiver;
* the sender can ✕ Cancel a transfer or 🗑 Delete a message for everyone - the receivers are told and see it;
  the receiver can ✕ Stop an incoming transfer - the sender sees "Stopped by the receiver";
* clickable node chips (destination + online state + SNR), live radio TX / RX rate, connection banner;
* Night (default) / Day themes and text size (remembered), keyboard shortcuts (F1), drag & drop files,
  unread counter, status-bar notifications, About dialog.
All radio / ARQ work runs in worker threads; the GUI only polls node.events."""
import html
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QKeySequence, QPixmap, QShortcut, QTextOption
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFrame, QGraphicsDropShadowEffect, QGridLayout,
                               QGroupBox, QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QTextBrowser, QVBoxLayout, QWidget)

try:                                   # voice messages need Qt Multimedia (or arecord); the rest works without it
    from PySide6.QtMultimedia import QAudioFormat, QAudioSource, QAudioOutput, QMediaDevices, QMediaPlayer
    HAVE_AUDIO = True
except Exception:                      # pragma: no cover
    HAVE_AUDIO = False

from . import filexfer
from .protocol import (ALL, CANCELLED, DECLINED, DELIVERED, FAILED, FINAL_STATES, MAX_TEXT_BYTES, QUEUED,
                       RETRANSMITTING, SENDING)

APP_NAME = "Wattever"
APP_TAGLINE = "BPSK radio chat · 4 nodes · ANTSDR E200"
ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")
ICON_PATH = os.path.join(ASSETS, "icon.png")
LOGO_PATH = os.path.join(ASSETS, "logo.png")

GLYPH = {QUEUED: ("…", "Waiting to be sent", "#9e9e9e"), SENDING: ("➤", "Sending", "#1e88e5"),
         RETRANSMITTING: ("⟳", "Retrying", "#fb8c00"), DELIVERED: ("✓", "Delivered", "#43a047"),
         FAILED: ("✗", "Not delivered", "#e53935"), CANCELLED: ("✕", "Cancelled", "#9e9e9e"),
         DECLINED: ("⊘", "Stopped by the receiver", "#e53935")}
# node colours taken from the Wattever logo palette: A electric blue, B cyan, C violet, D mint, ...
NODE_STRONG = ["#3b82f6", "#22d3ee", "#a78bfa", "#34d399", "#f472b6", "#fbbf24", "#60a5fa", "#2dd4bf"]
ALL_STRONG = "#7dd3fc"
LARGE_FILE_CONFIRM_S = 60              # ask before sending a file that takes longer than this
SETTINGS = os.path.join(os.path.expanduser("~"), ".config", "wattever.json")
ACCENT_A, ACCENT_B, ACCENT_C = "#2563eb", "#22d3ee", "#8b5cf6"     # logo gradient blue -> cyan, violet glow

THEMES = {
    # "Night": the logo's navy background with neon blue / cyan accents (default)
    "night": {"name": "night", "label": "Night", "window": "#06172a", "chat": "#0a2035", "text": "#e6f6ff",
              "sub": "#8fb8d8", "panel": "#0f2a46", "border": "#1c4a74", "input": "#0c2440", "button": "#12304f",
              "button_hover": "#1a4168", "mix_bg": "#0a2035", "mix": 0.70, "ink": 0.0, "banner": "#3b300d",
              "banner_text": "#ffd66b", "error": "#ff7a8a", "offline_bg": "#0f2238", "offline_fg": "#5f7f9c",
              "focus": "#22d3ee"},
    # "Day": the same colours on a light background
    "day": {"name": "day", "label": "Day", "window": "#eaf4fb", "chat": "#ffffff", "text": "#0b2540",
            "sub": "#557a99", "panel": "#ffffff", "border": "#b9d4ea", "input": "#ffffff", "button": "#ffffff",
            "button_hover": "#e3f1fb", "mix_bg": "#ffffff", "mix": 0.86, "ink": 0.35, "banner": "#fff4ce",
            "banner_text": "#5c4400", "error": "#c62828", "offline_bg": "#eef2f6", "offline_fg": "#9aa9b8",
            "focus": "#2563eb"},
}
THEMES["light"], THEMES["dark"] = THEMES["day"], THEMES["night"]     # names used by older settings files


def _mix(c1: str, c2: str, t: float) -> str:
    """t=0 -> c1, t=1 -> c2"""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def short(name):
    return name.replace("NODE_", "")


def node_strong(address_book: dict, theme=None) -> dict:
    """{node: colour} - neon on Night, darkened a little on Day so names stay readable on white."""
    ink = (theme or THEMES["night"])["ink"]
    order = sorted(address_book, key=lambda n: address_book[n])
    cols = {n: NODE_STRONG[i % len(NODE_STRONG)] for i, n in enumerate(order)}
    cols[ALL] = ALL_STRONG
    return {n: _mix(c, "#000000", ink) if ink else c for n, c in cols.items()}


def node_colors(address_book: dict, theme=None) -> dict:
    """{node: (strong, bubble background)} for a theme"""
    th = theme or THEMES["night"]
    return {n: (c, _mix(c, th["mix_bg"], th["mix"])) for n, c in node_strong(address_book, th).items()}


def human_rate(bps: float) -> str:
    return "%.0f B/s" % bps if bps < 1024 else "%.1f kB/s" % (bps / 1024.0) if bps < 1048576 else \
        "%.2f MB/s" % (bps / 1048576.0)


def fmt_duration(s) -> str:
    if s is None or s != s or s == float("inf"):
        return "?"
    s = int(round(s))
    if s >= 86400:
        return "%dd %dh" % (s // 86400, s // 3600 % 24)
    if s >= 3600:
        return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)
    return "%d:%02d" % (s // 60, s % 60)


def status_html(dests: dict, strong: dict) -> str:
    """dests {node: status}.  One destination -> '✓ Delivered'; several -> 'A✓ C⟳ D…' (node letters coloured)."""
    if len(dests) == 1:
        g, label, col = GLYPH[next(iter(dests.values()))]
        return "<span style='color:%s'>%s %s</span>" % (col, g, label)
    return "&nbsp;&nbsp;".join("<b style='color:%s'>%s</b><span style='color:%s' title='%s'>%s</span>" % (
        strong.get(d, ALL_STRONG), html.escape(short(d)), GLYPH[s][2], GLYPH[s][1], GLYPH[s][0])
        for d, s in dests.items())


def load_settings() -> dict:
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(d: dict):
    try:
        os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except OSError:
        pass


def app_stylesheet(th: dict, zoom: float) -> str:
    pt = 10 * zoom
    return """
QMainWindow, QWidget#central { background: %(window)s; }
QWidget { color: %(text)s; font-size: %(pt).1fpt; }
QToolTip { background: %(panel)s; color: %(text)s; border: 1px solid %(border)s; padding: 4px; }
QPlainTextEdit#msginput { background: %(input)s; color: %(text)s; border: 1px solid %(border)s; border-radius: 16px;
            padding: 5px 10px; font-size: %(big).1fpt; }
QPlainTextEdit#msginput:focus { border: 2px solid %(focus)s; }
QPushButton { background: %(button)s; color: %(text)s; border: 1px solid %(border)s; border-radius: 10px;
              padding: 5px 12px; }
QPushButton:hover { background: %(button_hover)s; }
QPushButton:disabled { color: %(sub)s; }
QPushButton:checked { background: %(button_hover)s; border: 2px solid %(focus)s; }
QComboBox { background: %(button)s; color: %(text)s; border: 1px solid %(border)s; border-radius: 10px; padding: 4px 10px; }
QComboBox QAbstractItemView { background: %(panel)s; color: %(text)s; selection-background-color: %(focus)s; }
QGroupBox { background: %(panel)s; border: 1px solid %(border)s; border-radius: 10px; margin-top: 14px; padding: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; color: %(sub)s; }
QPlainTextEdit { background: %(panel)s; color: %(text)s; border: 1px solid %(border)s; border-radius: 8px; }
QScrollArea { background: %(chat)s; border: 1px solid %(border)s; border-radius: 12px; }
QWidget#chatbg { background: %(chat)s; }
QStatusBar { color: %(sub)s; }
QScrollBar:vertical { background: transparent; width: 10px; }
QScrollBar::handle:vertical { background: %(border)s; border-radius: 5px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
""" % dict(th, pt=pt, big=pt * 1.1)


def _peak_db(raw: bytes, channels: int, sample_format: str) -> float:
    import numpy as np
    try:
        x = filexfer._decode_samples(raw, channels, sample_format)
        x = x[np.isfinite(x)]
        return float(20 * np.log10(np.abs(x - x.mean()).max() + 1e-9)) if len(x) else -120.0
    except Exception:
        return -120.0


class ArecordRecorder:
    """Microphone capture with ALSA `arecord` (alsa-utils, present on every Ubuntu desktop; goes through
    PulseAudio / PipeWire for device "default").  The sample format is fixed on the command line
    (16 kHz, mono, signed 16-bit little endian), so it can never be misinterpreted.

    VOICE FIX ("only hissing"): the Qt recorder assumed the format it had REQUESTED; when the audio system
    delivered another one (e.g. float instead of int16) the voice was decoded as pure noise."""
    RATE = 16000

    def __init__(self, device="default"):
        self.exe = shutil.which("arecord")
        if not self.exe:
            raise RuntimeError("arecord not found (sudo apt install alsa-utils)")
        self.device = device or "default"
        self.proc = None
        self.buf = bytearray()
        self._lock = threading.Lock()
        self.name = "arecord %s" % self.device

    def start(self):
        self.buf = bytearray()
        self.proc = subprocess.Popen([self.exe, "-q", "-D", self.device, "-f", "S16_LE", "-r", str(self.RATE),
                                      "-c", "1", "-t", "raw"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._thread = threading.Thread(target=self._pump, name="arecord", daemon=True)
        self._thread.start()
        time.sleep(0.15)
        if self.proc.poll() is not None:
            err = self.proc.stderr.read().decode(errors="replace").strip()
            self.proc = None
            raise RuntimeError("arecord could not open the microphone: %s" % (err or "unknown error"))

    def _pump(self):
        proc = self.proc
        while proc is not None:
            chunk = proc.stdout.read(1600)
            if not chunk:
                break
            with self._lock:
                self.buf.extend(chunk)

    @property
    def recording(self) -> bool:
        return self.proc is not None

    def level_db(self) -> float:
        with self._lock:
            tail = bytes(self.buf[-self.RATE // 5 * 2:])
        return _peak_db(tail, 1, "int16")

    def stop(self):
        """-> (raw bytes, sample rate, channels, sample format)"""
        if self.proc is not None:
            proc, self.proc = self.proc, None
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            self._thread.join(timeout=2)
        with self._lock:
            return bytes(self.buf), self.RATE, 1, "int16"


class QtRecorder:
    """Microphone capture with Qt Multimedia.  The format is taken from the OPENED stream
    (QAudioSource.format()), not from what was requested; filexfer.prepare_voice() additionally checks that
    the bytes really decode to audio in that format."""

    def __init__(self, device=None):
        self.dev = device if device is not None else QMediaDevices.defaultAudioInput()
        if self.dev.isNull():
            raise RuntimeError("no microphone found")
        fmt = QAudioFormat()
        fmt.setSampleRate(16000)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        if not self.dev.isFormatSupported(fmt):
            fmt = self.dev.preferredFormat()
        self.fmt = fmt
        self.io = None
        self.buf = bytearray()
        self.src = None
        self.name = self.dev.description()
        self._set_format(fmt)

    def _set_format(self, fmt):
        sf = QAudioFormat.SampleFormat
        name = {sf.Int16: "int16", sf.Float: "float32", sf.UInt8: "uint8", sf.Int32: "int32"}.get(fmt.sampleFormat())
        if name is None:
            raise RuntimeError("unsupported microphone sample format")
        self.sample_format, self.rate, self.channels = name, fmt.sampleRate(), max(1, fmt.channelCount())

    def start(self):
        self.buf = bytearray()
        self.src = QAudioSource(self.dev, self.fmt)
        self.io = self.src.start()
        if self.io is None:
            self.src = None
            raise RuntimeError("cannot open microphone %s" % self.name)
        try:
            actual = self.src.format()                  # what the audio system really delivers
            if actual.sampleRate() > 0:
                self._set_format(actual)
        except Exception:
            pass
        self.io.readyRead.connect(self._read)

    def _read(self):
        if self.io is not None:
            self.buf.extend(bytes(self.io.readAll().data()))

    @property
    def recording(self) -> bool:
        return self.src is not None

    def level_db(self) -> float:
        width = {"int16": 2, "float32": 4, "int32": 4, "uint8": 1}[self.sample_format]
        n = max(1, self.rate // 5) * self.channels * width
        return _peak_db(bytes(self.buf[-n:]), self.channels, self.sample_format)

    def stop(self):
        """-> (raw bytes, sample rate, channels, sample format)"""
        if self.src is not None:
            self._read()
            self.src.stop()
            self.src = None
            self.io = None
        return bytes(self.buf), self.rate, self.channels, self.sample_format


def microphones(prefer="auto"):
    """[(label, factory)] for the GUI microphone list; the first entry is the default."""
    out = []
    if prefer != "qt" and shutil.which("arecord"):
        out.append(("System default (arecord)", lambda: ArecordRecorder("default")))
    if HAVE_AUDIO and prefer != "arecord":
        try:
            default = QMediaDevices.defaultAudioInput()
            if not default.isNull():
                out.append(("Qt default: %s" % default.description(), lambda: QtRecorder()))
            for dev in QMediaDevices.audioInputs():
                out.append((dev.description(), lambda d=dev: QtRecorder(d)))
        except Exception:
            pass
    return out



class AutoText(QTextBrowser):
    """Message text that is ALWAYS shown in full: the widget takes exactly the size of its text (no scroll bar,
    nothing cut off).  Long words / links wrap anywhere.  Text can be selected and copied (right-click menu).
    (A word-wrapped QLabel could clip the last lines of long messages inside the bubble layout.)"""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setOpenLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.viewport().setAutoFillBackground(False)
        self.max_w = 420
        self.plain = ""

    def set_plain(self, text: str):
        self.plain = text
        self.setPlainText(text)
        self.fit()

    def fit(self, max_w=None):
        if max_w:
            self.max_w = max(60, int(max_w))
        doc = self.document()
        doc.setTextWidth(-1)
        w = max(30.0, min(float(self.max_w), float(doc.idealWidth()) + 3))
        doc.setTextWidth(w)
        h = float(doc.size().height())
        self.setFixedSize(int(math.ceil(w)) + 2, int(math.ceil(h)) + 4)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.fit()                               # measure again with the final font

    def wheelEvent(self, ev):
        ev.ignore()                              # let the chat scroll


class MessageInput(QPlainTextEdit):
    """Message box: Enter sends, Shift+Enter starts a new line; grows up to 6 lines, then scrolls."""

    def __init__(self, on_send):
        super().__init__()
        self.setObjectName("msginput")
        self.on_send = on_send
        self.setTabChangesFocus(True)
        self.textChanged.connect(self._grow)
        self._grow()

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and \
                not (ev.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.on_send()
            return
        super().keyPressEvent(ev)

    def _grow(self):
        try:
            lines = float(self.document().documentLayout().documentSize().height())
        except (TypeError, ValueError):
            lines = 1.0
        lines = max(1, min(6, int(math.ceil(lines))))
        try:
            line_h = int(self.fontMetrics().lineSpacing())
        except (TypeError, ValueError):
            line_h = 20
        self.setFixedHeight(lines * line_h + 20)


class Bubble(QFrame):
    """One chat message.  Python-side state (text, dests, progress, info_text, buttons) mirrors the widgets."""

    def __init__(self, mine: bool, who: str, ts: float, strong: str, theme: dict, zoom: float = 1.0, extra: str = ""):
        super().__init__()
        self.mine, self.strong, self.who, self.ts, self.extra = mine, strong, who, ts, extra
        self.text, self.info_text, self.progress = "", "", None
        self.status_part, self.speed_part, self.notice_part = "", "", ""
        self.dests, self.buttons, self.notices = {}, {}, {}
        self.msg_id, self.kind, self.to, self.path, self.t_start = None, "text", None, None, ts
        self.ref, self.src, self.deleted = None, None, False
        self.setObjectName("bubble")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 7, 12, 9)
        lay.setSpacing(3)
        self.head = QLabel()
        self.head.setTextFormat(Qt.TextFormat.RichText)
        self.body = AutoText()
        self.info = QLabel()
        self.info.setTextFormat(Qt.TextFormat.RichText)
        self.info.setWordWrap(True)
        self.info.hide()
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(7)
        self.bar.hide()
        self.btn_row = QHBoxLayout()
        self.btn_row.setSpacing(6)
        self.btn_row.addStretch(1)
        for w in (self.head, self.body, self.info, self.bar):
            lay.addWidget(w)
        lay.addLayout(self.btn_row)
        self.apply_theme(theme, zoom)

    def apply_theme(self, theme: dict, zoom: float = 1.0):
        self.theme, self.zoom = theme, zoom
        bg = _mix(self.strong, theme["mix_bg"], theme["mix"])
        if self.deleted:
            bg = theme["panel"]
        corner = "border-bottom-right-radius: 4px;" if self.mine else "border-bottom-left-radius: 4px;"
        self.setStyleSheet("QFrame#bubble { background: %s; border: 1px solid %s; border-radius: 16px; %s }"
                           "QLabel { background: transparent; }" % (bg, self.strong, corner))
        self.head.setText("<b style='color:%s'>%s</b>%s&nbsp;&nbsp;<span style='color:%s'>%s</span>" % (
            self.strong, html.escape(self.who), self.extra, theme["sub"], time.strftime("%H:%M", time.localtime(self.ts))))
        self.head.setToolTip(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ts)))
        self.body.setStyleSheet("QTextBrowser { background: transparent; border: none; font-size: %.1fpt; color: %s;%s }" % (
            11.5 * zoom, theme["sub"] if self.deleted else theme["text"], " font-style: italic;" if self.deleted else ""))
        f = QFont(self.body.font())
        f.setPointSizeF(11.5 * zoom)
        f.setItalic(self.deleted)
        self.body.setFont(f)
        self.body.fit()
        self.info.setStyleSheet("font-size: %.1fpt; color: %s;" % (9 * zoom, theme["sub"]))
        self.bar.setStyleSheet("QProgressBar { background: %s; border: 1px solid %s; border-radius: 3px; }"
                               "QProgressBar::chunk { background: %s; border-radius: 3px; }"
                               % (theme["panel"], self.strong, self.strong))
        for b, _ in self.buttons.values():
            self._style_button(b)

    def _style_button(self, b):
        th = self.theme
        b.setStyleSheet("QPushButton { border: 1px solid %s; border-radius: 10px; padding: 3px 11px; color: %s;"
                        " background: %s; font-size: %.1fpt; } QPushButton:hover { background: %s; color: white; }"
                        % (self.strong, self.strong, th["panel"], 9 * self.zoom, self.strong))

    def set_text(self, text: str):
        self.text = text
        self.body.set_plain(text)

    def set_max_width(self, w: int):
        self.setMaximumWidth(w)
        self.body.fit(w - 28)

    def _refresh_info(self):
        parts = [p for p in (self.status_part, self.speed_part, self.notice_part) if p]
        self.info_text = "&nbsp;&nbsp;·&nbsp;&nbsp;".join(parts)
        self.info.setText(self.info_text)
        self.info.setVisible(bool(self.info_text))

    def set_status(self, html_text: str):
        self.status_part = html_text
        self._refresh_info()

    def set_speed(self, html_text: str):
        self.speed_part = html_text
        self._refresh_info()

    def set_notice(self, html_text: str):
        self.notice_part = html_text
        self._refresh_info()

    def set_progress(self, frac):
        self.progress = frac
        if frac is None:
            self.bar.hide()
        else:
            self.bar.setValue(int(1000 * max(0.0, min(1.0, frac))))
            self.bar.show()

    def add_button(self, key: str, text: str, callback, tip: str = ""):
        if key in self.buttons:
            return self.buttons[key][0]
        b = QPushButton(text)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setToolTip(tip)
        b.clicked.connect(lambda *_: callback())
        self.btn_row.insertWidget(self.btn_row.count() - 1, b)
        self.buttons[key] = (b, callback)
        self._style_button(b)
        return b

    def remove_button(self, key: str):
        item = self.buttons.pop(key, None)
        if item is not None:
            item[0].hide()
            item[0].deleteLater()

    def clear_buttons(self):
        for k in list(self.buttons):
            self.remove_button(k)

    def mark_deleted(self, text: str):
        self.deleted = True
        self.clear_buttons()
        self.set_progress(None)
        self.speed_part = ""
        self.set_text(text)
        self.apply_theme(self.theme, self.zoom)

    def click(self, key: str):
        """(tests / keyboard) run a button's action"""
        self.buttons[key][1]()


class ChatView(QScrollArea):
    """Scrollable list of bubbles: own messages right, others left; follows new messages unless the user
    scrolled up to read older ones.  Shows a friendly hint while the chat is empty."""

    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.inner = QWidget()
        self.inner.setObjectName("chatbg")
        self.vbox = QVBoxLayout(self.inner)
        self.vbox.setContentsMargins(14, 14, 14, 14)
        self.vbox.setSpacing(9)
        self.vbox.addStretch(1)                  # keeps messages at the bottom while the chat is short
        self.empty = QLabel("👋  No messages yet.\n\nChoose who to talk to with the buttons above,\n"
                            "type below and press Enter.\nDrop a file anywhere on the window to send it.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setStyleSheet("color: #8a8f98; font-size: 12pt; padding: 40px;")
        self.vbox.addWidget(self.empty)
        self.setWidget(self.inner)
        self.bubbles, self.notes = [], []
        self._stick = True
        sb = self.verticalScrollBar()
        sb.valueChanged.connect(self._on_scroll)
        sb.rangeChanged.connect(self._on_range)

    def _on_scroll(self, value):
        try:
            self._stick = value >= self.verticalScrollBar().maximum() - 40
        except TypeError:
            pass

    def _on_range(self, lo, hi):
        if self._stick:
            self.verticalScrollBar().setValue(hi)

    def _bubble_width(self) -> int:
        try:
            return max(280, int(self.viewport().width() * 0.72))
        except (TypeError, ValueError):
            return 520

    def _first(self):
        if self.empty is not None:
            self.empty.hide()
            self.empty.deleteLater()
            self.empty = None

    def add_bubble(self, bubble: Bubble):
        self._first()
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        if bubble.mine:
            h.addStretch(1)
            h.addWidget(bubble)
        else:
            h.addWidget(bubble)
            h.addStretch(1)
        bubble.set_max_width(self._bubble_width())
        self.vbox.addWidget(row)
        self.bubbles.append(bubble)
        self._stick = True
        return bubble

    def add_note(self, text: str, color: str = "#c62828"):
        self._first()
        lab = QLabel(html.escape(text))
        lab.setTextFormat(Qt.TextFormat.RichText)
        lab.setWordWrap(True)
        lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lab.setStyleSheet("color: %s; font-size: 9pt; padding: 2px 30px;" % color)
        self.vbox.addWidget(lab)
        self.notes.append(text)
        self._stick = True

    def apply_theme(self, theme, zoom):
        for b in self.bubbles:
            b.apply_theme(theme, zoom)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        w = self._bubble_width()
        for b in self.bubbles:
            b.set_max_width(w)


def chip_style(strong, theme, online, selected, zoom=1.0):
    if selected:
        bg, fg, border = strong, "white", strong
    elif online:
        bg, fg, border = _mix(strong, theme["mix_bg"], theme["mix"]), strong, strong
    else:
        bg, fg, border = theme["offline_bg"], theme["offline_fg"], theme["border"]
    return ("QPushButton { background: %s; color: %s; border: 2px solid %s; border-radius: 15px; padding: 4px 14px;"
            " font-weight: bold; font-size: %.1fpt; } QPushButton:hover { border-color: %s; }"
            % (bg, fg, border, 10 * zoom, theme["text"]))


HELP_TEXT = """<h3>How to use Wattever</h3>
<p><b>Your messages</b> are on the right, <b>other nodes</b> on the left. Every node has its own colour.</p>
<p><b>Send to:</b> click ALL or a node at the top. ● = heard recently, ○ = not heard.</p>
<p><b>Ticks:</b> … waiting &nbsp; ➤ sending &nbsp; ⟳ retrying &nbsp; ✓ delivered &nbsp; ✗ not delivered (↻ Resend)
&nbsp; ✕ cancelled &nbsp; ⊘ stopped by the receiver</p>
<p><b>Files:</b> 📎 File or drop files onto the window. The bubble shows the progress, live speed and time left.
✕ Cancel stops it - the receivers are told and their partial file is removed.</p>
<p><b>Voice:</b> 🎤 Voice starts recording (watch the level meter), click again to send.
▶ Play what was sent lets you check your recording.</p>
<p><b>🗑 Delete</b> removes a message for everyone: the other nodes see "deleted".</p>
<p><b>Long messages</b> are shown in full; Shift+Enter starts a new line in the message box.</p>
<p><b>Keyboard:</b> Enter send · Shift+Enter new line · Ctrl+O file · Ctrl+R record / send voice · Esc discard recording ·
Ctrl+1 … Ctrl+5 choose ALL / node · Ctrl+T Night / Day theme · Ctrl+= / Ctrl+- text size · F1 this help</p>"""


class ChatWindow(QMainWindow):
    def __init__(self, node):
        super().__init__()
        self.node = node
        c = node.cfg
        self.me = c["node_id"]
        self.settings = load_settings()
        self.theme = THEMES.get(self.settings.get("theme"), THEMES["night"])
        try:
            self.zoom = max(0.8, min(1.6, float(self.settings.get("zoom", 1.0))))
        except (TypeError, ValueError):
            self.zoom = 1.0
        self.strong = node_strong(c["address_book"], self.theme)
        self.by_id = {}                  # msg_id -> own Bubble
        self.by_ref = {}                 # (src, ref) -> received Bubble (for cancel / delete notices)
        self.incoming = {}               # (src, name) -> Bubble of a transfer being received
        self.early_status = {}           # msg_id -> {dest: status} that arrived before the bubble existed
        self.early_progress = {}         # msg_id -> last progress event before the bubble existed
        self.player = None
        self._last_play = None
        self.recorder = None
        self.rec_t0 = 0.0
        self.low_since = 0.0
        self.unread = 0
        self.dest_name = c["default_destination"]
        self._rate_t, self._rate_tx, self._rate_rx = time.time(), 0, 0
        self.tx_kbps = self.rx_kbps = 0.0
        self.title_base = "%s - %s" % (APP_NAME, self.me)
        self.setWindowTitle(self.title_base)
        if os.path.exists(ICON_PATH):
            self.setWindowIcon(QIcon(ICON_PATH))
        self.resize(1040, 800)
        self.setAcceptDrops(True)
        baud = int(c["symbol_rate_baud"])
        profile = {50000: "normal", 100000: "fast", 125000: "turbo"}.get(baud, "custom")

        # ---- header in the own node's colour
        self.header = QFrame()
        self.header.setObjectName("hdr")
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(14, 10, 16, 10)
        self.logo = QLabel()
        if os.path.exists(ICON_PATH):
            self.logo.setPixmap(QPixmap(ICON_PATH).scaled(
                58, 58, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        self.logo.setToolTip(APP_NAME)
        hl.addWidget(self.logo)
        self.title = QLabel(APP_NAME)
        tf = QFont("Sans", 20)
        tf.setBold(True)
        self.title.setFont(tf)
        self.lbl_me = QLabel("You are <b>%s</b> · %s · hub %s<br><span style='font-size:8pt'>%s</span>" % (
            self.me, c["role"], c["hub_node_id"], APP_TAGLINE))
        self.lbl_radio = QLabel("%.1f / %.1f MHz · %d kBd (%s)" % (
            c["tx_frequency_hz"] / 1e6, c["rx_frequency_hz"] / 1e6, baud // 1000, profile))
        self.lbl_radio.setToolTip("TX / RX frequency and symbol rate.  Start all nodes with the same --speed.")
        left = QVBoxLayout()
        left.addWidget(self.title)
        left.addWidget(self.lbl_me)
        hl.addLayout(left, 1)
        right = QVBoxLayout()
        self.lbl_conn = QLabel()
        self.lbl_speed = QLabel("📡 TX 0.0 kbit/s · RX 0.0 kbit/s")
        self.lbl_speed.setToolTip("Live radio throughput of this node (all frames incl. ACKs and hub relays)")
        right.addWidget(self.lbl_conn)
        right.addWidget(self.lbl_speed)
        right.addWidget(self.lbl_radio)
        hl.addLayout(right)
        tools_hdr = QVBoxLayout()
        self.btn_theme = QPushButton()
        self.btn_theme.setToolTip("Light / dark theme (Ctrl+T)")
        self.btn_theme.clicked.connect(self.toggle_theme)
        zrow = QHBoxLayout()
        self.btn_zoom_out, self.btn_zoom_in = QPushButton("A−"), QPushButton("A+")
        self.btn_zoom_out.setToolTip("Smaller text (Ctrl+-)")
        self.btn_zoom_in.setToolTip("Bigger text (Ctrl+=)")
        self.btn_zoom_out.clicked.connect(lambda *_: self.set_zoom(self.zoom - 0.1))
        self.btn_zoom_in.clicked.connect(lambda *_: self.set_zoom(self.zoom + 0.1))
        zrow.addWidget(self.btn_zoom_out)
        zrow.addWidget(self.btn_zoom_in)
        self.btn_help = QPushButton("❓ Help")
        self.btn_help.setToolTip("How to use the chat, keyboard shortcuts (F1)")
        self.btn_help.clicked.connect(self.show_help)
        self.btn_about = QPushButton("ⓘ About")
        self.btn_about.clicked.connect(self.show_about)
        hrow = QHBoxLayout()
        hrow.addWidget(self.btn_help)
        hrow.addWidget(self.btn_about)
        tools_hdr.addWidget(self.btn_theme)
        tools_hdr.addLayout(zrow)
        tools_hdr.addLayout(hrow)
        hl.addLayout(tools_hdr)

        # ---- destination chips (click to choose) with online state
        chips = QHBoxLayout()
        self.lbl_sendto = QLabel("Send to:")
        chips.addWidget(self.lbl_sendto)
        self.chips = {}
        for i, name in enumerate([ALL] + node.peers):
            b = QPushButton(short(name))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda *_, n=name: self.set_dest(n))
            chips.addWidget(b)
            self.chips[name] = b
        chips.addStretch(1)
        self.lbl_txrx = QLabel()
        chips.addWidget(self.lbl_txrx)

        # ---- banner (connection problems), chat
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.hide()
        self.banner_text = ""
        self.chat = ChatView()

        # ---- input row (multi-line: Enter sends, Shift+Enter = new line)
        self.input = MessageInput(self.send)
        self.counter = QLabel()
        self.counter.hide()
        self.input.textChanged.connect(self._count)
        self.btn = QPushButton("Send ➤")
        self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn.clicked.connect(self.send)
        self.btn_file = QPushButton("📎 File")
        self.btn_file.setToolTip("Send a file, any size up to %s (Ctrl+O). You can also drop files onto the window."
                                 % filexfer.human_size(c["max_file_bytes"]))
        self.btn_file.clicked.connect(self.pick_file)
        self.btn_voice = QPushButton("🎤 Voice")
        self.btn_voice.setToolTip("Record a voice message: click to start, click again to send (Ctrl+R)")
        self.btn_voice.clicked.connect(self.toggle_voice)
        self.mics = microphones(c.get("voice_input", "auto"))
        self.mic = QComboBox()
        self.mic.setToolTip("Microphone for voice messages.  If the receiver hears only hiss, try another one "
                            "(and check the input is not muted in the system sound settings).")
        for label, _ in self.mics:
            self.mic.addItem(label)
        self.can_record = bool(self.mics)
        if not self.can_record:
            self.btn_voice.setEnabled(False)
            self.btn_voice.setToolTip("No microphone backend: install alsa-utils (arecord) or Qt Multimedia")
            self.mic.addItem("(no microphone)")
            self.mic.setEnabled(False)
        self.rec_timer = QTimer(self)
        self.rec_timer.timeout.connect(self.rec_tick)
        row = QHBoxLayout()
        row.addWidget(self.input, 1)
        side = QVBoxLayout()
        side.addWidget(self.counter)
        row.addLayout(side)
        for w in (self.btn_file, self.mic, self.btn_voice, self.btn):
            row.addWidget(w, 0, Qt.AlignmentFlag.AlignBottom)

        # ---- statistics + log (hidden until asked for)
        self.stats_box = QGroupBox("Statistics")
        grid = QGridLayout(self.stats_box)
        self.stat_lbls = {}
        items = [("Packets Sent", "packets_sent"), ("Packets Received", "packets_received"),
                 ("ACK Received", "acks_received"), ("ACK Sent", "acks_sent"),
                 ("CRC Errors", "crc_errors"), ("Retransmissions", "retransmissions"),
                 ("Packets Dropped", "packets_dropped"), ("Duplicates Ignored", "duplicates"),
                 ("Relayed (hub)", "relayed"), ("Overheard", "overheard"), ("SNR (est.)", "snr"),
                 ("Bytes TX / RX", "bytes")]
        for i, (name, key) in enumerate(items):
            grid.addWidget(QLabel(name + ":"), i // 3, (i % 3) * 2)
            v = QLabel("0")
            v.setAlignment(Qt.AlignmentFlag.AlignRight)
            grid.addWidget(v, i // 3, (i % 3) * 2 + 1)
            self.stat_lbls[key] = v
        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(800)
        self.logview.setMaximumHeight(140)
        self.logview.setFont(QFont("Monospace", 8))
        self.btn_stats = QPushButton("📊 Statistics")
        self.btn_log = QPushButton("📜 Log")
        for b, w in ((self.btn_stats, self.stats_box), (self.btn_log, self.logview)):
            b.setCheckable(True)
            b.toggled.connect(w.setVisible)
            w.hide()
        tools = QHBoxLayout()
        tools.addWidget(self.btn_stats)
        tools.addWidget(self.btn_log)
        tools.addStretch(1)
        self.hint = QLabel("Enter = send · Shift+Enter = new line · drop files onto the window · F1 = help")
        tools.addWidget(self.hint)

        root = QVBoxLayout()
        root.setContentsMargins(12, 12, 12, 6)
        root.setSpacing(8)
        root.addWidget(self.header)
        root.addLayout(chips)
        root.addWidget(self.banner)
        root.addWidget(self.chat, 1)
        root.addLayout(row)
        root.addLayout(tools)
        root.addWidget(self.stats_box)
        root.addWidget(self.logview)
        central = QWidget()
        central.setObjectName("central")
        central.setLayout(root)
        self.setCentralWidget(central)

        # ---- keyboard shortcuts
        self.shortcuts = []
        keys = [("Ctrl+O", self.pick_file), ("Ctrl+R", self.toggle_voice), ("Escape", self.discard_voice),
                ("Ctrl+T", self.toggle_theme), ("Ctrl+=", lambda: self.set_zoom(self.zoom + 0.1)),
                ("Ctrl++", lambda: self.set_zoom(self.zoom + 0.1)), ("Ctrl+-", lambda: self.set_zoom(self.zoom - 0.1)),
                ("F1", self.show_help)]
        for i, name in enumerate([ALL] + node.peers):
            keys.append(("Ctrl+%d" % (i + 1), lambda n=name: self.set_dest(n)))
        for seq, fn in keys:
            sc = QShortcut(QKeySequence(seq), self)
            sc.activated.connect(fn)
            self.shortcuts.append((seq, fn))

        self.apply_theme()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(150)
        self.set_dest(self.dest_name)
        self.input.setFocus()

    # ------------------------------------------------------------------ theme / zoom / help
    def colors(self, name):
        s = self.strong.get(name, ALL_STRONG)
        return s, _mix(s, self.theme["mix_bg"], self.theme["mix"])

    def apply_theme(self):
        th, z = self.theme, self.zoom
        self.setStyleSheet(app_stylesheet(th, z))
        self.strong = node_strong(self.node.cfg["address_book"], th)
        # Wattever header: the logo's gradient (deep blue -> electric blue -> cyan) with a cyan glow
        self.header.setStyleSheet("QFrame#hdr { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0b2a5b,"
                                  " stop:0.55 %s, stop:1 %s); border: 1px solid %s; border-radius: 14px; }"
                                  " QFrame#hdr QLabel { color: white; background: transparent; }"
                                  " QFrame#hdr QPushButton { background: rgba(6,23,42,0.35); color: white;"
                                  " border: 1px solid rgba(255,255,255,0.45); border-radius: 9px; padding: 3px 9px; }"
                                  " QFrame#hdr QPushButton:hover { background: rgba(255,255,255,0.22); }"
                                  % (ACCENT_A, _mix(ACCENT_B, "#000000", 0.15), ACCENT_B))
        try:
            glow = QGraphicsDropShadowEffect(self.header)
            glow.setBlurRadius(28)
            glow.setOffset(0, 0)
            glow.setColor(QColor(34, 211, 238, 150 if th["name"] == "night" else 90))
            self.header.setGraphicsEffect(glow)
        except Exception:
            pass
        self.counter.setStyleSheet("color: %s; font-size: %.1fpt;" % (th["sub"], 8 * z))
        self.lbl_radio.setStyleSheet("color: rgba(255,255,255,0.85); font-size: %.1fpt;" % (8.5 * z))
        self.btn_theme.setText("🌙 Night" if th["name"] == "day" else "☀ Day")
        self.hint.setStyleSheet("color: %s; font-size: %.1fpt;" % (th["sub"], 8.5 * z))
        self.banner.setStyleSheet("background: %s; color: %s; border-radius: 10px; padding: 8px 12px;"
                                  % (th["banner"], th["banner_text"]))
        for b in self.chat.bubbles:
            b.strong = self.strong.get(getattr(b, "color_key", None), b.strong)
        self.chat.apply_theme(th, z)
        self.set_dest(self.dest_name)

    def toggle_theme(self):
        self.theme = THEMES["night"] if self.theme["name"] == "day" else THEMES["day"]
        self.settings["theme"] = self.theme["name"]
        save_settings(self.settings)
        self.apply_theme()

    def set_zoom(self, z):
        self.zoom = round(max(0.8, min(1.6, z)), 2)
        self.settings["zoom"] = self.zoom
        save_settings(self.settings)
        self.apply_theme()

    def show_help(self):
        QMessageBox.information(self, "%s - help" % APP_NAME, HELP_TEXT)

    def show_about(self):
        c = self.node.cfg
        logo = "<p><img src='%s' width='380'></p>" % LOGO_PATH.replace("\\", "/") if os.path.exists(LOGO_PATH) else ""
        QMessageBox.about(self, "About %s" % APP_NAME, (
            "%s<h2>%s</h2><p>%s</p><p>Reliable text, file and voice messaging between four laptops over BPSK radio "
            "(ANTSDR E200, GNU Radio, hub / repeater topology).</p><p>This node: <b>%s</b> (%s) · TX %.1f MHz · "
            "RX %.1f MHz · %d kBd</p>") % (logo, APP_NAME, APP_TAGLINE, self.me, c["role"],
                                          c["tx_frequency_hz"] / 1e6, c["rx_frequency_hz"] / 1e6,
                                          int(c["symbol_rate_baud"]) // 1000))

    def _count(self):
        n = len(self.input.toPlainText().encode("utf-8"))
        self.counter.setVisible(n > 400)
        self.counter.setText("%d / %d" % (n, MAX_TEXT_BYTES))
        if n > MAX_TEXT_BYTES:
            self.counter.setStyleSheet("color: %s; font-weight: bold;" % self.theme["error"])

    def toast(self, text, ms=5000):
        try:
            self.statusBar().showMessage(text, ms)
        except Exception:
            pass

    # ------------------------------------------------------------------ destination
    def set_dest(self, name):
        if name != ALL and name not in self.node.peers:
            name = ALL
        self.dest_name = name
        strong, _ = self.colors(name)
        self.btn.setStyleSheet("QPushButton { background: %s; color: white; border: none; border-radius: 16px;"
                               " padding: 7px 18px; font-weight: bold; } QPushButton:hover { background: %s; }"
                               % (strong, _mix(strong, "#000000", 0.2)))
        self.input.setPlaceholderText("Write a message to %s - Enter to send, Shift+Enter for a new line" % (
            "everyone (ALL)" if name == ALL else name))
        self._update_chips(self.node.status() if hasattr(self.node, "status") else None)

    def _update_chips(self, st):
        for name, b in self.chips.items():
            strong, _ = self.colors(name)
            if name == ALL:
                online, text = True, "ALL"
            else:
                info = (st or {}).get("peers", {}).get(name, {"online": False, "snr_db": float("nan")})
                online = bool(info.get("online"))
                snr = info.get("snr_db", float("nan"))
                text = "%s %s%s" % ("●" if online else "○", short(name),
                                    "" if not online or snr != snr else "  %.0f dB" % snr)
            b.setText(text)
            b.setToolTip("%s - %s.  Click (or Ctrl+%d) to send to %s" % (
                name, "online" if online else "not heard recently", list(self.chips).index(name) + 1, name))
            b.setStyleSheet(chip_style(strong, self.theme, online, name == self.dest_name, self.zoom))

    # ------------------------------------------------------------------ sending
    def _new_bubble(self, mine, who, ts, src, extra=""):
        b = Bubble(mine, who, ts, self.strong.get(src, ALL_STRONG), self.theme, self.zoom, extra)
        b.color_key = src
        return b

    def _own_bubble(self, mid, dest, text, kind="text", path=None):
        dests = self.node.peers if dest == ALL else [dest]
        b = self._new_bubble(True, "You → %s" % dest, time.time(), self.me)
        b.msg_id, b.kind, b.to, b.path = mid, kind, dest, path
        b.dests = {d: QUEUED for d in dests}
        b.dests.update(self.early_status.pop(mid, {}))
        b.set_text(text)
        if kind == "voice" and path:
            b.add_button("play", "▶ Play what was sent", lambda: self.play(path),
                         "Hear exactly what was transmitted (if this sounds wrong, the microphone is the problem)")
        if kind in ("file", "voice"):
            b.add_button("cancel", "✕ Cancel", lambda: self.cancel(mid),
                         "Stop this transfer - the receivers are told and remove the partial file")
        b.add_button("delete", "🗑", lambda: self.delete(mid), "Delete for everyone")
        self.by_id[mid] = b
        self.chat.add_bubble(b)
        self._refresh_status(b)
        ev = self.early_progress.pop(mid, None)
        if ev:
            self._on_progress(*ev)
        return b

    def send(self):
        text = self.input.toPlainText().strip()
        if not text:
            return
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            self.note("This message is too long (%d bytes, max %d). Send it as a file instead (📎)." % (
                len(text.encode("utf-8")), MAX_TEXT_BYTES))
            return
        self.input.clear()
        try:
            mid = self.node.send(text, self.dest_name)
        except Exception as e:
            self.note("Not sent: %s" % e)
            return
        self._own_bubble(mid, self.dest_name, text)

    def pick_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Send a file to %s" % self.dest_name)
        if path:
            self.send_path(path)

    def send_path(self, path, ask=True):
        dest = self.dest_name
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.note("Cannot read %s: %s" % (path, e))
            return None
        est = self.node.estimate_seconds(size, dest)
        if ask and est > LARGE_FILE_CONFIRM_S:
            ans = QMessageBox.question(self, "Send a large file?",
                                       "%s is %s.\n\nAt the current link speed this takes about %s to %s.\n"
                                       "You can cancel it at any time.\n\nSend it?" % (
                                           os.path.basename(path), filexfer.human_size(size), fmt_duration(est), dest))
            if ans != QMessageBox.StandardButton.Yes:
                return None
        try:
            mid = self.node.send_file(path, dest)
        except Exception as e:
            self.note("File not sent: %s" % e)
            return None
        self.toast("Sending %s to %s…" % (os.path.basename(path), dest))
        return self._own_bubble(mid, dest, "📎 %s  (%s)" % (filexfer.safe_name(os.path.basename(path)),
                                                         filexfer.human_size(size)), "file", path)

    def cancel(self, mid):
        self.node.cancel(mid)
        b = self.by_id.get(mid)
        if b is not None:
            b.remove_button("cancel")
            b.set_speed("cancelled - the receivers are being told")
        self.toast("Transfer cancelled")

    def delete(self, mid, ask=True):
        b = self.by_id.get(mid)
        if b is None or b.deleted:
            return
        if ask:
            ans = QMessageBox.question(self, "Delete for everyone?",
                                       "Delete this message for everyone?\n\nNodes that already received it will "
                                       "see that it was deleted.")
            if ans != QMessageBox.StandardButton.Yes:
                return
        n = self.node.delete(mid)
        b.mark_deleted("🚫 You deleted this message")
        b.set_status("")
        b.notices = {}
        b.set_notice("telling %d node(s)…" % n if n else "nobody had received it")
        self.toast("Message deleted for everyone")

    def resend(self, mid):
        b = self.by_id.get(mid)
        if b is None:
            return
        failed = [d for d, s in b.dests.items() if s in (FAILED, CANCELLED, DECLINED)]
        b.remove_button("resend")
        for d in failed:
            try:
                new = self.node.resend(mid, d)
            except Exception as e:
                self.note("Resend failed: %s" % e)
                continue
            self._own_bubble(new, d, b.text, b.kind, b.path)

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()

    def dropEvent(self, ev):
        paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.toLocalFile()]
        for p in paths:
            if os.path.isfile(p):
                self.send_path(p)
        if paths:
            ev.acceptProposedAction()

    # ------------------------------------------------------------------ voice
    def toggle_voice(self):
        if not self.can_record:
            return
        if self.recorder is None or not self.recorder.recording:
            self.recorder = None
            try:
                _, factory = self.mics[max(0, self.mic.currentIndex())]
                self.recorder = factory()            # new recorder each time (USB headsets come and go)
                self.recorder.start()
            except Exception as e:
                self.recorder = None
                self.note("Microphone problem: %s - choose another microphone in the list." % e)
                return
            self.logview.appendPlainText("voice: recording from %s" % self.recorder.name)
            self.low_since = time.time()
            self.mic.setEnabled(False)
            self.btn_voice.setStyleSheet("QPushButton { background: #e53935; color: white; border: none;"
                                         " border-radius: 10px; padding: 5px 12px; font-weight: bold; }")
            self.rec_t0 = time.time()
            self.rec_timer.start(250)
            self.rec_tick()
            self.toast("Recording… click ⏹ (or Ctrl+R) to send, Esc to discard", 4000)
            return
        self.finish_voice()

    def discard_voice(self):
        if self.recorder is None or not self.recorder.recording:
            return
        self.rec_timer.stop()
        try:
            self.recorder.stop()
        except Exception:
            pass
        self._voice_button_idle()
        self.toast("Recording discarded")

    def _voice_button_idle(self):
        self.mic.setEnabled(self.can_record)
        self.btn_voice.setStyleSheet("")
        self.btn_voice.setText("🎤 Voice")
        self.btn_voice.setEnabled(self.can_record)
        self.btn_voice.setToolTip("Record a voice message: click to start, click again to send (Ctrl+R)")

    def rec_tick(self):
        el = time.time() - self.rec_t0
        lvl = self.recorder.level_db() if self.recorder is not None else -120.0
        bars = max(0, min(5, int((lvl + 60) / 10)))
        self.btn_voice.setText("⏹ Send  %.0fs  %s" % (el, "▮" * bars + "▯" * (5 - bars)))
        if lvl > -45:
            self.low_since = time.time()
        elif time.time() - self.low_since > 2.5:
            self.btn_voice.setToolTip("No sound from the microphone - is it muted, or is it the wrong device?")
            self.btn_voice.setText("⏹ %.0fs  NO MIC SIGNAL" % el)
        if el >= self.node.cfg["max_voice_seconds"]:
            self.finish_voice()

    def finish_voice(self):
        self.rec_timer.stop()
        if self.recorder is None or not self.recorder.recording:
            return
        raw, rate, ch, fmt = self.recorder.stop()
        self._voice_button_idle()
        dest = self.dest_name
        self.btn_voice.setText("⏳ Encoding…")
        self.btn_voice.setEnabled(False)

        def work():                              # resample + clean-up + Opus encode off the GUI thread
            try:
                mid, secs = self.node.send_voice_capture(raw, rate, ch, fmt, dest)
                self.node.events.put(("voice_queued", mid, dest, "🎤 Voice message  (%.1f s)" % secs,
                                      self.node.last_voice_path))
            except Exception as e:
                self.node.events.put(("voice_error", str(e)))
        threading.Thread(target=work, name="voice-encode", daemon=True).start()

    def play(self, path):
        if not path:
            return
        self._last_play = path
        if HAVE_AUDIO:
            try:
                if self.player is None:
                    self.player = QMediaPlayer(self)
                    self.audio_out = QAudioOutput(self)
                    self.player.setAudioOutput(self.audio_out)
                    self.player.errorOccurred.connect(
                        lambda *_: QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_play)))
                self.player.setSource(QUrl.fromLocalFile(path))
                self.player.play()
                return
            except Exception:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def open_path(self, path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def note(self, text, color=None):
        self.logview.appendPlainText(text)
        self.chat.add_note(text, color or self.theme["error"])

    # ------------------------------------------------------------------ events
    def _refresh_status(self, b):
        if b.deleted:
            return
        b.set_status(status_html(b.dests, self.strong))
        final = all(s in FINAL_STATES for s in b.dests.values())
        if final:
            b.remove_button("cancel")
            if b.progress is not None:
                b.set_progress(None)
            if any(s in (FAILED, DECLINED) for s in b.dests.values()) and b.msg_id in getattr(self.node, "outgoing", {}):
                b.add_button("resend", "↻ Resend", lambda m=b.msg_id: self.resend(m),
                             "Send again to the nodes that did not get it")
            if all(s == DELIVERED for s in b.dests.values()):
                self.toast("✓ Delivered to %s" % (b.to if b.to != ALL else "everyone"), 3000)

    def _on_progress(self, mid, dest, done, total, rate, eta):
        b = self.by_id.get(mid)
        if b is None:
            self.early_progress[mid] = (mid, dest, done, total, rate, eta)
            return
        if total <= 0 or b.deleted or b.kind == "text":
            return
        if done < total:
            b.set_progress(done / float(total))
            b.set_speed("<span style='color:%s'><b>%.0f %%</b> · %s · %s left</span>" % (
                b.strong, 100.0 * done / total, human_rate(rate), fmt_duration(eta)))
        else:
            dt = max(time.time() - b.t_start, 1e-3)
            b.set_progress(None)
            b.set_speed("%s in %s · avg %s" % (filexfer.human_size(total), fmt_duration(dt), human_rate(total / dt)))

    def _incoming_bubble(self, src, kind, name, group):
        key = (src, name)
        b = self.incoming.get(key)
        if b is None:
            b = self._new_bubble(False, src, time.time(), src, " → ALL" if group else "")
            b.kind, b.src = ("voice" if kind == filexfer.KIND_AUDIO else "file"), src
            self.incoming[key] = b
            self.chat.add_bubble(b)
            b.add_button("stop", "✕ Stop", lambda s=src: self.decline(s),
                         "Stop receiving this - %s will see that you stopped it" % src)
        return b

    def decline(self, src):
        if self.node.decline(src):
            self.toast("You stopped the transfer from %s" % src)

    def _on_file_progress(self, src, kind, name, done, total, rate):
        b = self._incoming_bubble(src, kind, name, False)
        if done >= total:
            return
        b.set_text("%s Receiving %s  (%s)" % ("🎤" if kind == filexfer.KIND_AUDIO else "📎",
                                             "a voice message" if kind == filexfer.KIND_AUDIO else name,
                                             filexfer.human_size(total)))
        b.set_progress(done / float(max(total, 1)))
        eta = (total - done) / rate if rate > 0 else None
        b.set_speed("<span style='color:%s'><b>%.0f %%</b> · %s · %s left</span>" % (
            b.strong, 100.0 * done / max(total, 1), human_rate(rate), fmt_duration(eta)))

    def _on_file(self, ts, src, kind, name, path, size, group, ok, note, ref=None):
        b = self.incoming.pop((src, name), None)
        if b is None:
            b = self._new_bubble(False, src, ts, src, " → ALL" if group else "")
            b.kind, b.src = ("voice" if kind == filexfer.KIND_AUDIO else "file"), src
            self.chat.add_bubble(b)
        b.remove_button("stop")
        b.set_progress(None)
        b.ref = ref
        if ref is not None:
            self.by_ref[(src, tuple(ref))] = b
        what = "voice message" if kind == filexfer.KIND_AUDIO else name
        if not ok:
            if note.startswith("cancelled by"):
                b.mark_deleted("✕ %s cancelled this %s" % (src, "voice message" if kind == filexfer.KIND_AUDIO else
                                                          "file (%s)" % name))
                b.set_speed("the partial file was removed")
                self.toast("%s cancelled the %s" % (src, what))
            elif note == "you stopped this transfer":
                b.mark_deleted("✕ You stopped receiving %s" % what)
                b.set_speed("%s was told" % src)
            else:
                b.set_text("✗ %s could not be received" % what)
                b.set_speed("<span style='color:%s'>%s</span>" % (self.theme["error"], html.escape(note)))
            return
        b.path = path
        dt = max(ts - b.ts, 0.0)
        b.set_speed("%s received%s" % (filexfer.human_size(size),
                                       " in %s · avg %s" % (fmt_duration(dt), human_rate(size / dt)) if dt > 0.5 else ""))
        if kind == filexfer.KIND_AUDIO:
            b.set_text("🎤 Voice message")
            b.add_button("play", "▶ Play", lambda: self.play(path))
        else:
            b.set_text("📎 %s" % name)
            b.add_button("open", "Open", lambda: self.open_path(path))
        b.add_button("folder", "📁 Folder", lambda: self.open_path(os.path.dirname(path)), path)
        self.toast("%s from %s received" % ("Voice message" if kind == filexfer.KIND_AUDIO else name, src))
        self._alert()

    def _on_control(self, src, op, ref):
        """A peer cancelled / deleted something it had sent us."""
        b = self.by_ref.get((src, tuple(ref)))
        if op == "delete":
            if b is not None:
                b.mark_deleted("🚫 %s deleted this message" % src)
            else:
                self.note("%s deleted a message" % src, self.theme["sub"])
            self.toast("%s deleted a message" % src)

    def _on_notice(self, mid, dest, op, status):
        """Delivery of our own cancel / delete notice to `dest`."""
        b = self.by_id.get(mid)
        if b is None:
            return
        b.notices[dest] = status
        word = "removed at" if op == "delete" else "cancelled at"
        b.set_notice("%s %s" % (word, "&nbsp;".join(
            "<b style='color:%s'>%s</b><span style='color:%s'>%s</span>" % (
                self.strong.get(d, ALL_STRONG), short(d), GLYPH[s][2], GLYPH[s][0]) for d, s in b.notices.items())))

    def _alert(self):
        try:
            if not self.isActiveWindow():
                self.unread += 1
                self.setWindowTitle("(%d) %s" % (self.unread, self.title_base))
                QApplication.alert(self, 0)
        except Exception:
            pass

    def _connection_banner(self, st):
        c = self.node.cfg
        text = ""
        if not st["tx_active"]:
            text = ("⚠ The radio has stopped (GNU Radio flowgraph not running). Check the E200 cable / power and "
                    "restart this program.")
        elif not st["connected"]:
            if c["role"] == "hub":
                text = "⏳ No other node heard yet. Start the other nodes; messages are kept and retried."
            else:
                text = ("⏳ Can't hear the hub (%s). Make sure %s is running and in range; messages are retried "
                        "automatically." % (c["hub_node_id"], c["hub_node_id"]))
        if text != self.banner_text:
            self.banner_text = text
            self.banner.setText(text)
            self.banner.setVisible(bool(text))

    def poll(self):
        for _ in range(300):
            try:
                ev = self.node.events.get_nowait()
            except Exception:
                break
            kind = ev[0]
            if kind == "rx":                              # ("rx", ts, src, text, group, ref)
                b = self._new_bubble(False, ev[2], ev[1], ev[2], " → ALL" if ev[4] else "")
                b.set_text(ev[3])
                b.src = ev[2]
                if len(ev) > 5 and ev[5] is not None:
                    b.ref = ev[5]
                    self.by_ref[(ev[2], tuple(ev[5]))] = b
                self.chat.add_bubble(b)
                self._alert()
            elif kind == "status":                        # ("status", msg_id, dest, status, text, ts)
                b = self.by_id.get(ev[1])
                if b is None:
                    self.early_status.setdefault(ev[1], {})[ev[2]] = ev[3]
                elif b.dests.get(ev[2]) != ev[3]:
                    b.dests[ev[2]] = ev[3]
                    self._refresh_status(b)
            elif kind == "progress":                      # ("progress", mid, dest, done, total, B/s, eta)
                self._on_progress(*ev[1:7])
            elif kind == "file_progress":                 # ("file_progress", src, kind, name, done, total, B/s)
                self._on_file_progress(*ev[1:7])
            elif kind == "file":                          # ("file", ts, src, kind, name, path, size, group, ok, note, ref)
                self._on_file(*ev[1:11])
            elif kind == "control":                       # ("control", src, "cancel"|"delete", ref)
                self._on_control(*ev[1:4])
            elif kind == "notice":                        # ("notice", msg_id, dest, "cancel"|"delete", status)
                self._on_notice(*ev[1:5])
            elif kind == "voice_queued":                  # ("voice_queued", mid, dest, label, path)
                _, mid, d, label, path = ev
                self._voice_button_idle()
                self._own_bubble(mid, d, label, "voice", path)
                self.toast("Voice message queued for %s" % d)
            elif kind == "voice_error":
                self._voice_button_idle()
                self.note("Voice message NOT sent: %s." % ev[1])
            elif kind == "log":
                self.logview.appendPlainText(ev[1])
        try:
            if self.unread and self.isActiveWindow():
                self.unread = 0
                self.setWindowTitle(self.title_base)
        except Exception:
            pass
        st = self.node.status()
        self._update_chips(st)
        self._connection_banner(st)
        self.lbl_conn.setText("● CONNECTED" if st["connected"] else "○ NO SIGNAL")
        self.lbl_txrx.setText("radio TX %s · RX %s" % ("on" if st["tx_active"] else "OFF",
                                                       "on" if st["rx_active"] else "OFF"))
        s = st["stats"]
        now = time.time()
        if now - self._rate_t >= 1.0:                     # live radio throughput, smoothed
            dt = now - self._rate_t
            tx = (s.get("tx_bytes", 0) - self._rate_tx) * 8 / dt / 1000.0
            rx = (s.get("rx_bytes", 0) - self._rate_rx) * 8 / dt / 1000.0
            self.tx_kbps = 0.5 * self.tx_kbps + 0.5 * max(tx, 0.0)
            self.rx_kbps = 0.5 * self.rx_kbps + 0.5 * max(rx, 0.0)
            self._rate_t, self._rate_tx, self._rate_rx = now, s.get("tx_bytes", 0), s.get("rx_bytes", 0)
            self.lbl_speed.setText("📡 TX %.1f kbit/s · RX %.1f kbit/s" % (self.tx_kbps, self.rx_kbps))
        if self.stats_box.isVisible():
            for k, lbl in self.stat_lbls.items():
                if k == "snr":
                    lbl.setText("n/a" if math.isnan(s["last_snr_db"]) else "%.1f dB" % s["last_snr_db"])
                elif k == "bytes":
                    lbl.setText("%s / %s" % (filexfer.human_size(s.get("tx_bytes", 0)),
                                             filexfer.human_size(s.get("rx_bytes", 0))))
                else:
                    lbl.setText(str(s.get(k, 0)))
        if not st["tx_active"]:
            for w in (self.mic, self.btn_file, self.btn_voice, self.btn, self.input):
                w.setEnabled(False)

    def closeEvent(self, ev):
        self.timer.stop()
        if self.recorder is not None and self.recorder.recording:
            try:
                self.recorder.stop()
            except Exception:
                pass
        ev.accept()


def run_gui(node):
    app = QApplication.instance() or QApplication(sys.argv[:1])
    try:
        app.setApplicationName(APP_NAME)
        app.setStyle("Fusion")                  # same look on every Linux desktop; our stylesheet on top
        if os.path.exists(ICON_PATH):
            app.setWindowIcon(QIcon(ICON_PATH))
    except Exception:
        pass
    w = ChatWindow(node)
    w.show()
    return app.exec()
