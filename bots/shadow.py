#!/usr/bin/env python3
"""Paper Trader shadow ledger for Northstar signals (strategy v1.1)."""
from __future__ import annotations

from bots.accounts import (
    hit_stop, hit_target, iso_ms, parse_iso, pnl_close, r_multiple,
    size_for_risk, stop_fill, target_fill,
)
from bots.paper_trader import empty_ledger

FEE_MAJOR = 0.0006
FEE_SMALL = 0.006
MAJORS = {"BTC", "ETH"}
EXPIRY_MS = 48 * 3600 * 1000


def fee_for(coin: str) -> float:
    return FEE_MAJOR if coin in MAJORS else FEE_SMALL


def _ledger(state: dict) -> dict:
    sl = state.setdefault("source_ledgers", {})
    led = sl.get("northstar") or empty_ledger()
    for k, v in empty_ledger().items():
        led.setdefault(k, v)
    sl["northstar"] = led
    return led


def _blank(value) -> bool:
    return value is None or value == ""


def _first_present(pos: dict, *keys):
    for key in keys:
        value = pos.get(key)
        if not _blank(value):
            return value
    return None


def _as_float(value):
    if _blank(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_shadow_position(pos: dict) -> bool:
    """Map seeded stop/tp/size keys onto the names manage_shadow reads.

    Returns False when sl, remaining, or size is still missing after mapping.
    """
    sl = _first_present(pos, "sl", "stop", "stop_loss")
    stop = _first_present(pos, "stop", "sl", "stop_loss")
    if sl is not None:
        pos["sl"] = sl
    if stop is not None:
        pos["stop"] = stop
    if _blank(pos.get("sl")) and not _blank(pos.get("stop")):
        pos["sl"] = pos["stop"]
    if _blank(pos.get("stop")) and not _blank(pos.get("sl")):
        pos["stop"] = pos["sl"]

    if _blank(pos.get("tp1")):
        tp1 = _first_present(pos, "tp", "take_profit")
        if tp1 is not None:
            pos["tp1"] = tp1

    if _blank(pos.get("remaining")) and not _blank(pos.get("size")):
        pos["remaining"] = pos["size"]

    if "tp1_done" not in pos or pos.get("tp1_done") in (None, ""):
        pos["tp1_done"] = False
    if "tp2" not in pos or pos.get("tp2") == "":
        pos["tp2"] = None
    if _blank(pos.get("risk_usdt")):
        pos["risk_usdt"] = 0.0

    for key in ("sl", "stop", "tp1", "tp2", "remaining", "size", "entry", "risk_usdt"):
        num = _as_float(pos.get(key))
        if num is not None:
            pos[key] = num

    if _blank(pos.get("sl")) or _blank(pos.get("remaining")) or _blank(pos.get("size")):
        return False
    return True


def _normalize_source_ledgers(state: dict) -> None:
    ledgers = state.get("source_ledgers")
    if not isinstance(ledgers, dict):
        return
    for led in ledgers.values():
        if not isinstance(led, dict):
            continue
        for pos in led.get("open_positions") or []:
            if isinstance(pos, dict):
                _normalize_shadow_position(pos)


def ingest_signals(state: dict, signals: list[dict]) -> None:
    led = _ledger(state)
    pending = led.setdefault("pending", [])
    known = {p.get("signal_id") for p in pending}
    known |= {p.get("signal_id") for p in led.get("open_positions") or []}
    known |= {p.get("signal_id") for p in led.get("closed_trades") or []}
    ideas = state.setdefault("signals", [])
    known_ideas = {s.get("signal_id") for s in ideas}
    for sig in signals:
        sid = sig["signal_id"]
        coin = sig.get("coin") or sig.get("symbol")
        tf = sig.get("tf") or sig.get("timeframe")
        sl = sig.get("sl") if sig.get("sl") not in (None, "") else sig.get("stop_loss")
        issued = sig.get("issued_at") or sig.get("issued_at_utc")
        if sid not in known_ideas:
            ideas.append({
                "source": "northstar",
                "signal_id": sid,
                "symbol": f"{coin}-USD",
                "side": sig["side"],
                "timeframe": tf,
                "issued_at_utc": issued,
                "entry": sig["entry"],
                "stop_loss": sl,
                "tp1": sig["tp1"],
                "tp2": sig["tp2"],
                "status": "pending_fill",
            })
            led["ideas_logged"] = int(led.get("ideas_logged") or 0) + 1
        if sid in known:
            continue
        try:
            entry_f = float(sig["entry"])
            stop_f = float(sl)
        except (TypeError, ValueError):
            continue
        pending.append({
            "signal_id": sid,
            "coin": coin,
            "tf": tf,
            "side": sig["side"],
            "entry": entry_f,
            "stop": stop_f,
            "tp1": float(sig["tp1"]) if sig.get("tp1") not in (None, "") else None,
            "tp2": float(sig["tp2"]) if sig.get("tp2") not in (None, "") else None,
            "issued_at": issued,
            "issued_ms": parse_iso(issued),
        })
        known.add(sid)


def _fill_pending(led, pending, candles_by_coin, fee):
    still = []
    coin = pending["coin"]
    rows = candles_by_coin.get(coin) or []
    issued = pending.get("issued_ms") or parse_iso(pending["issued_at"]) or 0
    filled = None
    expired = False
    for c in rows:
        t, o, h, l, cl, T = c
        if T < issued:
            continue
        if T > issued + EXPIRY_MS:
            expired = True
            break
        # long fills if price trades down through entry; short fills if trades up through
        if pending["side"] == "long" and l <= pending["entry"]:
            filled = (pending["entry"], T)
            break
        if pending["side"] == "short" and h >= pending["entry"]:
            filled = (pending["entry"], T)
            break
    if filled:
        if any(p["coin"] == coin for p in led.get("open_positions") or []):
            pending["status"] = "skipped_slot"
            return None
        px, ts = filled
        size, risk = size_for_risk(float(led["equity"]), px, pending["stop"], fee)
        if size <= 0:
            return None
        entry_fee = fee * px * size
        pos = {
            "signal_id": pending["signal_id"],
            "coin": coin,
            "tf": pending.get("tf"),
            "side": pending["side"],
            "entry": px,
            "stop": pending["stop"],
            "sl": pending["stop"],
            "tp1": pending["tp1"],
            "tp2": pending["tp2"],
            "size": size,
            "remaining": size,
            "risk_usdt": round(risk, 2),
            "entry_fee": round(entry_fee, 4),
            "entry_time": iso_ms(ts),
            "tp1_done": False,
            "mark": px,
        }
        led["open_positions"].append(pos)
        led["equity"] = round(float(led["equity"]) - entry_fee, 2)
        led["fees_paid"] = round(float(led["fees_paid"]) + entry_fee, 2)
        return pos
    if expired:
        led.setdefault("closed_trades", []).append({
            "signal_id": pending["signal_id"],
            "coin": coin,
            "side": pending["side"],
            "entry": pending["entry"],
            "exit": None,
            "size": 0,
            "pnl_usdt": 0.0,
            "pnl_r": 0.0,
            "fees": 0.0,
            "exit_time": iso_ms(issued + EXPIRY_MS),
            "reason": "expired",
        })
        return None
    still.append(pending)
    return still


def _close_leg(led, pos, qty, px, reason, ts_ms, fee):
    sgn = 1.0 if pos["side"] == "long" else -1.0
    gross = sgn * (px - pos["entry"]) * qty
    exit_fee = fee * px * qty
    net = gross - exit_fee
    led["equity"] = round(float(led["equity"]) + net, 2)
    led["fees_paid"] = round(float(led["fees_paid"]) + exit_fee, 2)
    risk = float(pos.get("risk_usdt") or 0)
    frac = qty / pos["size"] if pos["size"] else 1
    trade = {
        "signal_id": pos["signal_id"],
        "coin": pos["coin"],
        "side": pos["side"],
        "entry": pos["entry"],
        "exit": px,
        "size": qty,
        "pnl_usdt": round(net, 2),
        "pnl_r": r_multiple(net, risk * frac if risk else 0),
        "fees": round(float(pos.get("entry_fee") or 0) * frac + exit_fee, 4),
        "exit_time": iso_ms(ts_ms),
        "entry_time": pos.get("entry_time"),
        "reason": reason,
        "stop": pos.get("stop"),
        "tp1": pos.get("tp1"),
        "tp2": pos.get("tp2"),
        "risk_usdt": risk,
    }
    led["closed_trades"].append(trade)
    peak = max(float(led.get("peak_equity") or led["equity"]), float(led["equity"]))
    led["peak_equity"] = round(peak, 2)
    dd = (peak - float(led["equity"])) / peak * 100 if peak else 0
    led["max_drawdown_pct"] = round(max(float(led.get("max_drawdown_pct") or 0), dd), 2)
    return trade


def manage_shadow(state: dict, candles_by_coin: dict, source_exits: dict | None = None) -> list:
    """Fill pending, then SL/TP1/TP2/source-close. SL wins ties."""
    _normalize_source_ledgers(state)
    led = _ledger(state)
    events = []
    source_exits = source_exits or {}
    kept_pending = []
    for pend in list(led.get("pending") or []):
        fee = fee_for(pend["coin"])
        result = _fill_pending(led, pend, candles_by_coin, fee)
        if isinstance(result, list):
            kept_pending.extend(result)
        elif result:
            events.append({"type": "shadow_open", **result})
    led["pending"] = kept_pending

    still = []
    for pos in list(led.get("open_positions") or []):
        if not isinstance(pos, dict) or not _normalize_shadow_position(pos):
            if isinstance(pos, dict):
                still.append(pos)
            continue
        coin = pos["coin"]
        fee = fee_for(coin)
        rows = candles_by_coin.get(coin) or []
        entry_ms = parse_iso(pos.get("entry_time") or "") or 0
        closed = False
        for c in rows:
            t, o, h, l, cl, T = c
            if T <= entry_ms:
                continue
            side = pos["side"]
            if hit_stop(side, h, l, float(pos["sl"])):
                px = stop_fill(side, o, float(pos["sl"]))
                reason = "breakeven" if pos.get("tp1_done") else "SL"
                events.append(_close_leg(led, pos, pos["remaining"], px, reason, T, fee))
                pos["remaining"] = 0
                closed = True
                break
            if pos.get("tp1") is not None and not pos.get("tp1_done") and hit_target(side, h, l, float(pos["tp1"])):
                half = pos["remaining"] * 0.5
                events.append(_close_leg(led, pos, half, float(pos["tp1"]), "TP1 half leg", T, fee))
                pos["remaining"] -= half
                pos["tp1_done"] = True
                pos["sl"] = pos["entry"]
                pos["stop"] = pos["entry"]
            if pos.get("tp1_done") and pos.get("tp2") and hit_target(side, h, l, float(pos["tp2"])):
                events.append(_close_leg(led, pos, pos["remaining"], float(pos["tp2"]), "TP2 remainder", T, fee))
                pos["remaining"] = 0
                closed = True
                break
            exit_info = source_exits.get(pos.get("signal_id"))
            if exit_info and T >= (exit_info.get("ts_ms") or 0):
                events.append(_close_leg(led, pos, pos["remaining"], float(exit_info["price"]), "source close", T, fee))
                pos["remaining"] = 0
                closed = True
                break
            pos["mark"] = cl
        remaining = pos.get("remaining", 0) or 0
        try:
            remaining_f = float(remaining)
        except (TypeError, ValueError):
            remaining_f = 0.0
        if not closed and remaining_f > 0:
            still.append(pos)
    led["open_positions"] = still
    return events
