#!/usr/bin/env python3
"""Freshness + mark-to-market z publicznego Hyperliquid allMids. Bez klucza."""
from __future__ import annotations

import datetime as dt
import time

from bots.market import hyperliquid_mids

STALE_H = 36
MANAGED_BOTS = {"paper_trader", "northstar"}


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def enrich(j, now=None, mids=None, source_updated=None):
    now = time.time() if now is None else now
    source_updated = source_updated or {}
    fr = dict(j.get("freshness") or {})
    bots_seen = {p.get("bot") for p in (j.get("open_positions") or []) + (j.get("closed_trades") or [])}
    bots_seen |= {b.get("bot") for b in j.get("bots") or []}
    for bot in sorted(b for b in bots_seen if b):
        ev = [
            parse(t.get("updated_at") or t.get("exit_time") or t.get("entry_time") or "")
            for t in (j.get("open_positions") or []) + (j.get("closed_trades") or [])
            if t.get("bot") == bot
        ]
        ev = [e for e in ev if e]
        src_ts = source_updated.get(bot)
        if src_ts is None and bot in MANAGED_BOTS:
            src_ts = now
        prev = fr.get(bot) or {}
        if src_ts is None:
            src_iso = prev.get("source_updated_at")
            src_ts = parse(src_iso) if src_iso else None
        fr[bot] = {
            "source_updated_at": iso(src_ts) if src_ts else None,
            "source_age_h": round((now - src_ts) / 3600, 1) if src_ts else None,
            "last_event_at": iso(max(ev)) if ev else prev.get("last_event_at"),
            "stale": (src_ts is None) or (now - src_ts) / 3600 > STALE_H,
        }
    j["freshness"] = fr
    err = None
    px = mids
    if px is None:
        try:
            px = hyperliquid_mids()
        except Exception as e:
            px, err = {}, str(e)[:80]
    for p in j.get("open_positions") or []:
        coin = (p.get("symbol") or "").split("-")[0].upper()
        mark = px.get(coin) if px else None
        if mark is None or not p.get("entry"):
            p["mtm"] = {"mark": None, "error": err or "brak notowania"}
            continue
        sgn = 1 if (p.get("side") or "long") == "long" else -1
        mv = sgn * (mark - p["entry"]) / p["entry"] * 100
        dist = lambda lvl: None if not lvl else round((lvl - mark) / mark * 100, 2)
        p["mtm"] = {
            "mark": mark,
            "at": iso(now),
            "unrealized_pct": round(mv, 2),
            "unrealized_usd": round(mv / 100 * (p.get("size_usd") or 0), 2),
            "dist_pct": {"sl": dist(p.get("sl_current")), "tp1": dist(p.get("tp1")), "tp2": dist(p.get("tp2"))},
            "past_now": {
                k: (lvl is not None and (sgn * (mark - lvl) > 0 if k != "sl" else sgn * (mark - lvl) < 0))
                for k, lvl in (("sl", p.get("sl_current")), ("tp1", p.get("tp1")), ("tp2", p.get("tp2")))
            },
        }
    j["mtm_source"] = "Hyperliquid allMids (publiczne API, bez modelu)"
    j["enriched_at"] = iso(now)
    return j
