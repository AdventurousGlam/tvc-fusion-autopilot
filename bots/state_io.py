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
    level_from_row,
    load_signal_csv,
    merge_signal_rows,
    save_signal_csv,
)
from bots.accounts import parse_iso
from bots.shadow import _normalize_shadow_position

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
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path.name} nie jest obiektem JSON")
    return data


def _coin_of(pos: dict) -> str:
    raw = pos.get("coin") or pos.get("symbol") or ""
    text = str(raw).strip().upper()
    for sep in ("-", "/", "_"):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    if text.endswith("USDT"):
        text = text[:-4]
    elif text.endswith("USD"):
        text = text[:-3]
    return text


def _side_of(pos: dict) -> str:
    side = str(pos.get("side") or "long").strip().lower()
    return "short" if side == "short" else "long"


def normalize_paper_book(state: dict) -> dict:
    """Map seeded Paper Trader keys onto the names the cycle engine reads."""
    opens = []
    for raw in state.get("open_positions") or []:
        if not isinstance(raw, dict):
            continue
        pos = dict(raw)
        coin = _coin_of(pos)
        if coin:
            pos["coin"] = coin
        pos["side"] = _side_of(pos)
        sl = level_from_row(pos, "sl", "stop", "stop_loss")
        tp = level_from_row(pos, "tp", "take_profit", "tp1", tp_key="tp1")
        if sl is not None:
            pos["sl"] = sl
        if tp is not None:
            pos["tp"] = tp
        if pos.get("entry_time") in (None, "") and pos.get("opened_at"):
            pos["entry_time"] = pos.get("opened_at")
        opens.append(pos)
    state["open_positions"] = opens
    ledgers = state.get("source_ledgers")
    if isinstance(ledgers, dict):
        for led in ledgers.values():
            if not isinstance(led, dict):
                continue
            shadow_opens = []
            for raw in led.get("open_positions") or []:
                if not isinstance(raw, dict):
                    continue
                pos = dict(raw)
                coin = _coin_of(pos)
                if coin:
                    pos["coin"] = coin
                pos["side"] = _side_of(pos)
                if pos.get("entry_time") in (None, "") and pos.get("opened_at"):
                    pos["entry_time"] = pos.get("opened_at")
                _normalize_shadow_position(pos)
                shadow_opens.append(pos)
            led["open_positions"] = shadow_opens
    return state


def normalize_northstar_book(state: dict) -> dict:
    """Map seeded Northstar keys onto the names manage_bar reads."""
    opens = []
    for raw in state.get("open_positions") or []:
        if not isinstance(raw, dict):
            continue
        pos = dict(raw)
        coin = _coin_of(pos)
        if coin:
            pos["coin"] = coin
        tf = str(pos.get("tf") or pos.get("timeframe") or "").strip()
        if tf in ("1d", "D"):
            tf = "1D"
        if tf:
            pos["tf"] = tf
        pos["side"] = _side_of(pos)
        sl = level_from_row(pos, "sl", "stop", "stop_loss")
        if sl is not None:
            pos["sl"] = sl
            pos.setdefault("stop", sl)
            pos.setdefault("sl_initial", sl)
        tp1 = level_from_row(pos, "tp1", tp_key="tp1")
        tp2 = level_from_row(pos, "tp2", tp_key="tp2")
        if tp1 is not None:
            pos["tp1"] = tp1
        if tp2 is not None:
            pos["tp2"] = tp2
        size = pos.get("remaining", pos.get("size"))
        try:
            size_f = float(size) if size not in (None, "") else 1.0
        except (TypeError, ValueError):
            size_f = 1.0
        pos.setdefault("size", size_f)
        pos.setdefault("remaining", size_f)
        if pos.get("entry_time") in (None, "") and pos.get("issued_at_utc"):
            pos["entry_time"] = pos.get("issued_at_utc")
        opens.append(pos)
    state["open_positions"] = opens
    closed = []
    for raw in state.get("closed_trades") or []:
        if not isinstance(raw, dict):
            continue
        tr = dict(raw)
        coin = _coin_of(tr)
        if coin:
            tr["coin"] = coin
        if tr.get("exit_time") in (None, "") and tr.get("closed_at_utc"):
            tr["exit_time"] = tr.get("closed_at_utc")
        # Keep a parseable timestamp when the CSV used a non-ISO clock.
        if tr.get("exit_time") and parse_iso(str(tr.get("exit_time"))) is None:
            tr["exit_time"] = ""
        closed.append(tr)
    state["closed_trades"] = closed
    return state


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
    return normalize_paper_book(load_json(root / PT_STATE, pt_default))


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
    return normalize_northstar_book(state)


def save_books(paper: dict, northstar: dict, paper_rows: list[dict], root: Path | None = None) -> None:
    root = root or ROOT
    save_json(root / PT_STATE, paper)
    ns_to_save = dict(northstar)
    fields = ns_to_save.pop("_signal_fields", None)
    save_json(root / NS_STATE, ns_to_save)
    write_csv(root / PT_TRADES, paper_rows, TRADE_FIELDS)
    save_signal_csv(root / NS_SIGNALS, northstar.get("signals") or [], fields)
