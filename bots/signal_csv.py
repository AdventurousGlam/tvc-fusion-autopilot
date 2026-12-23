#!/usr/bin/env python3
"""Northstar live_signals.csv: keep the 47-column history schema on load/save.

The private gist file uses the long column names. Older automation rows may
use short aliases (coin, tf, sl, issued_at, candle_open, strong). Both are
accepted in memory; saves always write the long schema and never drop columns.
"""
from __future__ import annotations

import csv
from pathlib import Path

LIVE_SIGNAL_FIELDS = [
    "signal_id", "source", "symbol", "venue", "side", "timeframe", "issued_at_utc",
    "entry", "entry_rule", "stop_loss", "take_profit", "tp1", "tp2", "size_rule",
    "assumed_fee_per_side", "fee_round_trip_pct", "slippage_modelled", "status",
    "tp1_hit", "tp1_hit_at_utc", "tp1_exit_price", "part1_qty", "part1_exit_at_utc",
    "part1_exit_price", "part1_exit_reason", "part2_qty", "part2_exit_at_utc",
    "part2_exit_price", "part2_exit_reason", "qty_remaining", "closed_at_utc",
    "exit_price", "exit_reason", "pnl_pct_net", "pnl_pct_so_far", "r_multiple",
    "r_multiple_so_far", "fees_paid_pct", "gap_through_stop", "edited_at_utc",
    "version", "signal_candle_open_utc", "adx_at_signal", "atr_at_signal",
    "sep_atr_at_signal", "strong_at_signal", "initial_risk_frac",
]

# Short names written by the first Paper Trader + Northstar automation.
SHORT_ALIASES = {
    "coin": "symbol",
    "tf": "timeframe",
    "sl": "stop_loss",
    "issued_at": "issued_at_utc",
    "candle_open": "signal_candle_open_utc",
    "strong": "strong_at_signal",
}

OPEN_STATUSES = {"open", "pending", "live", "active", "pending_fill"}
CLOSED_STATUSES = {"closed", "stopped", "exited"}
PREVIEW_STATUSES = {"filtered_preview", "preview", "filtered"}

VENUE = "Hyperliquid perpetual (public candles, educational model only)"
ENTRY_RULE = (
    "Northstar model: fill at signal-candle close; management from next bar."
)
SIZE_RULE = "1% equity risk including modeled fees; half off at TP1, remainder at stop or opposite crossover."
VERSION = "paper_northstar_v1"


def _blank(value) -> bool:
    return value is None or value == ""


