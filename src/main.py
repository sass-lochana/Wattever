"""Wattever entry point: load config, start the node, run the PySide6 GUI (or --no-gui console chat)."""
import argparse
import os
import sys
import time

from .node import Node, load_config
from .protocol import ALL

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def parse_console_line(line: str, peers, default: str):
    """'@C hello' / '@NODE_C hello' / '@ALL hello' -> (dest, text); no prefix -> default dest."""
    line = line.strip()
    if line.startswith("@"):
        head, _, rest = line.partition(" ")
        tag = head[1:].upper()
        for cand in [ALL] + list(peers):
            if tag in (cand, cand.replace("NODE_", "")):
                return cand, rest.strip()
        raise ValueError("unknown destination %s (use @ALL or @%s)" % (head, " @".join(
            p.replace("NODE_", "") for p in peers)))
    return default, line


def run_console(node: Node):
    import threading
    print("Wattever console chat. Type a message + Enter to send to %s, or prefix '@B ', '@C ', '@ALL ' "
          "to choose the destination. '/file [@C] path' sends a file, "
          "'/voice [@C] recording.wav' sends a voice message, '/cancel N' stops and '/delete N' deletes message N for "
          "everyone. Ctrl+C to quit." % node.cfg["default_destination"])

    shown = {}

    def human(r):
        return "%.0f B" % r if r < 1024 else "%.1f kB" % (r / 1024.0)

    def fmt_eta(t):
        t = int(t)
        return "%d:%02d:%02d" % (t // 3600, t // 60 % 60, t % 60) if t >= 3600 else "%d:%02d" % (t // 60, t % 60)

    def pump():
        while node.running:
            try:
                ev = node.events.get(timeout=0.3)
            except Exception:
                continue
            if ev[0] == "rx":
                print("\n[%s] %s%s: %s" % (time.strftime("%H:%M:%S", time.localtime(ev[1])), ev[2],
                                           " -> ALL" if ev[4] else "", ev[3]))
            elif ev[0] == "status":
                print("  (msg %d -> %s: %s)" % (ev[1], ev[2], ev[3]))
            elif ev[0] in ("progress", "file_progress"):
                # ("progress", mid, dest, done, total, B/s, eta) / ("file_progress", src, kind, name, done, total, B/s)
                key = ev[1] if ev[0] == "progress" else (ev[1], ev[3])
                done, total, rate = (ev[3], ev[4], ev[5]) if ev[0] == "progress" else (ev[4], ev[5], ev[6])
                now = time.time()
                if done >= total or now - shown.get(key, 0) > 2.0:
                    shown[key] = now
                    eta = ev[6] if ev[0] == "progress" else ((total - done) / rate if rate > 0 else None)
                    print("  %s %s: %5.1f %%  %s/s%s" % (
                        "sending" if ev[0] == "progress" else "receiving from %s" % ev[1],
                        ev[2] if ev[0] == "progress" else ev[3], 100.0 * done / max(total, 1),
                        human(rate), "  %s left" % fmt_eta(eta) if eta and done < total else ""))
            elif ev[0] == "control":                 # ("control", src, "cancel"|"delete", ref)
                print("\n  (%s %s a message it had sent you)" % (ev[1], "deleted" if ev[2] == "delete" else "cancelled"))
            elif ev[0] == "notice":                  # ("notice", msg_id, dest, op, status)
                print("  (msg %d: %s notice -> %s: %s)" % (ev[1], ev[3], ev[2], ev[4]))
            elif ev[0] == "file":
                print("\n[%s] %s sent %s: %s" % (time.strftime("%H:%M:%S", time.localtime(ev[1])), ev[2],
                                                 ev[4], ev[5] if ev[8] else "FAILED (%s)" % ev[9]))
    threading.Thread(target=pump, daemon=True).start()
    try:
        for line in sys.stdin:
            if line.strip():
                try:
                    if line.startswith(("/cancel ", "/delete ")):     # /cancel 3   /delete 3  (message number)
                        cmd, _, num = line.strip().partition(" ")
                        mid = int(num)
                        if cmd == "/cancel":
                            node.cancel(mid)
                            print("  cancelling message %d (receivers are told)" % mid)
                        else:
                            print("  message %d deleted for everyone (%d notice(s))" % (mid, node.delete(mid)))
                        continue
                    if line.startswith(("/file ", "/voice ")):   # /file [@B|@ALL] path   /voice [@B] rec.wav
                        cmd, _, rest = line.strip().partition(" ")
                        rest = rest.strip()
                        dest = node.cfg["default_destination"]
                        if rest.startswith("@"):
                            dest, rest = parse_console_line(rest, node.peers, dest)
                        path = os.path.expanduser(rest.strip('"\''))
                        if cmd == "/voice":
                            mid, secs = node.send_voice_wav(path, dest)
                            print("  voice message %d (%.1f s) queued -> %s" % (mid, secs, dest))
                        else:
                            node.send_file(path, dest)
                        continue
                    dest, text = parse_console_line(line, node.peers, node.cfg["default_destination"])
                    if text:
                        node.send(text, dest)
                except Exception as e:          # bad path, bad WAV, unknown destination ...
                    print("  !", e)
    except KeyboardInterrupt:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="Wattever - BPSK radio chat node (ANTSDR E200, 4 nodes)")
    ap.add_argument("--config", required=True, help="path to config/node_a.json .. node_d.json")
    ap.add_argument("--no-gui", action="store_true", help="console mode (no PySide6)")
    ap.add_argument("--speed", choices=["normal", "fast", "turbo"],
                    help="symbol rate: normal 50 kBd (most robust), fast 100 kBd (2x), turbo 125 kBd (2.5x). "
                         "Start ALL FOUR nodes with the same setting.")
    args = ap.parse_args(argv)
    cfg = load_config(args.config, speed=args.speed)
    node = Node(cfg, ROOT)
    try:
        node.start()
    except Exception as e:
        node.log.log("ERROR", "startup failed: %s" % e)
        print("STARTUP FAILED: %s" % e, file=sys.stderr)
        node.stop()
        return 2
    try:
        if args.no_gui:
            run_console(node)
        else:
            from .gui import run_gui
            run_gui(node)
    finally:
        node.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
