#!/usr/bin/env python3
"""Offline tests: Paper Trader, Northstar book, shadow ledger, merge-safe journal."""
from __future__ import annotations

import csv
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
from bots.shadow import _normalize_shadow_position, ingest_signals, manage_shadow
from bots.signal_csv import LIVE_SIGNAL_FIELDS, load_signal_csv
from bots.state_io import load_northstar, load_paper, save_books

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


def test_manage_shadow_seeded_stop_tp_size():
    """Seeded source_ledgers positions use stop/tp/size and must not KeyError."""
    paper = pt_default()
    paper["source_ledgers"]["northstar"]["open_positions"] = [{
        "signal_id": "NS-SEED-SOL-4H",
        "coin": "SOL",
        "side": "long",
        "entry": 100.0,
        "stop": 95.0,
        "tp1": 108.0,
        "size": 2.0,
        "entry_time": "2024-12-01T00:00:00Z",
    }]
    paper["source_ledgers"]["bills"]["open_positions"] = [{
        "signal_id": "BILLS-SEED-ETH",
        "coin": "ETH",
        "side": "short",
        "entry": 2000.0,
        "stop": 2100.0,
        "tp": 1800.0,
        "size": 1.5,
        "entry_time": "2024-12-01T00:00:00Z",
    }]
    t0 = 1_735_000_000_000
    mark_rows = {
        "SOL": [candle(t0, 100.0, 101.0, 99.0, 100.4)],
        "ETH": [candle(t0, 2000.0, 2010.0, 1990.0, 1995.0)],
    }
    manage_shadow(paper, mark_rows)
    ns_pos = paper["source_ledgers"]["northstar"]["open_positions"]
    bills_pos = paper["source_ledgers"]["bills"]["open_positions"]
    assert len(ns_pos) == 1 and ns_pos[0].get("sl") == 95.0 and ns_pos[0].get("remaining") == 2.0, ns_pos
    assert ns_pos[0].get("mark") == 100.4, ns_pos[0]
    assert ns_pos[0].get("tp1_done") is False and ns_pos[0].get("tp2") is None, ns_pos[0]
    assert len(bills_pos) == 1 and bills_pos[0].get("sl") == 2100.0 and bills_pos[0].get("tp1") == 1800.0, bills_pos
    assert bills_pos[0].get("remaining") == 1.5 and bills_pos[0].get("risk_usdt") == 0.0, bills_pos[0]

    sl_rows = {
        "SOL": [candle(t0 + 14_400_000, 100.4, 100.5, 94.0, 94.5)],
        "ETH": [candle(t0 + 14_400_000, 1995.0, 2000.0, 1990.0, 1992.0)],
    }
    manage_shadow(paper, sl_rows)
    led = paper["source_ledgers"]["northstar"]
    assert not led["open_positions"], led["open_positions"]
    assert led["closed_trades"] and led["closed_trades"][-1]["reason"] == "SL", led["closed_trades"]
    assert paper["source_ledgers"]["bills"]["open_positions"], "Bills ledger should stay untouched by northstar SL"

    incomplete = {"signal_id": "NS-BAD", "coin": "SOL", "side": "long", "entry": 100.0}
    assert _normalize_shadow_position(dict(incomplete)) is False
    paper["source_ledgers"]["northstar"]["open_positions"] = [incomplete]
    manage_shadow(paper, {"SOL": [candle(t0 + 28_800_000, 94.5, 95.0, 93.0, 93.5)]})
    kept = paper["source_ledgers"]["northstar"]["open_positions"]
    assert len(kept) == 1 and kept[0].get("signal_id") == "NS-BAD", kept
    ok("Shadow ledger: zasilone stop/tp/size (Northstar i Bills) bez KeyError")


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
    os.environ.pop("TVC_BOTS_SKIP_JOURNAL", None)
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


