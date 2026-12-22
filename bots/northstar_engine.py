#!/usr/bin/env python3
"""Northstar mechanical engine (Hull/triple-WMA Kalman). Stdlib only.

Adapted from the uploaded northstar.py. Closed candles only. No exchange keys.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS_PATH = HERE / "config" / "indicator_settings.json"
TF_S = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1D": 86400}

DIST = (0.5, 1, 1.5, 2, 3, 4, 5, 6)
REACH = {True: (80, 68, 55, 44, 27, 18, 15, 11), False: (69, 49, 39, 31, 18, 12, 9, 5)}
STOP = {True: (24, 13, 2), False: (27, 14.5, 4.5)}


def load_settings(path: Path | None = None) -> dict:
    raw = json.loads((path or SETTINGS_PATH).read_text(encoding="utf-8"))
    return dict(raw["C"])


C = load_settings()


def wma(x, L):
    d, o = L * (L + 1) / 2, [None] * len(x)
    for i in range(L - 1, len(x)):
        w = x[i - L + 1:i + 1]
        if None not in w:
            o[i] = sum(v * (j + 1) for j, v in enumerate(w)) / d
    return o


def ema(x, L):
    a, p, o = 2 / (L + 1), None, []
    for v in x:
        p = v if p is None else a * v + (1 - a) * p
        o.append(p)
    return o


def rma(x, L):
    o, p = [None] * len(x), None
    for i, v in enumerate(x):
        if p is None:
            w = x[max(0, i - L + 1):i + 1]
            if i + 1 >= L and None not in w:
                p = sum(w) / L
                o[i] = p
        elif v is not None:
            p = (v + (L - 1) * p) / L
            o[i] = p
    return o


def tr(h, l, c, first):
    return [(h[0] - l[0]) if first else None] + [
        max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(h))
    ]


def adx_series(h, l, c, L):
    n = len(h)
    pdm = [None] + [0.0] * (n - 1)
    mdm = pdm[:]
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm[i] = up if up > dn and up > 0 else 0.0
        mdm[i] = dn if dn > up and dn > 0 else 0.0
    t, pr, mr = rma(tr(h, l, c, False), L), rma(pdm, L), rma(mdm, L)
    dx, lp, lm = [], None, None
    for i in range(n):
        if t[i] and pr[i] is not None:
            lp = 100 * pr[i] / t[i]
        if t[i] and mr[i] is not None:
            lm = 100 * mr[i] / t[i]
        dx.append(None if lp is None or lm is None else abs(lp - lm) / ((lp + lm) or 1))
    return [None if v is None else 100 * v for v in rma(dx, L)]


def rnd(v):
    return int(math.floor(v + 0.5))


def interp(x, xs, ys):
    if x <= xs[0]:
        return ys[0]
    for i in range(1, len(xs)):
        if xs[i - 1] <= x <= xs[i]:
            return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1])
    return ys[-1]


def reach_dist(ch, hi):
    return interp(ch, REACH[hi][::-1], DIST[::-1])


def northstar(k, tf, settings=None):
    cfg = settings or C
    o, h, l, c = ([r[j] for r in k] for j in (1, 2, 3, 4))
    n = len(c)
    hi = TF_S[tf] >= 14400
    L = cfg["hull"]
    half = L // 2
    sq = rnd(math.sqrt(L))
    p = half
    p3 = rnd(p / 3)
    p2 = rnd(p / 2)
    g = cfg["gain"] / 10000
    al = math.sqrt(2 * g)
    sa = [(h[i] + l[i]) / 2 for i in range(n)]
    ia = [None if x is None or y is None else 2 * x - y for x, y in zip(wma(sa, half), wma(sa, L))]
    hA = wma(ia, sq)
    ib = [None if None in t else 3 * t[0] - t[1] - t[2] for t in zip(wma(c, p3), wma(c, p2), wma(c, p))]
    hB = wma(ib, p)
    et, at, ax = ema(c, cfg["trend_len"]), rma(tr(h, l, c, True), 14), adx_series(h, l, c, cfg["adx_len"])
    kA = vA = kB = vB = 0.0
    last = 0
    pos = 0
    bars = []
    for i in range(n):
        pA, pB = kA, kB
        if hA[i] is not None:
            d = hA[i] - kA
            vA += g * d
            kA += al * d + vA
        if hB[i] is not None:
            d = hB[i] - kB
            vB += g * d
            kB += al * d + vB
        ready = i >= cfg["warmup"] and None not in (hA[i], hB[i], hA[i - 1], hB[i - 1])
        bb = ready and kB > kA and pB <= pA and last != 1
        bs = ready and kA > kB and pA <= pB and last != -1
        if bb:
            last = 1
        if bs:
            last = -1
        A, X = at[i], ax[i]
        sep = abs(kB - kA) / A if A else 0.0
        common = X is not None and X >= cfg["adx_min"] and sep >= cfg["sep_min"] and i >= cfg["slope"]
        eb = bb and common and et[i] > et[i - cfg["slope"]]
        es = bs and common and et[i] < et[i - cfg["slope"]]
        exit_ = (pos == 1 and bs) or (pos == -1 and bb)
        if exit_:
            pos = 0
        if eb or es:
            pos = 1 if eb else -1
        b = dict(
            i=i, t=k[i][0], close=c[i], high=h[i], low=l[i], open=o[i],
            base=1 if bb else -1 if bs else 0,
            entry=1 if eb else -1 if es else 0,
            exit=exit_ and not (eb or es),
            adx=X, atr=A, sep=sep,
            strong=X is not None and X >= 25 and sep >= 0.2,
            filtered=(bb or bs) and not (eb or es),
            pos=pos, a=kA, b=kB, ema=et[i],
            ema_up=i >= cfg["slope"] and et[i] > et[i - cfg["slope"]],
        )
        if (bb or bs) and A and i >= cfg["swing"] - 1:
            dr = 1 if bb else -1
            w = cfg["swing"]
            lo, hh = min(l[i - w + 1:i + 1]), max(h[i - w + 1:i + 1])
            risk = min((4.0 if hi else 2.5) * A, max(0.5 * A, c[i] - lo if dr == 1 else hh - c[i]))
            d1 = reach_dist(cfg["tp1_ch"], hi)
            d2 = max(reach_dist(cfg["tp2_ch"], hi), 1.5 * d1)
            b["plan"] = dict(
                side="LONG" if dr == 1 else "SHORT",
                entry=c[i],
                sl=c[i] - dr * risk,
                tp1=c[i] + dr * d1 * A,
                tp2=c[i] + dr * d2 * A,
                sl_hit_pct=interp(risk / A, (1.5, 2, 3), STOP[hi]),
                tp1_reach=interp(d1, DIST, REACH[hi]),
                tp2_reach=interp(d2, DIST, REACH[hi]),
            )
        bars.append(b)
    return bars
