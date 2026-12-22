#!/usr/bin/env python3
"""Jednorazowe zasilenie prywatnego gista stanu plikami Paper Trader / Northstar.

Nie commituje nic do repo. Wymaga GITHUB_TOKEN (GIST_PAT) i TVC_STATE_GIST_ID
albo TVC_STATE_GIST_URL. Najpierw: python3 tvc_state.py pull --state-dir DIR
potem ten skrypt kopiuje pliki do katalogu repo i python3 tvc_state.py push.

  python3 bots/seed_gist.py --paper-state state.json --paper-trades trades.csv \\
      --northstar-signals live_signals.csv
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bots.northstar_book import default_state as ns_default
from bots.state_io import NS_SIGNALS, NS_STATE, PT_STATE, PT_TRADES, save_json


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper-state")
    ap.add_argument("--paper-trades")
    ap.add_argument("--northstar-state")
    ap.add_argument("--northstar-signals")
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args()
    root = Path(a.root)
    if a.paper_state:
        data = json.loads(Path(a.paper_state).read_text(encoding="utf-8"))
        save_json(root / PT_STATE, data)
    if a.paper_trades:
        shutil.copy2(a.paper_trades, root / PT_TRADES)
    if a.northstar_state:
        data = json.loads(Path(a.northstar_state).read_text(encoding="utf-8"))
        save_json(root / NS_STATE, data)
    elif not (root / NS_STATE).is_file():
        save_json(root / NS_STATE, ns_default())
    if a.northstar_signals:
        shutil.copy2(a.northstar_signals, root / NS_SIGNALS)
    print("seed files written locally; push with tvc_state.py push")


if __name__ == "__main__":
    main()
