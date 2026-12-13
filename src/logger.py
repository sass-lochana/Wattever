"""Communication log -> logs/communication.log (and optional live callback for the GUI)."""
import logging
import os
import threading
from datetime import datetime


class CommLogger:
    def __init__(self, log_dir: str, filename: str = "communication.log"):
        os.makedirs(log_dir, exist_ok=True)
        self.path = os.path.join(log_dir, filename)
        self._lock = threading.Lock()
        self._fh = open(self.path, "a", buffering=1, encoding="utf-8")
        self.listeners = []
        self.debug = logging.getLogger("wattever")
        if not self.debug.handlers:
            h = logging.StreamHandler()
            h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.debug.addHandler(h)
            self.debug.setLevel(logging.INFO)

    def log(self, direction: str, text: str):
        """direction: TX, RX, MESSAGE, ERROR, SYSTEM ..."""
        line = "%s %s %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), direction, text)
        with self._lock:
            self._fh.write(line + "\n")
        for cb in list(self.listeners):
            try:
                cb(line)
            except Exception:
                pass

    def close(self):
        with self._lock:
            try:
                self._fh.close()
            except Exception:
                pass
