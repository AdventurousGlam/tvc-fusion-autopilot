#!/usr/bin/env python3
"""Paper Trader v1.0 — mechaniczne reguły z strategy.md. Świece Kraken, bez kluczy."""
from __future__ import annotations

from copy import deepcopy

from bots.accounts import (
    hit_stop, hit_target, iso_ms, parse_iso, pnl_close, r_multiple,
    size_for_risk, stop_fill, target_fill,
)

FEE = 0.0006
START = 10000.0
COINS = ("BTC", "ETH")
PAIRS = {"BTC": "BTC/USDT", "ETH": "ETH/USDT"}


def ema(closes, n):
    k = 2 / (n + 1)
    e = [closes[0]]
    for x in closes[1:]:
        e.append(x * k + e[-1] * (1 - k))
    return e


def rsi(closes, n=14):
    g = l = 0.0
    out = [None] * len(closes)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        u, v = max(d, 0.0), max(-d, 0.0)
        if i <= n:
            g += u / n
            l += v / n
        else:
            g = (g * (n - 1) + u) / n
            l = (l * (n - 1) + v) / n
        if i >= n:
            out[i] = 100 - 100 / (1 + g / l) if l else 100.0
    return out


def atr(candles, n=14):
    trs = [candles[0][2] - candles[0][3]]
    for i in range(1, len(candles)):
        h, l, pc = candles[i][2], candles[i][3], candles[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = [None] * len(candles)
    if len(trs) < n:
        return out
    val = sum(trs[:n]) / n
    out[n - 1] = val
    for i in range(n, len(trs)):
        val = (val * (n - 1) + trs[i]) / n
        out[i] = val
    return out


def regime_at(daily, asof_ms: int) -> str:
    closed = [c for c in daily if c[5] <= asof_ms]
    if len(closed) < 50:
        return "none"
    closes = [c[4] for c in closed]
    e20, e50 = ema(closes, 20)[-1], ema(closes, 50)[-1]
    last = closes[-1]
    if last > e50 and e20 > e50:
        return "long"
    if last < e50 and e20 < e50:
        return "short"
    return "none"


def default_state() -> dict:
    return {
        "strategy_version": "1.0",
        "start_date": "2026-11-10",
        "start_equity": START,
        "equity": START,
        "cash": START,
        "peak_equity": START,
        "max_drawdown_pct": 0.0,
        "fees_paid": 0.0,
        "open_positions": [],
        "closed_trades": [],
        "equity_history": [],
        "benchmark": {},
        "last_cycle": None,
        "last_4h_open": {},
        "source_ledgers": {
            "northstar": empty_ledger(),
            "bills": empty_ledger(),
            "own": {"note": "main account above"},
        },
        "signals": [],
        "unrealized_gross_usdt": 0.0,
    }


def empty_ledger() -> dict:
    return {
        "start_equity": START,
        "equity": START,
        "peak_equity": START,
        "max_drawdown_pct": 0.0,
        "fees_paid": 0.0,
        "open_positions": [],
        "closed_trades": [],
        "pending": [],
        "ideas_logged": 0,
        "unrealized_gross_usdt": 0.0,
        "equity_mtm_gross": START,
    }


def _open_risk(positions) -> float:
    return sum(float(p.get("risk_usdt") or 0) for p in positions)


def _coin_open(positions, coin) -> bool:
    return any(p.get("coin") == coin for p in positions)


def _update_dd(state):
    eq = float(state["equity"])
    peak = max(float(state.get("peak_equity") or eq), eq)
    state["peak_equity"] = round(peak, 2)
    dd = (peak - eq) / peak * 100 if peak else 0.0
    state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0), dd), 2)


def _close_own(state, pos, exit_px, reason, ts_ms, fee_already_entry=True):
    pnl, fees = pnl_close(pos["side"], pos["entry"], exit_px, pos["size"], FEE)
    # entry fee already booked at open; pnl_close includes both sides — subtract entry again? 
    # We book entry fee at open against equity, so close should only charge exit fee
    # and add gross. Simpler: charge both at close and do not charge at open.
    # Keep books consistent: fees at open AND close, equity moves by net at close
    # including both fees (entry fee reversed from the open deduction).
    entry_fee = float(pos.get("fees") or 0)
    if fee_already_entry:
        # equity was reduced by entry fee at open; add it back then apply full net
        state["equity"] = float(state["equity"]) + entry_fee
        state["fees_paid"] = float(state["fees_paid"]) - entry_fee
    state["equity"] = round(float(state["equity"]) + pnl, 2)
    state["cash"] = state["equity"]
    state["fees_paid"] = round(float(state["fees_paid"]) + fees, 2)
    risk = float(pos.get("risk_usdt") or 0)
    trade = {
        "signal_id": pos["signal_id"],
        "coin": pos["coin"],
        "side": pos["side"],
        "entry": pos["entry"],
        "exit": exit_px,
        "size": pos["size"],
        "pnl_usdt": round(pnl, 2),
        "pnl_r": r_multiple(pnl, risk),
        "fees": round(fees, 2),
        "exit_time": iso_ms(ts_ms),
        "entry_time": pos.get("entry_time"),
        "reason": reason,
        "sl": pos.get("sl"),
        "tp": pos.get("tp"),
        "risk_usdt": risk,
    }
    state["closed_trades"].append(trade)
    state["open_positions"] = [p for p in state["open_positions"] if p["signal_id"] != pos["signal_id"]]
    _update_dd(state)
    return trade