def _synthetic_live_row(**overrides):
    row = {k: "" for k in LIVE_SIGNAL_FIELDS}
    row.update({
        "signal_id": "northstar-live-AAA-4h-20260101T000000Z",
        "source": "northstar",
        "symbol": "AAA",
        "venue": "Hyperliquid perpetual (synthetic fixture)",
        "side": "long",
        "timeframe": "4h",
        "issued_at_utc": "2026-01-01T04:05:00Z",
        "entry": "100.5",
        "entry_rule": "synthetic, with comma",
        "stop_loss": "95.25",
        "take_profit": "tp1=110; tp2=120",
        "tp1": "110",
        "tp2": "120",
        "size_rule": "unit notional (1.0); half off at TP1",
        "assumed_fee_per_side": "0.055%",
        "fee_round_trip_pct": "0.11",
        "slippage_modelled": "none",
        "status": "closed",
        "tp1_hit": "true",
        "qty_remaining": "0",
        "closed_at_utc": "2026-01-01T12:00:00Z",
        "exit_price": "110",
        "exit_reason": "tp1",
        "pnl_pct_net": "1.23",
        "r_multiple": "0.45",
        "gap_through_stop": "false",
        "version": "synthetic_fixture_v1",
        "signal_candle_open_utc": "2026-01-01T00:00:00Z",
        "adx_at_signal": "30.1",
        "atr_at_signal": "2.5",
        "sep_atr_at_signal": "0.22",
        "strong_at_signal": "true",
        "initial_risk_frac": "0.052",
    })
    row.update(overrides)
    return row


def test_live_signals_roundtrip_preserves_47_columns():
    tmp = Path(tempfile.mkdtemp(prefix="tvc-ns-csv-"))
    closed = _synthetic_live_row()
    opened = _synthetic_live_row(
        signal_id="northstar-live-BBB-4h-20260102T000000Z",
        symbol="BBB",
        side="short",
        status="open",
        tp1_hit="false",
        qty_remaining="1",
        closed_at_utc="",
        exit_price="",
        exit_reason="open",
        pnl_pct_net="",
        r_multiple="",
        signal_candle_open_utc="2026-01-02T00:00:00Z",
        issued_at_utc="2026-01-02T04:05:00Z",
        entry="50",
        stop_loss="55",
        tp1="45",
        tp2="40",
    )
    preview = _synthetic_live_row(
        signal_id="northstar-live-CCC-1D-20260103T000000Z-preview",
        symbol="CCC",
        timeframe="1D",
        status="filtered_preview",
        tp1_hit="false",
        qty_remaining="",
        closed_at_utc="",
        exit_price="",
        exit_reason="",
        signal_candle_open_utc="2026-01-03T00:00:00Z",
    )
    path = tmp / "northstar_live_signals.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LIVE_SIGNAL_FIELDS)
        w.writeheader()
        for row in (closed, opened, preview):
            w.writerow(row)
    paper = pt_default()
    loaded = load_northstar(tmp)
    if len(loaded.get("signals") or []) != 3:
        fail(f"load zgubił wiersze historii: {len(loaded.get('signals') or [])}")
        return
    save_books(paper, loaded, [], tmp)
    header, saved = load_signal_csv(path)
    if header[:47] != LIVE_SIGNAL_FIELDS:
        fail(f"zapis zmienił schemat kolumn: {header}")
        return
    if len(header) != 47:
        fail(f"oczekiwano 47 kolumn, jest {len(header)}")
        return
    if len(saved) != 3:
        fail(f"round-trip zgubił wiersze: {len(saved)}")
        return
    for original, got in zip((closed, opened, preview), saved):
        for col in LIVE_SIGNAL_FIELDS:
            if str(got.get(col, "")) != str(original.get(col, "")):
                fail(f"kolumna {col} nie przetrwała round-trip")
                return
    if not any(p.get("signal_id") == opened["signal_id"] for p in loaded.get("open_positions") or []):
        fail("otwarty wiersz 47-kolumnowy nie wszedł do open_positions")
        return
    if not any(t.get("signal_id") == closed["signal_id"] for t in loaded.get("closed_trades") or []):
        fail("zamknięty wiersz 47-kolumnowy nie wszedł do closed_trades")
        return
    view = view_from_books(paper, loaded)
    validate_schema(view)
    if not any(p.get("trade_id") == opened["signal_id"] for p in view["open_positions"]):
        fail("journal nie wyeksportował otwartego sygnału z CSV")
        return
    if not any(t.get("trade_id") == closed["signal_id"] for t in view["closed_trades"]):
        fail("journal nie wyeksportował zamkniętego sygnału z CSV")
        return
    ok("northstar_live_signals.csv: round-trip 47 kolumn + journal")


