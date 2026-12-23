#!/usr/bin/env python3
"""Składanie widoku tvc.bots_journal.v1 i merge-safe aktualizacja trzech ksiąg."""
from __future__ import annotations

from datetime import datetime, timezone

SCHEMA = "tvc.bots_journal.v1"
MANAGED_IDS = ("paper_trader", "northstar", "paper_trader:northstar")
BOT_LABELS = {
    "paper_trader": "Paper Trader",
    "northstar": "Northstar",
    "bills_yo": "Bills Yo",
    "pt": "PT",
}
PRIVATE_FIELDS = {"thesis", "note"}
EXIT_MAP = {
    "SL": "sl",
    "sl": "sl",
    "TP 2R": "tp",
    "tp": "tp",
    "TP1 half": "tp1",
    "TP1 half leg": "tp1",
    "TP2 remainder": "tp2",
    "time stop": "time",
    "regime flip": "regime_flip",
    "opposite crossover": "source_close",
    "source close": "source_close",
    "breakeven": "sl",
    "expired": "expired",
}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _max_dd(pnls, start):
    eq = peak = start
    dd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak * 100 if peak else 0)
    return round(dd, 2)


def summarize(closed, start_equity):
    pnls = [c.get("pnl_usd", 0) or 0 for c in closed]
    rs = [c["r_multiple"] for c in closed if isinstance(c.get("r_multiple"), (int, float))]
    wins = [p for p in pnls if p > 0]
    gl = -sum(p for p in pnls if p < 0)
    n = len(closed)
    return {
        "closed": n,
        "wins": len(wins),
        "win_rate": round(len(wins) / n * 100, 1) if n else None,
        "pnl_usd": round(sum(pnls), 2),
        "pnl_pct_equity": round(sum(pnls) / start_equity * 100, 3) if start_equity else None,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "profit_factor": (round(sum(wins) / gl, 2) if gl > 0 else None),
        "fees_usd": round(sum(c.get("fees_usd", 0) or 0 for c in closed), 2),
        "max_dd_pct": _max_dd(pnls, start_equity or 10000),
        "small_sample": n < 5,
    }


def _clean(t):
    return {k: v for k, v in t.items() if k not in PRIVATE_FIELDS}


def _side(s):
    s = (s or "").lower()
    return "short" if s == "short" else "long"


def _open_row(bot, ledger, pos, venue):
    bid = bot + (":" + ledger if ledger else "")
    label = BOT_LABELS.get(bot, bot) + (f" · {ledger}" if ledger else "")
    coin = pos.get("coin") or pos.get("symbol")
    return {
        "bot": bot,
        "ledger": ledger,
        "trade_id": pos.get("signal_id"),
        "symbol": f"{coin}-USD",
        "venue": venue,
        "side": _side(pos.get("side")),
        "order_type": "market",
        "entry_time": pos.get("entry_time"),
        "entry": pos.get("entry"),
        "size_units": pos.get("remaining", pos.get("size")),
        "size_usd": round(float(pos.get("remaining", pos.get("size") or 0)) * float(pos.get("entry") or 0), 2),
        "risk_usd": pos.get("risk_usdt"),
        "sl_initial": pos.get("sl_initial") or pos.get("sl") or pos.get("stop") or pos.get("stop_loss"),
        "sl_current": pos.get("sl") or pos.get("stop") or pos.get("stop_loss"),
        "tp1": pos.get("tp1") or pos.get("tp"),
        "tp2": pos.get("tp2"),
        "status": "open",
        "opened_at": pos.get("entry_time"),
        "updated_at": pos.get("entry_time"),
        "bot_id": bid,
        "bot_label": label,
        "rules_version": "1.0",
        "start_equity": 10000,
    }


def _closed_row(bot, ledger, tr, venue):
    bid = bot + (":" + ledger if ledger else "")
    label = BOT_LABELS.get(bot, bot) + (f" · {ledger}" if ledger else "")
    reason = EXIT_MAP.get(tr.get("reason") or "", "other")
    coin = tr.get("coin") or tr.get("symbol")
    return {
        "bot": bot,
        "ledger": ledger,
        "trade_id": tr.get("signal_id"),
        "symbol": f"{coin}-USD" if coin else None,
        "venue": venue,
        "side": _side(tr.get("side")),
        "entry_time": tr.get("entry_time"),
        "entry": tr.get("entry"),
        "size_units": tr.get("size"),
        "exit_time": tr.get("exit_time") or tr.get("closed_at_utc"),
        "exit": tr.get("exit") if tr.get("exit") is not None else tr.get("exit_price"),
        "exit_reason": reason,
        "pnl_usd": tr.get("pnl_usdt"),
        "r_multiple": tr.get("pnl_r") if tr.get("pnl_r") is not None else tr.get("r_multiple"),
        "fees_usd": tr.get("fees"),
        "status": "closed" if reason != "expired" else "cancelled",
        "closed_at": tr.get("exit_time"),
        "updated_at": tr.get("exit_time"),
        "bot_id": bid,
        "bot_label": label,
        "start_equity": 10000,
    }