def manage_own_candle(state, coin, candle, daily):
    """SL/TP/time/regime na jednej zamkniętej świecy 4h. SL wygrywa remis."""
    t, o, h, l, c, T = candle
    still = []
    closed = []
    for pos in list(state["open_positions"]):
        if pos.get("coin") != coin:
            still.append(pos)
            continue
        entry_ms = parse_iso(pos.get("entry_time") or "") or 0
        # Wejście = close świecy sygnału; zarządzanie od następnej świecy (T > entry).
        if T <= entry_ms:
            still.append(pos)
            continue
        side = pos["side"]
        if pos.get("sl") is None or pos.get("tp") is None:
            still.append(pos)
            continue
        sl, tp = float(pos["sl"]), float(pos["tp"])
        if hit_stop(side, h, l, sl):
            closed.append(_close_own(state, pos, stop_fill(side, o, sl), "SL", T))
            continue
        if hit_target(side, h, l, tp):
            closed.append(_close_own(state, pos, target_fill(side, o, tp), "TP 2R", T))
            continue
        time_stop = parse_iso(pos.get("time_stop") or "")
        if time_stop and T >= time_stop:
            closed.append(_close_own(state, pos, c, "time stop", T))
            continue
        # Regime flip against the position closes at the 1D close.
        flipped = False
        for d in daily:
            if d[5] == T or (t < d[5] <= T):
                reg = regime_at(daily, d[5])
                if (side == "long" and reg == "short") or (side == "short" and reg == "long"):
                    closed.append(_close_own(state, pos, d[4], "regime flip", d[5]))
                    flipped = True
                    break
        if not flipped:
            pos["mark"] = c
            still.append(pos)
    state["open_positions"] = still
    return closed


def maybe_enter(state, coin, candles_4h, daily, i):
    if i < 21:
        return None
    candle = candles_4h[i]
    t, o, h, l, c, T = candle
    closes = [x[4] for x in candles_4h[: i + 1]]
    e20 = ema(closes, 20)
    rs = rsi(closes, 14)
    at = atr(candles_4h[: i + 1], 14)
    if e20[i] is None or e20[i - 1] is None or rs[i] is None or at[i] is None:
        return None
    prev_c, prev_e = closes[i - 1], e20[i - 1]
    long_sig = prev_c <= prev_e and c > e20[i] and rs[i] > 50
    short_sig = prev_c >= prev_e and c < e20[i] and rs[i] < 50
    if not (long_sig or short_sig):
        return None
    reg = regime_at(daily, T)
    side = "long" if long_sig else "short"
    if (side == "long" and reg != "long") or (side == "short" and reg != "short"):
        return {"skipped": True, "reason": f"regime {reg}", "coin": coin, "side": side, "ts": iso_ms(T)}
    if _coin_open(state["open_positions"], coin):
        return {"skipped": True, "reason": "position already open", "coin": coin, "ts": iso_ms(T)}
    if _open_risk(state["open_positions"]) >= 0.02 * float(state["equity"]) - 1e-9:
        return {"skipped": True, "reason": "max open risk 2%", "coin": coin, "ts": iso_ms(T)}
    sl = c - 1.5 * at[i] if side == "long" else c + 1.5 * at[i]
    risk_dist = abs(c - sl)
    tp = c + 2 * risk_dist if side == "long" else c - 2 * risk_dist
    size, risk_usd = size_for_risk(float(state["equity"]), c, sl, FEE)
    if size <= 0:
        return None
    # cap remaining open risk to 2%
    remain = 0.02 * float(state["equity"]) - _open_risk(state["open_positions"])
    if risk_usd > remain + 1e-9:
        return {"skipped": True, "reason": "max open risk 2%", "coin": coin, "ts": iso_ms(T)}
    entry_fee = FEE * c * size
    day = iso_ms(T)[:10].replace("-", "")
    signal_id = f"OWN-{day}-{coin}-4H"
    pos = {
        "signal_id": signal_id,
        "coin": coin,
        "side": side,
        "entry": c,
        "sl": sl,
        "tp": tp,
        "size": size,
        "risk_usdt": round(risk_usd, 2),
        "fees": round(entry_fee, 4),
        "entry_time": iso_ms(T),
        "time_stop": iso_ms(T + 10 * 86400 * 1000),
        "mark": c,
    }
    state["open_positions"].append(pos)
    state["equity"] = round(float(state["equity"]) - entry_fee, 2)
    state["cash"] = state["equity"]
    state["fees_paid"] = round(float(state["fees_paid"]) + entry_fee, 2)
    return pos