def test_short_schema_and_dedupe():
    tmp = Path(tempfile.mkdtemp(prefix="tvc-ns-short-"))
    short = {
        "signal_id": "NS-20260101-AAA-4H",
        "coin": "AAA",
        "tf": "4h",
        "side": "long",
        "entry": "100",
        "sl": "95",
        "tp1": "110",
        "tp2": "120",
        "issued_at": "2026-01-01T04:00:00Z",
        "candle_open": "2026-01-01T00:00:00Z",
        "strong": "true",
    }
    path = tmp / "northstar_live_signals.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(short))
        w.writeheader()
        w.writerow(short)
    loaded = load_northstar(tmp)
    row = (loaded.get("signals") or [None])[0]
    if not row or row.get("symbol") != "AAA" or row.get("stop_loss") != "95":
        fail(f"krótki schemat nie zmapował aliasów: {row}")
        return
    # Historical 47-col candle must block a new automation id for the same bar.
    hist = _synthetic_live_row(
        signal_id="northstar-live-AAA-4h-20260101T000000Z",
        symbol="AAA",
        status="filtered_preview",
        signal_candle_open_utc="2026-01-01T00:00:00Z",
    )
    loaded["signals"] = [hist]
    loaded["open_positions"] = []
    loaded["last_bar"] = {}
    loaded["last_cycle"] = None
    candles = synth_trend(420, start=100, step_px=0.15)
    # Force last candle open time to the historical candle so a fresh entry
    # would collide if the engine fires; even if it does not, known_signal
    # is checked directly below.
    from bots.signal_csv import candle_key, known_signal, new_live_row
    dup = new_live_row(
        signal_id="NS-20260101-AAA-4H",
        symbol="AAA",
        timeframe="4h",
        side="long",
        entry=100,
        stop_loss=95,
        tp1=110,
        tp2=120,
        issued_at_utc="2026-01-01T04:00:00Z",
        candle_open_utc="2026-01-01T00:00:00Z",
    )
    if not known_signal([hist], dup["signal_id"], candle_key(dup)):
        fail("dedupe nie złapał historycznej świecy przy nowym NS- id")
        return
    save_books(pt_default(), loaded, [], tmp)
    header, saved = load_signal_csv(path)
    if header[:47] != LIVE_SIGNAL_FIELDS or len(saved) != 1:
        fail("zapis krótkiego/historycznego wiersza nie utrzymał 47 kolumn")
        return
    if saved[0].get("signal_id") != hist["signal_id"] or saved[0].get("entry_rule") != hist["entry_rule"]:
        fail("zapis nadpisał historyczny wiersz")
        return
    yml = (ROOT / ".github/workflows/paper-northstar-bots.yml").read_text(encoding="utf-8")
    auto = (ROOT / ".github/workflows/tvc-autopilot.yml").read_text(encoding="utf-8")
    if "group: tvc-paper-northstar" not in yml or "cancel-in-progress: false" not in yml:
        fail("paper-northstar-bots.yml nie ma własnej grupy concurrency")
        return
    if "group: tvc-fusion" in yml:
        fail("paper-northstar-bots.yml nadal dzieli grupę tvc-fusion")
        return
    if "group: tvc-fusion" not in auto:
        fail("autopilot zgubił grupę tvc-fusion")
        return
    if "push-log" not in yml or "paper_northstar_last_error.log" not in yml:
        fail("workflow nie zapisuje prywatnej diagnostyki awarii")
        return
    if "if: failure()" not in yml:
        fail("diagnostyka awarii nie jest podpięta pod failure()")
        return
    ok("krótki schemat + dedupe świecy + zapis bez utraty kolumn")


def _markets_for_cycle():
    paper_m = {
        ("BTC", "4h"): synth_trend(80, 40000, 10),
        ("ETH", "4h"): synth_trend(80, 2000, 1),
        ("BTC", "1D"): synth_trend(80, 40000, 20, step=86_400_000),
        ("ETH", "1D"): synth_trend(80, 2000, 2, step=86_400_000),
    }
    ns_m = {}
    for coin in ["BTC", "ETH", "SOL", "SUI", "DOGE", "XRP", "HYPE", "BNB", "LINK", "AAVE", "INJ"]:
        ns_m[(coin, "4h")] = synth_trend(420, 100, 0.05)
        ns_m[(coin, "1D")] = synth_trend(420, 100, 0.08, step=86_400_000)
    return paper_m, ns_m