def _bot_summary(bid, opens, closed, start=10000):
    bot, _, ledger = bid.partition(":")
    label = BOT_LABELS.get(bot, bot) + (f" · {ledger}" if ledger else "")
    closed_ok = [c for c in closed if c.get("status") == "closed"]
    s = summarize(closed_ok, start)
    s.update({
        "id": bid, "bot": bot, "ledger": ledger, "label": label,
        "open": len(opens),
        "cancelled": sum(1 for t in closed if t.get("status") == "cancelled"),
        "start_equity": start,
    })
    eq, curve = start, []
    for c in sorted(closed_ok, key=lambda t: t.get("closed_at") or ""):
        eq += c.get("pnl_usd", 0) or 0
        curve.append([c.get("closed_at"), round(eq, 2)])
    s["equity_curve"] = curve
    return s


def view_from_books(paper: dict, northstar: dict) -> dict:
    own_opens = [_open_row("paper_trader", "", p, "Kraken") for p in paper.get("open_positions") or []]
    own_closed = [_closed_row("paper_trader", "", t, "Kraken") for t in paper.get("closed_trades") or []]
    ns_opens = [_open_row("northstar", "", p, "Hyperliquid") for p in northstar.get("open_positions") or []]
    ns_closed = [_closed_row("northstar", "", t, "Hyperliquid") for t in northstar.get("closed_trades") or []]
    shadow = ((paper.get("source_ledgers") or {}).get("northstar") or {})
    sh_opens = [_open_row("paper_trader", "northstar", p, "Kraken") for p in shadow.get("open_positions") or []]
    sh_closed = [
        _closed_row("paper_trader", "northstar", t, "Kraken")
        for t in shadow.get("closed_trades") or []
        if t.get("reason") != "expired"
    ]
    groups = {
        "paper_trader": (own_opens, own_closed, float(paper.get("start_equity") or 10000)),
        "northstar": (ns_opens, ns_closed, float(northstar.get("start_equity") or 10000)),
        "paper_trader:northstar": (sh_opens, sh_closed, float(shadow.get("start_equity") or 10000)),
    }
    bots, opens, closed = [], [], []
    for bid, (o, c, start) in groups.items():
        bots.append(_bot_summary(bid, o, c, start))
        opens.extend(_clean(x) for x in o)
        closed.extend(_clean(x) for x in c)
    closed.sort(key=lambda t: t.get("closed_at") or "", reverse=True)
    return {
        "schema": SCHEMA,
        "generated_at": _now(),
        "bots": bots,
        "open_positions": opens,
        "closed_trades": closed,
        "totals": {
            "bots": len(bots),
            "open": len(opens),
            "closed": len(closed),
            "pnl_usd": round(sum(b["pnl_usd"] for b in bots), 2),
        },
        "note": "Prywatny dziennik testowy (paper). Edukacja i test, nie rekomendacja.",
    }


def merge_journal(existing: dict | None, incoming: dict) -> dict:
    """Aktualizuje tylko paper_trader / northstar / paper_trader:northstar.
    Pozostałe boty (pt:momentum, pt:r1, bills_yo, …) zostają bez zmian."""
    existing = existing or {}
    keep_bots = [b for b in existing.get("bots") or [] if b.get("id") not in MANAGED_IDS]
    keep_open = [p for p in existing.get("open_positions") or [] if p.get("bot_id") not in MANAGED_IDS]
    keep_closed = [t for t in existing.get("closed_trades") or [] if t.get("bot_id") not in MANAGED_IDS]
    bots = keep_bots + list(incoming.get("bots") or [])
    opens = keep_open + list(incoming.get("open_positions") or [])
    closed = keep_closed + list(incoming.get("closed_trades") or [])
    closed.sort(key=lambda t: t.get("closed_at") or "", reverse=True)
    out = dict(existing)
    out.update({
        "schema": SCHEMA,
        "generated_at": incoming.get("generated_at") or _now(),
        "bots": bots,
        "open_positions": opens,
        "closed_trades": closed,
        "totals": {
            "bots": len(bots),
            "open": len(opens),
            "closed": len(closed),
            "pnl_usd": round(sum((b.get("pnl_usd") or 0) for b in bots), 2),
        },
        "note": existing.get("note") or incoming.get("note"),
    })
    if existing.get("freshness"):
        fr = dict(existing["freshness"])
        out["freshness"] = fr
    return out


def validate_schema(view: dict) -> None:
    if view.get("schema") != SCHEMA:
        raise ValueError("zła schema bots_journal")
    for key in ("bots", "open_positions", "closed_trades", "totals", "generated_at"):
        if key not in view:
            raise ValueError(f"brak pola {key}")
    if not isinstance(view["bots"], list):
        raise ValueError("bots musi być listą")
