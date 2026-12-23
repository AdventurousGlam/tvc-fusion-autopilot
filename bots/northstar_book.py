#!/usr/bin/env python3
"""Northstar live paper book: 1% risk, SL, TP1 50% + BE, opposite-crossover exit."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

from bots.accounts import (
    hit_stop, hit_target, iso_ms, parse_iso, pnl_close, r_multiple,
    size_for_risk, stop_fill,
)
from bots.northstar_engine import northstar
from bots.signal_csv import (
    candle_key, find_signal, known_signal, mark_signal_closed, mark_signal_tp1,
    new_live_row,
)

FEE = 0.00055  # 0.055% per side
START = 10000.0


def default_state() -> dict:
    return {
        "start_equity": START,
        "equity": START,
        "peak_equity": START,
        "max_drawdown_pct": 0.0,
        "fees_paid": 0.0,
        "open_positions": [],
        "closed_trades": [],
        "last_cycle": None,
        "last_bar": {},
        "signals": [],
    }


def _dd(state):
    eq = float(state["equity"])
    peak = max(float(state.get("peak_equity") or eq), eq)
    state["peak_equity"] = round(peak, 2)
    dd = (peak - eq) / peak * 100 if peak else 0.0
    state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0), dd), 2)


def _close_qty(state, pos, qty, px, reason, ts_ms):
    pnl, fees = pnl_close(pos["side"], pos["entry"], px, qty, FEE)
    # entry fee already deducted at open for the filled size; pnl_close charges both sides.
    # Adjust: we deducted entry fee on full original size at open. Charge only exit fee here
    # and gross, then leave entry fee as already booked.
    # Simpler consistent model used here: entry fee booked at open; close books gross - exit fee.
    sgn = 1.0 if pos["side"] == "long" else -1.0
    gross = sgn * (px - pos["entry"]) * qty
    exit_fee = FEE * px * qty
    net = gross - exit_fee
    # If this is the first close, entry fee was already taken on remaining+qty.
    state["equity"] = round(float(state["equity"]) + net, 2)
    state["fees_paid"] = round(float(state["fees_paid"]) + exit_fee, 2)
    risk = float(pos.get("risk_usdt") or 0)
    frac = qty / pos["size"] if pos["size"] else 1
    trade = {
        "signal_id": pos["signal_id"],
        "coin": pos["coin"],
        "tf": pos.get("tf"),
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
        "sl": pos.get("sl_initial") or pos.get("sl"),
        "tp1": pos.get("tp1"),
        "tp2": pos.get("tp2"),
        "risk_usdt": risk,
    }
    state["closed_trades"].append(trade)
    _dd(state)
    return trade


def manage_bar(state, pos, bar, candle):
    """Zarządzanie od następnej świecy po wejściu. Stop sprawdzany pierwszy."""
    t, o, h, l, c, T = candle
    events = []
    side = pos["side"]
    sl = pos.get("sl")
    if sl is None:
        pos["mark"] = c
        return events, pos
    if hit_stop(side, h, l, float(sl)):
        px = stop_fill(side, o, float(sl))
        reason = "breakeven" if pos.get("tp1_done") else "SL"
        events.append(_close_qty(state, pos, pos["remaining"], px, reason, T))
        pos["remaining"] = 0
        return events, None
    tp1 = pos.get("tp1")
    if tp1 is not None and not pos.get("tp1_done") and hit_target(side, h, l, float(tp1)):
        half = pos["remaining"] * 0.5
        events.append(_close_qty(state, pos, half, float(tp1), "TP1 half", T))
        pos["remaining"] = pos["remaining"] - half
        pos["tp1_done"] = True
        pos["sl"] = pos["entry"]  # breakeven
        pos["stop"] = pos["entry"]
    # TP2 is tracked for the journal; remainder still exits on BE/stop/opposite cross.
    if bar.get("base") == (-1 if side == "long" else 1) or (
        (side == "long" and bar.get("base") == -1) or (side == "short" and bar.get("base") == 1)
    ):
        if pos["remaining"] > 0:
            events.append(_close_qty(state, pos, pos["remaining"], c, "opposite crossover", T))
            pos["remaining"] = 0
            return events, None
    if pos["remaining"] <= 1e-12:
        return events, None
    pos["mark"] = c
    return events, pos


def signal_id(coin, tf, ts_ms):
    day = datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y%m%d")
    tf_tag = "1D" if tf in ("1D", "1d") else "4H"
    return f"NS-{day}-{coin}-{tf_tag}"


def run_northstar(state: dict, market: dict, universe: list[tuple[str, str]], now_iso: str) -> dict:
    """market: {(coin, tf): candles}."""
    state = deepcopy(state) if state else default_state()
    for k, v in default_state().items():
        state.setdefault(k, v)
    last_bar = dict(state.get("last_bar") or {})
    new_signals = []
    events = []
    # Manage existing positions first on new bars, then take new entries.
    for coin, tf in universe:
        key = f"{coin}|{tf}"
        candles = market.get((coin, tf)) or []
        if len(candles) < 400:
            continue
        bars = northstar(candles, tf)
        prev_t = last_bar.get(key)
        start_i = 0
        if prev_t is not None:
            start_i = next((i for i, c in enumerate(candles) if c[0] > prev_t), len(candles))
        else:
            last_cycle_ms = parse_iso(state.get("last_cycle") or "")
            if last_cycle_ms:
                start_i = next((i for i, c in enumerate(candles) if c[5] > last_cycle_ms), len(candles))
            else:
                # First run: do not backfill historical entries; only record last bar
                # and manage already-open positions on the latest closed candle.
                start_i = max(0, len(candles) - 1)
        for i in range(start_i, len(candles)):
            candle = candles[i]
            bar = bars[i]
            # manage opens for this coin+tf
            kept = []
            for pos in state["open_positions"]:
                if pos.get("coin") != coin or pos.get("tf") != tf:
                    kept.append(pos)
                    continue
                entry_ms = parse_iso(pos["entry_time"]) or 0
                if candle[5] <= entry_ms:
                    kept.append(pos)
                    continue
                ev, still = manage_bar(state, pos, bar, candle)
                events.extend(ev)
                sig_row = find_signal(state.get("signals") or [], pos.get("signal_id"))
                if sig_row:
                    for item in ev:
                        ts = item.get("exit_time") or ""
                        if item.get("reason") == "TP1 half":
                            mark_signal_tp1(sig_row, ts, item.get("exit"))
                        elif item.get("reason"):
                            mark_signal_closed(sig_row, ts, item.get("exit"), item.get("reason"))
                if still:
                    kept.append(still)
            state["open_positions"] = kept
            if bar.get("entry") and "plan" in bar:
                plan = bar["plan"]
                sid = signal_id(coin, tf, candle[5] if candle[5] else candle[0])
                # use candle close time for ids
                sid = signal_id(coin, tf, candle[0])
                issued = iso_ms(candle[5] + 1 if candle[5] else candle[0])
                candle_open = iso_ms(candle[0])
                side = "long" if bar["entry"] == 1 else "short"
                sig = new_live_row(
                    signal_id=sid,
                    symbol=coin,
                    timeframe=tf,
                    side=side,
                    entry=plan["entry"],
                    stop_loss=plan["sl"],
                    tp1=plan["tp1"],
                    tp2=plan["tp2"],
                    issued_at_utc=issued,
                    candle_open_utc=candle_open,
                    adx=bar.get("adx"),
                    atr=bar.get("atr"),
                    sep=bar.get("sep"),
                    strong=bar.get("strong"),
                    status="open",
                )
                ckey = candle_key(sig)
                # de-dupe by automation id and by historical coin+tf+candle
                known = known_signal(state.get("signals") or [], sid, ckey)
                if not known:
                    state.setdefault("signals", []).append(sig)
                    new_signals.append(sig)
                already = any(p["coin"] == coin for p in state["open_positions"])
                if not known and not already:
                    size, risk_usd = size_for_risk(float(state["equity"]), plan["entry"], plan["sl"], FEE)
                    if size > 0:
                        entry_fee = FEE * plan["entry"] * size
                        pos = {
                            "signal_id": sid,
                            "coin": coin,
                            "tf": tf,
                            "side": sig["side"],
                            "entry": plan["entry"],
                            "sl": plan["sl"],
                            "sl_initial": plan["sl"],
                            "stop": plan["sl"],
                            "tp1": plan["tp1"],
                            "tp2": plan["tp2"],
                            "size": size,
                            "remaining": size,
                            "risk_usdt": round(risk_usd, 2),
                            "entry_fee": round(entry_fee, 4),
                            "entry_time": iso_ms(candle[5] + 1 if candle[5] else candle[0]),
                            "tp1_done": False,
                            "mark": plan["entry"],
                        }
                        state["open_positions"].append(pos)
                        state["equity"] = round(float(state["equity"]) - entry_fee, 2)
                        state["fees_paid"] = round(float(state["fees_paid"]) + entry_fee, 2)
                        events.append({"type": "open", **pos})
            last_bar[key] = candle[0]
    state["last_bar"] = last_bar
    state["last_cycle"] = now_iso
    return {"state": state, "events": events, "new_signals": new_signals}