def _tf(value: str | None) -> str:
    raw = (value or "").strip()
    if raw in ("1D", "1d", "D"):
        return "1D"
    return raw


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _num(value):
    if _blank(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tp_from_take_profit(raw, which: str):
    """Parse tp1/tp2 from take_profit cells like 'tp1=110; tp2=120'."""
    text = str(raw or "")
    key = which.lower()
    for part in text.replace(",", ";").split(";"):
        item = part.strip()
        if not item.lower().startswith(key):
            continue
        _, _, rest = item.partition("=")
        num = _num(rest.strip())
        if num is not None:
            return num
    return None


def level_from_row(row: dict, *keys: str, tp_key: str | None = None):
    for key in keys:
        num = _num(row.get(key))
        if num is not None:
            return num
    if tp_key:
        return _tp_from_take_profit(row.get("take_profit"), tp_key)
    return None


def fieldnames_for(rows: list[dict], header: list[str] | None = None) -> list[str]:
    """Canonical 47 columns first, then any extra headers already on disk."""
    seen: list[str] = []
    for name in list(LIVE_SIGNAL_FIELDS) + list(header or []):
        if name and name not in seen and name not in SHORT_ALIASES:
            seen.append(name)
    for row in rows:
        for name in row:
            if name and name not in seen and name not in SHORT_ALIASES and not str(name).startswith("_"):
                seen.append(name)
    return seen


def normalize_row(raw: dict) -> dict:
    """Keep every original column and fill long/short aliases used by the book."""
    row = {k: ("" if v is None else v) for k, v in (raw or {}).items() if k}
    for short, long in SHORT_ALIASES.items():
        if _blank(row.get(long)) and not _blank(row.get(short)):
            row[long] = row[short]
        if _blank(row.get(short)) and not _blank(row.get(long)):
            row[short] = row[long]
    if not _blank(row.get("timeframe")):
        row["timeframe"] = _tf(str(row["timeframe"]))
        row["tf"] = row["timeframe"]
    if not _blank(row.get("tf")):
        row["tf"] = _tf(str(row["tf"]))
        if _blank(row.get("timeframe")):
            row["timeframe"] = row["tf"]
    if _blank(row.get("source")):
        row["source"] = "northstar"
    return row


def candle_key(row: dict) -> tuple[str, str, str] | None:
    coin = str(row.get("symbol") or row.get("coin") or "").strip()
    tf = _tf(str(row.get("timeframe") or row.get("tf") or ""))
    candle = str(row.get("signal_candle_open_utc") or row.get("candle_open") or "").strip()
    if not coin or not tf or not candle:
        return None
    return (coin, tf, candle)


def load_signal_csv(path: Path) -> tuple[list[str], list[dict]]:
    if not path.is_file():
        return list(LIVE_SIGNAL_FIELDS), []
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        header = list(reader.fieldnames or [])
        rows = [normalize_row(r) for r in reader]
    return fieldnames_for(rows, header), rows


def save_signal_csv(path: Path, rows: list[dict], header: list[str] | None = None) -> list[str]:
    fields = fieldnames_for(rows, header)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for raw in rows:
            row = normalize_row(raw)
            writer.writerow({k: row.get(k, "") for k in fields})
    return fields


def merge_signal_rows(csv_rows: list[dict], json_rows: list[dict]) -> list[dict]:
    """CSV history wins for existing ids; JSON-only ids are appended."""
    out: list[dict] = []
    seen: set[str] = set()
    json_by_id = {}
    for raw in json_rows or []:
        row = normalize_row(raw)
        sid = str(row.get("signal_id") or "")
        if sid:
            json_by_id[sid] = row
    for raw in csv_rows or []:
        row = normalize_row(raw)
        sid = str(row.get("signal_id") or "")
        extra = json_by_id.get(sid)
        if extra:
            # Keep historical CSV cells; fill blanks from the in-memory book.
            for k, v in extra.items():
                if k in SHORT_ALIASES:
                    continue
                if _blank(row.get(k)) and not _blank(v):
                    row[k] = v
            row = normalize_row(row)
        out.append(row)
        if sid:
            seen.add(sid)
    for sid, row in json_by_id.items():
        if sid not in seen:
            out.append(row)
            seen.add(sid)
    return out


def known_signal(signals: list[dict], sid: str, key: tuple[str, str, str] | None) -> bool:
    for row in signals or []:
        if sid and row.get("signal_id") == sid:
            return True
        if key and candle_key(row) == key:
            return True
    return False


def new_live_row(
    *,
    signal_id: str,
    symbol: str,
    timeframe: str,
    side: str,
    entry,
    stop_loss,
    tp1,
    tp2,
    issued_at_utc: str,
    candle_open_utc: str,
    adx=None,
    atr=None,
    sep=None,
    strong=None,
    status: str = "open",
) -> dict:
    entry_f = _num(entry)
    sl_f = _num(stop_loss)
    risk_frac = ""
    if entry_f and sl_f is not None and entry_f != 0:
        risk_frac = abs(entry_f - sl_f) / abs(entry_f)
    tp1_s = "" if _blank(tp1) else tp1
    tp2_s = "" if _blank(tp2) else tp2
    take_profit = ""
    if tp1_s != "" or tp2_s != "":
        take_profit = f"tp1={tp1_s}; tp2={tp2_s}"
    row = {k: "" for k in LIVE_SIGNAL_FIELDS}
    row.update({
        "signal_id": signal_id,
        "source": "northstar",
        "symbol": symbol,
        "venue": VENUE,
        "side": side,
        "timeframe": _tf(timeframe),
        "issued_at_utc": issued_at_utc,
        "entry": entry,
        "entry_rule": ENTRY_RULE,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "tp1": tp1_s,
        "tp2": tp2_s,
        "size_rule": SIZE_RULE,
        "assumed_fee_per_side": "0.055%",
        "fee_round_trip_pct": "0.11",
        "slippage_modelled": "none",
        "status": status,
        "tp1_hit": "false",
        "qty_remaining": "1" if status == "open" else "",
        "gap_through_stop": "false",
        "version": VERSION,
        "signal_candle_open_utc": candle_open_utc,
        "adx_at_signal": "" if adx is None else adx,
        "atr_at_signal": "" if atr is None else atr,
        "sep_atr_at_signal": "" if sep is None else sep,
        "strong_at_signal": "" if strong is None else str(bool(strong)).lower(),
        "initial_risk_frac": risk_frac,
    })
    return normalize_row(row)


def find_signal(signals: list[dict], signal_id: str) -> dict | None:
    for row in signals or []:
        if row.get("signal_id") == signal_id:
            return row
    return None


def mark_signal_tp1(row: dict, ts: str, price) -> None:
    row["tp1_hit"] = "true"
    row["tp1_hit_at_utc"] = ts
    row["tp1_exit_price"] = price
    row["part1_qty"] = row.get("part1_qty") or "0.5"
    row["part1_exit_at_utc"] = ts
    row["part1_exit_price"] = price
    row["part1_exit_reason"] = "tp1"
    row["qty_remaining"] = "0.5"
    row["status"] = "open"


def mark_signal_closed(row: dict, ts: str, price, reason: str) -> None:
    row["status"] = "closed"
    row["closed_at_utc"] = ts
    row["exit_price"] = price
    row["exit_reason"] = reason
    row["qty_remaining"] = "0"
    if _blank(row.get("part2_exit_at_utc")):
        row["part2_qty"] = row.get("qty_remaining") or row.get("part2_qty") or ""
        row["part2_exit_at_utc"] = ts
        row["part2_exit_price"] = price
        row["part2_exit_reason"] = reason


def _status(row: dict) -> str:
    return str(row.get("status") or "").strip().lower()


def hydrate_book_from_signals(state: dict) -> dict:
    """If the JSON book is empty, rebuild open/closed tracking from CSV rows."""
    signals = [normalize_row(s) for s in (state.get("signals") or [])]
    state["signals"] = signals
    opens = list(state.get("open_positions") or [])
    closed = list(state.get("closed_trades") or [])
    open_ids = {p.get("signal_id") for p in opens}
    closed_ids = {t.get("signal_id") for t in closed}

    if not opens:
        for row in signals:
            if _status(row) not in OPEN_STATUSES:
                continue
            entry = _num(row.get("entry"))
            sl = level_from_row(row, "stop_loss", "sl", "stop")
            if entry is None or sl is None:
                continue
            qty = _num(row.get("qty_remaining"))
            size = qty if qty and qty > 0 else 1.0
            pos = {
                "signal_id": row.get("signal_id"),
                "coin": row.get("symbol") or row.get("coin"),
                "tf": _tf(str(row.get("timeframe") or row.get("tf") or "")),
                "side": str(row.get("side") or "long").lower(),
                "entry": entry,
                "sl": sl,
                "sl_initial": sl,
                "stop": sl,
                "tp1": level_from_row(row, "tp1", tp_key="tp1"),
                "tp2": level_from_row(row, "tp2", tp_key="tp2"),
                "size": size,
                "remaining": size,
                "risk_usdt": 0.0,
                "entry_fee": 0.0,
                "entry_time": row.get("issued_at_utc") or row.get("issued_at"),
                "tp1_done": _truthy(row.get("tp1_hit")),
                "mark": entry,
            }
            opens.append(pos)
            open_ids.add(pos["signal_id"])
        state["open_positions"] = opens

    if not closed:
        for row in signals:
            if _status(row) not in CLOSED_STATUSES:
                continue
            sid = row.get("signal_id")
            if sid in closed_ids or sid in open_ids:
                continue
            closed.append({
                "signal_id": sid,
                "coin": row.get("symbol") or row.get("coin"),
                "tf": _tf(str(row.get("timeframe") or row.get("tf") or "")),
                "side": str(row.get("side") or "long").lower(),
                "entry": _num(row.get("entry")),
                "exit": _num(row.get("exit_price")),
                "size": _num(row.get("part1_qty")) or 1.0,
                "pnl_usdt": _num(row.get("pnl_usdt")),
                "pnl_r": _num(row.get("r_multiple")),
                "fees": _num(row.get("fees_paid_pct")),
                "exit_time": row.get("closed_at_utc"),
                "entry_time": row.get("issued_at_utc") or row.get("issued_at"),
                "reason": row.get("exit_reason") or "closed",
                "sl": level_from_row(row, "stop_loss", "sl", "stop"),
                "tp1": level_from_row(row, "tp1", tp_key="tp1"),
                "tp2": level_from_row(row, "tp2", tp_key="tp2"),
                "risk_usdt": 0.0,
            })
            closed_ids.add(sid)
        state["closed_trades"] = closed
    return state
