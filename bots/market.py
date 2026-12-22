#!/usr/bin/env python3
"""Publiczne świece: Kraken OHLC (Paper Trader) i Hyperliquid (Northstar + MTM)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Callable

HL = "https://api.hyperliquid.xyz/info"
KRAKEN = "https://api.kraken.com/0/public/OHLC"
TF_S = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1D": 86400}
KRAKEN_INTERVAL = {"4h": 240, "1D": 1440, "1d": 1440, "5m": 5}
KRAKEN_PAIR = {
    "BTC": "XBTUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSD",
    "SUI": "SUIUSD",
    "DOGE": "DOGEUSD",
    "XRP": "XRPUSD",
    "HYPE": "HYPEUSD",
    "BNB": "BNBUSD",
    "LINK": "LINKUSD",
    "AAVE": "AAVEUSD",
    "INJ": "INJUSD",
}

Candle = tuple  # (t_ms, o, h, l, c, T_ms)


def _get(url: str, timeout: float = 20) -> dict | list:
    req = urllib.request.Request(url, headers={"User-Agent": "tvc-paper-northstar"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _post(body: dict, timeout: float = 20):
    req = urllib.request.Request(
        HL,
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "User-Agent": "tvc-paper-northstar"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def closed_only(rows: list[Candle], now_ms: int | None = None) -> list[Candle]:
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return [r for r in rows if r[5] < now_ms]


def kraken_ohlc(coin: str, tf: str, now_ms: int | None = None) -> list[Candle]:
    pair = KRAKEN_PAIR.get(coin.upper())
    if not pair:
        raise RuntimeError(f"brak pary Kraken dla {coin}")
    interval = KRAKEN_INTERVAL[tf]
    data = _get(f"{KRAKEN}?pair={pair}&interval={interval}")
    if data.get("error"):
        raise RuntimeError(f"Kraken OHLC {pair}: {data['error']}")
    result = data.get("result") or {}
    rows_raw = next((v for k, v in result.items() if k != "last"), None)
    if not rows_raw:
        raise RuntimeError(f"Kraken OHLC {pair}: pusta odpowiedź")
    step = interval * 60 * 1000
    rows: list[Candle] = []
    for x in rows_raw:
        t = int(x[0]) * 1000
        rows.append((t, float(x[1]), float(x[2]), float(x[3]), float(x[4]), t + step - 1))
    # Ostatnia świeca Kraken bywa niedomknięta.
    if rows:
        rows = rows[:-1]
    return closed_only(rows, now_ms)


def hyperliquid_candles(coin: str, tf: str, n: int = 1500, now_ms: int | None = None) -> list[Candle]:
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    key = "1d" if tf in ("1D", "1d") else tf
    raw = _post({
        "type": "candleSnapshot",
        "req": {
            "coin": coin.upper(),
            "interval": key,
            "startTime": now_ms - n * TF_S[key] * 1000,
            "endTime": now_ms,
        },
    })
    rows = [
        (int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]), int(k["T"]))
        for k in raw
    ]
    return closed_only(rows, now_ms)


def hyperliquid_mids() -> dict[str, float]:
    raw = _post({"type": "allMids"})
    return {k: float(v) for k, v in raw.items()}


def load_universe(path) -> list[tuple[str, str]]:
    import csv
    from pathlib import Path
    out = []
    with Path(path).open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if (row.get("live_status") or "").strip() != "active_live":
                continue
            coin = (row.get("coin") or "").strip().upper()
            tf = (row.get("timeframe") or "").strip()
            if coin and tf in ("4h", "1D", "1d"):
                out.append((coin, "1D" if tf in ("1D", "1d") else "4h"))
    return out


FetchKraken = Callable[[str, str], list]
FetchHL = Callable[[str, str], list]