def test_seeded_books_survive_alias_schema_and_bad_timestamps():
    tmp = Path(tempfile.mkdtemp(prefix="tvc-bots-seed-"))
    paper = pt_default()
    paper["open_positions"] = [{
        "signal_id": "OWN-SEED",
        "symbol": "BTC-USD",
        "side": "long",
        "entry": 40000,
        "stop_loss": 39000,
        "take_profit": 42000,
        "size": 0.01,
        "entry_time": "2023-11-20T00:00:00Z",
    }]
    (tmp / "paper_trader_state.json").write_text(json.dumps(paper), encoding="utf-8")
    row = {k: "" for k in LIVE_SIGNAL_FIELDS}
    row.update({
        "signal_id": "northstar-live-BTC-4h-20231120T000000Z",
        "symbol": "BTC",
        "side": "long",
        "timeframe": "4h",
        "issued_at_utc": "2023-11-20T04:00:00Z",
        "entry": "100",
        "stop_loss": "95",
        "take_profit": "tp1=110; tp2=120",
        "status": "closed",
        "closed_at_utc": "21/11/2023 08:00",
        "exit_price": "110",
        "qty_remaining": "0",
        "signal_candle_open_utc": "2023-11-20T00:00:00Z",
    })
    with (tmp / "northstar_live_signals.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LIVE_SIGNAL_FIELDS)
        w.writeheader()
        w.writerow(row)
        open_row = dict(row)
        open_row.update({
            "signal_id": "northstar-live-ETH-4h-20231121T000000Z",
            "symbol": "ETH",
            "status": "open",
            "closed_at_utc": "",
            "exit_price": "",
            "qty_remaining": "1",
            "tp1": "",
            "signal_candle_open_utc": "2023-11-21T00:00:00Z",
            "issued_at_utc": "2023-11-21T04:00:00Z",
        })
        w.writerow(open_row)
    loaded_paper = load_paper(tmp)
    pos = (loaded_paper.get("open_positions") or [None])[0]
    if not pos or pos.get("coin") != "BTC" or pos.get("sl") != 39000 or pos.get("tp") != 42000:
        fail(f"paper alias schema nie znormalizował pozycji: {pos}")
        return
    loaded_ns = load_northstar(tmp)
    opens = loaded_ns.get("open_positions") or []
    if not opens or opens[0].get("tp1") != 110:
        fail(f"CSV take_profit nie uzupełnił tp1: {opens}")
        return
    paper_m, ns_m = _markets_for_cycle()
    os.environ["TVC_BOTS_SKIP_JOURNAL"] = "1"
    try:
        run_cycle(root=tmp, paper_market=paper_m, ns_market=ns_m)
    except Exception as e:
        fail(f"cykl na zasilanym stanie gist wywalił się: {type(e).__name__}")
        return
    finally:
        os.environ.pop("TVC_BOTS_SKIP_JOURNAL", None)
    ok("zasilone księgi: aliasy, take_profit i krzywy timestamp nie wywalają cyklu")


def test_error_log_has_traceback_without_book_dump():
    tmp = Path(tempfile.mkdtemp(prefix="tvc-bots-err-"))
    log_path = tmp / "paper_northstar_last_error.log"
    os.environ["TVC_BOTS_ERROR_LOG"] = str(log_path)
    from bots.run_cycle import write_error_log
    try:
        raise RuntimeError("synthetic-ci-failure")
    except RuntimeError as e:
        write_error_log(e)
    text = log_path.read_text(encoding="utf-8")
    if "RuntimeError: synthetic-ci-failure" not in text or "traceback:" not in text:
        fail("prywatny log błędu nie zawiera typu i traceback")
        return
    if "equity" in text.lower() or "pnl" in text.lower():
        fail("prywatny log błędu zrzucił księgi")
        return
    ok("prywatny log błędu: typ + traceback, bez zrzutu ksiąg")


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
    test_manage_shadow_seeded_stop_tp_size()
    test_merge_preserves_other_bots()
    test_enrich_mtm_and_freshness()
    test_dry_run_cycle()
    test_gist_pull_failure_does_not_write()
    test_seeded_books_survive_alias_schema_and_bad_timestamps()
    test_error_log_has_traceback_without_book_dump()
    test_live_signals_roundtrip_preserves_47_columns()
    test_short_schema_and_dedupe()
    if FAILS:
        print(f"\n{len(FAILS)} FAIL")
        sys.exit(1)
    print("\nALL OK")


if __name__ == "__main__":
    main()