def run_paper_trader(state: dict, candles: dict, now_iso: str) -> dict:
    """candles: {('BTC','4h'): [...], ('BTC','1D'): [...], ...}."""
    state = deepcopy(state) if state else default_state()
    for k, v in default_state().items():
        state.setdefault(k, v)
    last_map = dict(state.get("last_4h_open") or {})
    events = []
    # Process coins in lockstep by 4h close time so risk caps see both books.
    series = {coin: candles.get((coin, "4h")) or [] for coin in COINS}
    daily = {coin: candles.get((coin, "1D")) or [] for coin in COINS}
    last_cycle_ms = parse_iso(state.get("last_cycle") or "")
    if not last_map:
        if last_cycle_ms:
            for coin in COINS:
                older = [c[0] for c in series[coin] if c[5] <= last_cycle_ms]
                if older:
                    last_map[coin] = older[-1]
        else:
            # Pierwszy start bez historii: nie odtwarzamy starych wejść.
            for coin in COINS:
                if series[coin]:
                    last_map[coin] = series[coin][-1][0]
    times = sorted({c[0] for coin in COINS for c in series[coin]})
    for t in times:
        for coin in COINS:
            rows = series[coin]
            idx = next((i for i, c in enumerate(rows) if c[0] == t), None)
            if idx is None:
                continue
            prev = last_map.get(coin)
            if prev is not None and t <= prev:
                continue
            candle = rows[idx]
            closed = manage_own_candle(state, coin, candle, daily[coin])
            events.extend({"type": "close", **tr} for tr in closed)
            entered = maybe_enter(state, coin, rows, daily[coin], idx)
            if entered and not entered.get("skipped"):
                events.append({"type": "open", **entered})
            elif entered:
                events.append({"type": "skip", **entered})
            last_map[coin] = t
    state["last_4h_open"] = last_map
    state["last_cycle"] = now_iso
    # marks
    unreal = 0.0
    for pos in state["open_positions"]:
        rows = series.get(pos.get("coin")) or []
        if rows:
            pos["mark"] = rows[-1][4]
        sgn = 1.0 if pos["side"] == "long" else -1.0
        unreal += sgn * (float(pos.get("mark") or pos["entry"]) - pos["entry"]) * pos["size"]
    state["unrealized_gross_usdt"] = round(unreal, 2)
    day = now_iso[:10]
    hist = state.get("equity_history") or []
    mtm = round(float(state["equity"]) + unreal, 2)
    if not hist or hist[-1].get("date") != day:
        hist.append({"date": day, "equity": mtm})
    else:
        hist[-1]["equity"] = mtm
    state["equity_history"] = hist
    return {"state": state, "events": events}


def trades_csv_rows(state: dict) -> list[dict]:
    rows = []
    for tr in state.get("closed_trades") or []:
        rows.append({
            "id": tr.get("signal_id"),
            "source": "own",
            "coin": tr.get("coin"),
            "side": tr.get("side"),
            "entry_time": tr.get("entry_time") or "",
            "entry": tr.get("entry"),
            "stop": tr.get("sl") or "",
            "tp": tr.get("tp") or "",
            "size": tr.get("size"),
            "risk_usdt": tr.get("risk_usdt") or "",
            "exit_time": tr.get("exit_time") or "",
            "exit": tr.get("exit"),
            "reason": tr.get("reason") or "",
            "pnl_usdt": tr.get("pnl_usdt"),
            "pnl_r": tr.get("pnl_r"),
            "fees": tr.get("fees"),
        })
    led = (state.get("source_ledgers") or {}).get("northstar") or {}
    for tr in led.get("closed_trades") or []:
        rows.append({
            "id": tr.get("signal_id"),
            "source": "northstar",
            "coin": tr.get("coin"),
            "side": tr.get("side"),
            "entry_time": tr.get("entry_time") or "",
            "entry": tr.get("entry"),
            "stop": tr.get("stop") or tr.get("sl") or "",
            "tp": tr.get("tp") or tr.get("tp1") or "",
            "size": tr.get("size"),
            "risk_usdt": tr.get("risk_usdt") or "",
            "exit_time": tr.get("exit_time") or "",
            "exit": tr.get("exit"),
            "reason": tr.get("reason") or tr.get("note") or "",
            "pnl_usdt": tr.get("pnl_usdt"),
            "pnl_r": tr.get("pnl_r"),
            "fees": tr.get("fees"),
        })
    return rows
