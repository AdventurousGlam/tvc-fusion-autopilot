#!/usr/bin/env python3
"""Wspólne księgowanie paper: sizing 1% ryzyka, opłaty, SL-first."""
from __future__ import annotations

from datetime import datetime, timezone


def iso_ms(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> int | None:
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def size_for_risk(equity: float, entry: float, sl: float, fee_side: float, risk_frac: float = 0.01,
                  max_leverage: float = 3.0) -> tuple[float, float]:
    """Zwraca (size_units, risk_usd). Opłaty obu stron wliczone w ryzyko."""
    risk_usd = equity * risk_frac
    stop = abs(entry - sl)
    per_unit = stop + fee_side * (entry + sl)
    if per_unit <= 0 or entry <= 0:
        return 0.0, risk_usd
    size = risk_usd / per_unit
    notional = size * entry
    cap = equity * max_leverage
    if notional > cap:
        size = cap / entry
    return size, risk_usd


def pnl_close(side: str, entry: float, exit_px: float, size: float, fee_side: float) -> tuple[float, float]:
    sgn = 1.0 if side == "long" else -1.0
    gross = sgn * (exit_px - entry) * size
    fees = fee_side * (entry + exit_px) * size
    return gross - fees, fees


def hit_stop(side: str, high: float, low: float, sl: float) -> bool:
    return (low <= sl) if side == "long" else (high >= sl)


def hit_target(side: str, high: float, low: float, tp: float) -> bool:
    return (high >= tp) if side == "long" else (low <= tp)


def stop_fill(side: str, open_px: float, sl: float) -> float:
    if side == "long" and open_px < sl:
        return open_px
    if side == "short" and open_px > sl:
        return open_px
    return sl


def target_fill(side: str, open_px: float, tp: float) -> float:
    if side == "long" and open_px > tp:
        return open_px
    if side == "short" and open_px < tp:
        return open_px
    return tp


def r_multiple(pnl: float, risk_usd: float) -> float | None:
    if not risk_usd:
        return None
    return round(pnl / risk_usd, 4)


def mark_equity(booked: float, positions: list[dict], marks: dict[str, float]) -> float:
    eq = booked
    for p in positions:
        mark = marks.get(p["coin"])
        if mark is None:
            mark = p.get("mark") or p["entry"]
        sgn = 1.0 if p["side"] == "long" else -1.0
        eq += sgn * (mark - p["entry"]) * p.get("remaining", p["size"])
    return eq
