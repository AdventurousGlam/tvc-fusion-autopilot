#!/usr/bin/env python3
"""Offline tests: Paper Trader, Northstar book, shadow ledger, merge-safe journal."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from bots.enrich import enrich
from bots.journal_lib import merge_journal, validate_schema, view_from_books
from bots.northstar_book import default_state as ns_default
from bots.northstar_book import manage_bar, run_northstar
from bots.northstar_engine import northstar
from bots.paper_trader import default_state as pt_default
from bots.paper_trader import manage_own_candle, maybe_enter, run_paper_trader
from bots.run_cycle import run as run_cycle
from bots.shadow import ingest_signals, manage_shadow
from bots.state_io import save_books

FAILS: list[str] = []


def fail(msg: str) -> None:
    FAILS.append(msg)
    print(f"✗ {msg}")


def ok(msg: str) -> None:
    print(f"✓ {msg}")


def candle(t, o, h, l, c, step=14_400_000):
    return (t, o, h, l, c, t + step - 1)


def synth_trend(n=80, start=100.0, step_px=0.4, t0=1_700_000_000_000, step=14_400_000):
    rows = []
    px = start
    for i in range(n):
        o = px
        c = px + step_px
        h = max(o, c) + 0.2
        l = min(o, c) - 0.2
        rows.append(candle(t0 + i * step, o, h, l, c, step))
        px = c
    return rows


def test_paper_sl_first_and_entry():
    daily = synth_trend(60, start=80, step_px=0.8, step=86_400_000)
    h4 = synth_trend(40, start=100, step_px=0.5)
    # force a long cross on last bars: flatten then jump
    state = pt_default()
    state["last_4h_open"] = {"BTC": h4[-3][0], "ETH": h4[-3][0]}
    # Build a clean cross above EMA20 with RSI>50 in long regime
    closes_up = synth_trend(40, start=100, step_px=1.0)
    eth = synth_trend(40, start=50, step_px=0.4)
    daily_up = synth_trend(60, start=70, step_px=1.2, step=86_400_000)
    candles = {
        ("BTC", "4h"): closes_up,
        ("ETH", "4h"): eth,
        ("BTC", "1D"): daily_up,
        ("ETH", "1D"): daily_up,
    }
    out = run_paper_trader(state, candles, "2026-12-22T20:05:00Z")
    st = out["state"]
    # With last_4h pointing near the end, at most the last two candles are processed.
    if st["last_cycle"] != "2026-12-22T20:05:00Z":
        fail("paper trader nie ustawił last_cycle")
        return
    # SL-first: open a synthetic position and feed a candle that tags both SL and TP
    st["open_positions"] = [{
        "signal_id": "OWN-TEST-BTC-4H",
        "coin": "BTC",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "tp": 110.0,
        "size": 1.0,
        "risk_usdt": 100.0,
        "fees": 0.06,
        "entry_time": "2024-12-01T00:00:00Z",
        "time_stop": "2026-12-20T00:00:00Z",
        "mark": 100.0,
    }]
    st["equity"] = 10000.0
    both = candle(1_735_000_000_000, 100, 111, 94, 100)
    manage_own_candle(st, "BTC", both, daily_up)
    if st["open_positions"]:
        fail("SL-first: pozycja powinna być zamknięta")
        return
    last = st["closed_trades"][-1]
    if last["reason"] != "SL":
        fail(f"SL-first: oczekiwano SL, jest {last['reason']}")
        return
    ok("Paper Trader: cykl + SL wygrywa remis z TP")


def test_northstar_tp1_and_stop():
    state = ns_default()
    pos = {
        "signal_id": "NS-TEST-BTC-4H",
        "coin": "BTC",
        "tf": "4h",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "sl_initial": 95.0,
        "stop": 95.0,
        "tp1": 105.0,
        "tp2": 110.0,
        "size": 2.0,
        "remaining": 2.0,
        "risk_usdt": 100.0,
        "entry_fee": 0.11,
        "entry_time": "2024-12-01T00:00:00Z",
        "tp1_done": False,
        "mark": 100.0,
    }
    bar = {"base": 0}
    ev, still = manage_bar(state, pos, bar, candle(1_735_000_000_000, 100, 106, 99, 105.5))
    if not still or not still.get("tp1_done") or still["sl"] != 100.0:
        fail(f"TP1 powinno zdjąć 50% i przesunąć SL na BE: {still}")
        return
    if abs(still["remaining"] - 1.0) > 1e-9:
        fail(f"TP1 remaining {still['remaining']}")
        return
    ev2, still2 = manage_bar(state, still, bar, candle(1_735_014_400_000, 100, 101, 99.5, 100.2))
    if still2 is not None:
        fail("po TP1 zejście do BE powinno zamknąć resztę")
        return
    if state["closed_trades"][-1]["reason"] != "breakeven":
        fail("oczekiwano wyjścia breakeven")
        return
    ok("Northstar: TP1 50% + SL na BE, potem stop BE")


def test_northstar_engine_runs():
    rows = synth_trend(420, start=100, step_px=0.15)
    bars = northstar(rows, "4h")
    if len(bars) != 420:
        fail("northstar engine zwrócił złą liczbę świec")
        return
    ok("Northstar engine liczy bary na syntetycznym trendzie")


def test_shadow_fill_and_sl():
    paper = pt_default()
    sig = {
        "signal_id": "NS-20261222-SOL-4H",
        "coin": "SOL",
        "tf": "4h",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "tp1": 108.0,
        "tp2": 112.0,
        "issued_at": "2024-12-24T00:00:00Z",
    }
    ingest_signals(paper, [sig])
    t0 = 1_735_000_000_000
    rows = [
        candle(t0, 101, 102, 99.5, 100.5),  # fills long (low <= 100)
        candle(t0 + 14_400_000, 100.5, 101, 94.0, 94.5),  # SL
    ]
    manage_shadow(paper, {"SOL": rows})
    led = paper["source_ledgers"]["northstar"]
    if led["open_positions"]:
        fail("cień: pozycja powinna zamknąć się na SL")
        return
    if not led["closed_trades"] or led["closed_trades"][-1]["reason"] != "SL":
        fail(f"cień: oczekiwano SL, {led['closed_trades']}")
        return
    ok("Shadow ledger: fill przez entry i SL")


def test_merge_preserves_other_bots():
    paper = pt_default()
    ns = ns_default()
    paper["open_positions"] = [{
        "signal_id": "OWN-1", "coin": "ETH", "side": "short", "entry": 1400,
        "sl": 1500, "tp": 1200, "size": 1, "risk_usdt": 100, "entry_time": "2026-12-10T16:00:00Z",
    }]
    incoming = view_from_books(paper, ns)
    existing = {
        "schema": "tvc.bots_journal.v1",
        "generated_at": "2026-12-01T00:00:00Z",
        "bots": [
            {"id": "pt:momentum", "bot": "pt", "ledger": "momentum", "pnl_usd": 12.0, "closed": 3, "open": 1},
            {"id": "bills_yo", "bot": "bills_yo", "ledger": "", "pnl_usd": -5.0, "closed": 1, "open": 0},
            {"id": "paper_trader", "bot": "paper_trader", "pnl_usd": 0, "closed": 0, "open": 0},
        ],
        "open_positions": [
            {"bot_id": "pt:momentum", "bot": "pt", "trade_id": "M1", "symbol": "BTC-USD", "entry": 1, "side": "long"},
        ],
        "closed_trades": [
            {"bot_id": "bills_yo", "bot": "bills_yo", "trade_id": "B1", "pnl_usd": -5},
        ],
        "totals": {"bots": 3, "open": 1, "closed": 1, "pnl_usd": 7},
        "freshness": {"pt": {"stale": False}},
    }
    merged = merge_journal(existing, incoming)
    validate_schema(merged)
    ids = {b["id"] for b in merged["bots"]}
    if "pt:momentum" not in ids or "bills_yo" not in ids:
        fail(f"merge zgubił obce boty: {ids}")
        return
    if "paper_trader" not in ids or "northstar" not in ids or "paper_trader:northstar" not in ids:
        fail(f"merge nie wstawił zarządzanych ksiąg: {ids}")
        return
    if not any(p.get("bot_id") == "pt:momentum" for p in merged["open_positions"]):
        fail("merge zgubił otwartą pozycję pt:momentum")
        return
    if not any(p.get("trade_id") == "OWN-1" for p in merged["open_positions"]):
        fail("merge nie dodał pozycji Paper Tradera")
        return
    ok("bots_journal merge zachowuje pt:momentum i bills_yo")


def test_enrich_mtm_and_freshness():
    view = {
        "schema": "tvc.bots_journal.v1",
        "generated_at": "2026-12-22T00:00:00Z",
        "bots": [{"id": "paper_trader", "bot": "paper_trader", "pnl_usd": 0}],
        "open_positions": [{
            "bot": "paper_trader", "bot_id": "paper_trader", "symbol": "ETH-USD",
            "side": "short", "entry": 1400.0, "size_usd": 1400.0,
            "sl_current": 1500.0, "tp1": 1200.0, "tp2": None,
            "entry_time": "2026-12-10T16:00:00Z",
        }],
        "closed_trades": [],
        "totals": {"bots": 1, "open": 1, "closed": 0, "pnl_usd": 0},
    }
    now = 1_766_400_000.0
    enrich(view, now=now, mids={"ETH": 1450.0}, source_updated={"paper_trader": now})
    mtm = view["open_positions"][0]["mtm"]
    if mtm.get("mark") != 1450.0:
        fail(f"MTM mark {mtm}")
        return
    if view["freshness"]["paper_trader"]["stale"]:
        fail("świeży cykl nie powinien być stale")
        return
    if "enriched_at" not in view:
        fail("brak enriched_at")
        return
    ok("enrich: allMids MTM + freshness")


def test_dry_run_cycle():
    tmp = Path(tempfile.mkdtemp(prefix="tvc-bots-"))
    paper_m = {
        ("BTC", "4h"): synth_trend(80, 40000, 10),
        ("ETH", "4h"): synth_trend(80, 2000, 1),
        ("BTC", "1D"): synth_trend(80, 40000, 20, step=86_400_000),
        ("ETH", "1D"): synth_trend(80, 2000, 2, step=86_400_000),
    }
    uni_coins = ["BTC", "ETH", "SOL", "SUI", "DOGE", "XRP", "HYPE", "BNB", "LINK", "AAVE", "INJ"]
    ns_m = {}
    for coin in uni_coins:
        ns_m[(coin, "4h")] = synth_trend(420, 100, 0.05)
        ns_m[(coin, "1D")] = synth_trend(420, 100, 0.08, step=86_400_000)
    os.environ.pop("TVC_BOTS_JOURNAL_GIST_ID", None)
    os.environ["TVC_BOTS_JOURNAL_DRY_RUN"] = "1"
    os.environ["TVC_BOTS_WRITE_JOURNAL"] = "1"
    os.environ["TVC_BOTS_JOURNAL_OUT"] = str(tmp / "bots_journal.dry-run.json")
    existing = {
        "schema": "tvc.bots_journal.v1",
        "bots": [{"id": "pt:r1", "bot": "pt", "ledger": "r1", "pnl_usd": 1, "closed": 1, "open": 0}],
        "open_positions": [],
        "closed_trades": [{"bot_id": "pt:r1", "trade_id": "R1", "pnl_usd": 1, "status": "closed"}],
        "totals": {"bots": 1, "open": 0, "closed": 1, "pnl_usd": 1},
        "generated_at": "2026-12-01T00:00:00Z",
    }
    merged = run_cycle(
        root=tmp,
        paper_market=paper_m,
        ns_market=ns_m,
        mids={"BTC": 41000, "ETH": 2100, "SOL": 100},
        existing_journal=existing,
    )
    if merged is None:
        fail("dry-run nie zwrócił dziennika")
        return
    ids = {b["id"] for b in merged["bots"]}
    if "pt:r1" not in ids:
        fail("dry-run zgubił pt:r1")
        return
    if not (tmp / "paper_trader_state.json").is_file() or not (tmp / "northstar_state.json").is_file():
        fail("dry-run nie zapisał stanu lokalnego")
        return
    validate_schema(merged)
    ok("dry-run cyklu offline + merge + schema")


def test_gist_pull_failure_does_not_write():
    # Kontrakt workflow: pull pada -> cykl się nie uruchamia. Tu pilnujemy,
    # że run_cycle bez świec nie nadpisuje istniejącego stanu pustką.
    tmp = Path(tempfile.mkdtemp(prefix="tvc-bots-keep-"))
    paper = pt_default()
    paper["equity"] = 12345.0
    ns = ns_default()
    save_books(paper, ns, [], tmp)
    before = (tmp / "paper_trader_state.json").read_text()
    try:
        run_cycle(root=tmp, paper_market={}, ns_market={})
        fail("pusty market powinien przerwać cykl")
        return
    except Exception:
        pass
    after = (tmp / "paper_trader_state.json").read_text()
    if before != after:
        fail("nieudany cykl nadpisał stan")
        return
    ok("nieudany cykl nie nadpisuje stanu")


def main():
    test_paper_sl_first_and_entry()
    test_northstar_tp1_and_stop()
    test_northstar_engine_runs()
    test_shadow_fill_and_sl()
    test_merge_preserves_other_bots()
    test_enrich_mtm_and_freshness()
    test_dry_run_cycle()
    test_gist_pull_failure_does_not_write()
    if FAILS:
        print(f"\n{len(FAILS)} FAIL")
        sys.exit(1)
    print("\nALL OK")


if __name__ == "__main__":
    main()
