#!/usr/bin/env python3
"""Wattever launcher.

    python3 run_node.py --node A|B|C|D [--speed normal|fast|turbo] [--no-gui]
    python3 run_node.py --config config/node_c.json
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from src.main import main  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--node", choices=["A", "B", "C", "D", "a", "b", "c", "d"])
    known, rest = ap.parse_known_args()
    if known.node:
        rest = ["--config", os.path.join(ROOT, "config", "node_%s.json" % known.node.lower())] + rest
    sys.exit(main(rest))
