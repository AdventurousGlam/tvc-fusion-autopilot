#!/usr/bin/env python3
"""Lokalny odczyt/zapis stanu Paper Trader i Northstar (pliki z prywatnego gista)."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from bots.northstar_book import default_state as ns_default
from bots.paper_trader import default_state as pt_default
from bots.signal_csv import (
    LIVE_SIGNAL_FIELDS,
    hydrate_book_from_signals,
    load_signal_csv,
    merge_signal_rows,
    save_signal_csv,
)

ROOT = Path(__file__).resolve().parent.parent
PT_STATE = "paper_trader_state.json"
PT_TRADES = "paper_trader_trades.csv"
NS_STATE = "northstar_state.json"
NS_SIGNALS = "northstar_live_signals.csv"

TRADE_FIELDS = [
    "id", "source", "coin", "side", "entry_time", "entry", "stop", "tp", "size",
    "risk_usdt", "exit_time", "exit", "reason", "pnl_usdt", "pnl_r", "fees",
]
# Kept for callers that still import the short automation header.
SIGNAL_FIELDS = [
    "signal_id", "coin", "tf", "side", "entry", "sl", "tp1", "tp2", "issued_at",
    "candle_open", "strong",
]


def load_json(path: Path, default):
    if not path.is_file():
        return default()
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)


def load_paper(root: Path | None = None) -> dict:
    root = root or ROOT
    return load_json(root / PT_STATE, pt_default)


def load_northstar(root: Path | None = None) -> dict:
    root = root or ROOT
    state = load_json(root / NS_STATE, ns_default)
    sig_path = root / NS_SIGNALS
    header, csv_rows = load_signal_csv(sig_path)
    json_rows = list(state.get("signals") or [])
    if csv_rows or json_rows:
        state["signals"] = merge_signal_rows(csv_rows, json_rows)
    state["_signal_fields"] = header or list(LIVE_SIGNAL_FIELDS)
    hydrate_book_from_signals(state)
    return state


def save_books(paper: dict, northstar: dict, paper_rows: list[dict], root: Path | None = None) -> None:
    root = root or ROOT
    save_json(root / PT_STATE, paper)
    ns_to_save = dict(northstar)
    fields = ns_to_save.pop("_signal_fields", None)
    save_json(root / NS_STATE, ns_to_save)
    write_csv(root / PT_TRADES, paper_rows, TRADE_FIELDS)
    save_signal_csv(root / NS_SIGNALS, northstar.get("signals") or [], fields)
