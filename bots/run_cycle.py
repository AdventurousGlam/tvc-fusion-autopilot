#!/usr/bin/env python3
"""Jeden cykl Paper Trader + Northstar + cień + dziennik terminala.

Nie drukuje equity/PnL na stdout, gdy TVC_BOTS_QUIET=1 (publiczne logi Actions).
"""
from __future__ import annotations

import json
import os
import sys
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bots.enrich import enrich
from bots.gist_journal import fetch_journal, gist_id, push_journal
from bots.journal_lib import merge_journal, validate_schema, view_from_books
from bots.market import hyperliquid_candles, kraken_ohlc, load_universe
from bots.northstar_book import run_northstar
from bots.paper_trader import COINS, run_paper_trader, trades_csv_rows
from bots.accounts import parse_iso
from bots.shadow import ingest_signals, manage_shadow
from bots.state_io import load_northstar, load_paper, save_books

UNIVERSE = Path(__file__).resolve().parent / "config" / "universe.csv"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    if os.environ.get("TVC_BOTS_QUIET") == "1":
        return
    print(msg, flush=True)


def fetch_paper_candles():
    out = {}
    for coin in COINS:
        out[(coin, "4h")] = kraken_ohlc(coin, "4h")
        out[(coin, "1D")] = kraken_ohlc(coin, "1D")
        if len(out[(coin, "4h")]) < 50 or len(out[(coin, "1D")]) < 50:
            raise RuntimeError(f"za mało świec Kraken dla {coin}")
    return out


def fetch_northstar_candles(universe):
    out = {}
    for coin, tf in universe:
        rows = hyperliquid_candles(coin, tf)
        if len(rows) < 400:
            raise RuntimeError(f"za mało świec Hyperliquid {coin} {tf}: {len(rows)}")
        out[(coin, tf)] = rows
    return out


def shadow_candles(universe, ns_market, paper_market):
    """Cień: BTC/ETH z Kraken 4h/1D; alty z Hyperliquid (publiczne)."""
    by_coin = {}
    for coin, tf in universe:
        if coin in COINS and (coin, tf) in paper_market:
            rows = paper_market[(coin, tf)]
        else:
            rows = ns_market.get((coin, tf)) or []
        by_coin.setdefault(coin, [])
        # łączymy 4h i 1D — zarządzanie i tak filtruje po czasie
        by_coin[coin].extend(rows)
    for coin, rows in by_coin.items():
        rows.sort(key=lambda c: c[0])
        # unikalne po open time
        seen, uniq = set(), []
        for r in rows:
            if r[0] in seen:
                continue
            seen.add(r[0])
            uniq.append(r)
        by_coin[coin] = uniq
    return by_coin


def telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    chat = os.environ.get("TELEGRAM_CHAT_ID") or ""
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=data,
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass


def run(root: Path | None = None, paper_market=None, ns_market=None, mids=None, existing_journal=None):
    root = Path(root) if root else ROOT
    universe = load_universe(UNIVERSE)
    paper = load_paper(root)
    northstar = load_northstar(root)
    paper_market = fetch_paper_candles() if paper_market is None else paper_market
    ns_market = fetch_northstar_candles(universe) if ns_market is None else ns_market
    for coin in COINS:
        if len(paper_market.get((coin, "4h")) or []) < 50 or len(paper_market.get((coin, "1D")) or []) < 50:
            raise RuntimeError(f"za mało świec Paper Trader dla {coin}")
    for coin, tf in universe:
        if len(ns_market.get((coin, tf)) or []) < 400:
            raise RuntimeError(f"za mało świec Northstar {coin} {tf}")
    stamp = now_iso()

    ns_out = run_northstar(northstar, ns_market, universe, stamp)
    northstar = ns_out["state"]
    pt_out = run_paper_trader(paper, paper_market, stamp)
    paper = pt_out["state"]
    ingest_signals(paper, ns_out["new_signals"])
    source_exits = {}
    for tr in northstar.get("closed_trades") or []:
        sid = tr.get("signal_id")
        if sid and tr.get("exit") is not None:
            source_exits[sid] = {
                "price": tr["exit"],
                "ts_ms": parse_iso(str(tr.get("exit_time") or "")) or 0,
            }
    manage_shadow(paper, shadow_candles(universe, ns_market, paper_market), source_exits)
    save_books(paper, northstar, trades_csv_rows(paper), root)
    if os.environ.get("TVC_BOTS_SKIP_JOURNAL") == "1":
        log("cycle ok books saved; journal skipped")
        return None
    return publish_journal(root, paper, northstar, mids=mids, existing_journal=existing_journal)


def publish_journal(root: Path, paper=None, northstar=None, mids=None, existing_journal=None):
    root = Path(root)
    paper = paper if paper is not None else load_paper(root)
    northstar = northstar if northstar is not None else load_northstar(root)
    incoming = view_from_books(paper, northstar)
    if existing_journal is None and gist_id():
        existing_journal = fetch_journal()
    merged = merge_journal(existing_journal, incoming)
    src = {
        "paper_trader": datetime.now(timezone.utc).timestamp(),
        "northstar": datetime.now(timezone.utc).timestamp(),
    }
    merged = enrich(merged, mids=mids, source_updated=src)
    validate_schema(merged)
    dry = os.environ.get("TVC_BOTS_JOURNAL_DRY_RUN") == "1" or not gist_id()
    if os.environ.get("TVC_BOTS_WRITE_JOURNAL", "0") == "1":
        out_path = Path(os.environ.get("TVC_BOTS_JOURNAL_OUT") or (root / "bots_journal.dry-run.json"))
        out_path.write_text(json.dumps(merged, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    status = "dry-run" if dry else push_journal(merged)
    log(f"cycle ok journal={status} bots={merged['totals']['bots']}")
    telegram("TVC paper/northstar cycle finished.")
    return merged


def _error_log_path() -> Path:
    raw = os.environ.get("TVC_BOTS_ERROR_LOG") or ""
    if raw:
        return Path(raw)
    log_dir = os.environ.get("TVC_LOG_DIR") or ""
    if log_dir:
        return Path(log_dir) / "paper_northstar_last_error.log"
    return ROOT / "paper_northstar_last_error.log"


def write_error_log(exc: BaseException) -> None:
    """Private diagnostic file. No equity/PnL dump, no tokens, no gist ids."""
    path = _error_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        present = []
        for name in (
            "paper_trader_state.json",
            "paper_trader_trades.csv",
            "northstar_state.json",
            "northstar_live_signals.csv",
        ):
            present.append(f"{name}={'yes' if (ROOT / name).is_file() else 'no'}")
        lines = [
            f"utc={datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
            f"run_id={os.environ.get('GITHUB_RUN_ID', 'local')}",
            f"error={type(exc).__name__}: {exc}",
            "books: " + ", ".join(present),
            "traceback:",
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip(),
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")
    except Exception:
        pass


def main():
    try:
        if "--journal-only" in sys.argv:
            publish_journal(ROOT)
        else:
            run()
    except Exception as e:
        write_error_log(e)
        print(f"[paper-northstar] BŁĄD: {type(e).__name__}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
