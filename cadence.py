#!/usr/bin/env python3
"""Kadencja pełnego cyklu autopilota: co 10 minut, przy cronie co 5 minut.

Slot pełnego cyklu to minuta UTC, której reszta z dzielenia przez 10 jest < 5
(np. :00–:04 i :10–:14). Cron co 5 minut, niezależnie od fazy, trafia w dokładnie
jeden taki slot na każde 10 minut. Drugi strzał w tym samym oknie 5 minut
odpada, gdy poprzedni cykl zaczął się mniej niż 9,5 minuty temu.

Okna godzinowe (strażnik online, niedzielny recap, EOD) patrzą na START cyklu,
nie na chwilę dojścia do kroku, i mają limit minuty 20 — spóźniony start za
kolejką concurrency nadal łapie okno. Drugi start w tym samym oknie jest no-op
(znacznik w autopilot_health.json).

Pominięty slot kończy się kodem 0. To nie jest awaria i nie wchodzi w licznik
alarmu infrastruktury (krótki sukces albo anulowanie jest pomijane w serii).

Nie ustawiać crona na co 10 minut w minutach :05–:09, :15–:19, … — taki
harmonogram omija każdy slot. Zostaw cron-job.org co 5 minut.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

SLOT_MOD = 10
SLOT_ON_MINUTES = 5          # minuta % 10 < 5 → pełny cykl
MIN_GAP_SECONDS = 570        # 9,5 min od startu poprzedniego pełnego cyklu
WINDOW_MINUTE_LIMIT = 20     # start w HH:00–HH:19 łapie okno (było MIN < 15)
SHORT_SUCCESS_SECONDS = 120  # krótszy sukces workflow = skip kadencji, nie „naprawa”
INFRA_REMINDER_EVERY = 6     # co ~godzinę przy cyklu co 10 min (było 12 × 5 min)


def _now() -> datetime:
    raw = os.environ.get("TVC_NOW")
    if raw:
        return _parse(raw)
    return datetime.now(timezone.utc)


def _parse(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def on_slot(minute: int) -> bool:
    return minute % SLOT_MOD < SLOT_ON_MINUTES


def forced() -> bool:
    return os.environ.get("FORCE", "").lower() == "true" or os.environ.get("TVC_FORCE", "").lower() == "true"


def load_health(path: str | None) -> dict:
    if not path:
        return {}
    try:
        data = json.loads(open(path, encoding="utf-8").read())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def too_soon(health: dict, now: datetime, gap: int = MIN_GAP_SECONDS) -> bool:
    raw = health.get("cycle_started_at")
    if not raw or not isinstance(raw, str):
        return False
    try:
        prev = _parse(raw)
    except Exception:
        return False
    return (now - prev).total_seconds() < gap


def _github_output(key: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if not out:
        return
    with open(out, "a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def cmd_slot() -> int:
    now = _now()
    run = forced() or on_slot(now.minute)
    _github_output("run", "true" if run else "false")
    if forced():
        print(f"[cadence] force — pełny cykl ({now.strftime('%H:%M')} UTC).")
    elif run:
        print(f"[cadence] slot 10 min ({now.strftime('%H:%M')} UTC) — pełny cykl.")
    else:
        print(f"[cadence] poza slotem 10 min ({now.strftime('%H:%M')} UTC) — czysty skip.")
    return 0


def cmd_gap(health_path: str) -> int:
    now = _now()
    if forced():
        _github_output("run", "true")
        print("[cadence] force — pomijam próg 9,5 min.")
        return 0
    health = load_health(health_path)
    if too_soon(health, now):
        _github_output("run", "false")
        print(f"[cadence] poprzedni cykl zaczął się {health.get('cycle_started_at')} "
              f"(< {MIN_GAP_SECONDS}s) — czysty skip.")
        return 0
    _github_output("run", "true")
    print("[cadence] odstęp od poprzedniego startu OK.")
    return 0


def cmd_stamp() -> int:
    now = _now()
    lines = [
        f"TVC_CYCLE_STARTED={now.isoformat(timespec='seconds')}",
        f"TVC_CYCLE_HOUR={now.hour:02d}",
        f"TVC_CYCLE_MIN={now.minute:02d}",
        f"TVC_CYCLE_DOW={now.isoweekday()}",
        f"TVC_CYCLE_DATE={now.date().isoformat()}",
    ]
    env_path = os.environ.get("GITHUB_ENV")
    if env_path:
        with open(env_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


def cycle_clock(now: datetime | None = None) -> tuple[int, int, int, str, str]:
    if os.environ.get("TVC_CYCLE_DATE") and os.environ.get("TVC_CYCLE_HOUR") and os.environ.get("TVC_CYCLE_MIN"):
        hour = int(os.environ["TVC_CYCLE_HOUR"])
        minute = int(os.environ["TVC_CYCLE_MIN"])
        dow = int(os.environ.get("TVC_CYCLE_DOW") or "0")
        date = os.environ["TVC_CYCLE_DATE"]
        started = os.environ.get("TVC_CYCLE_STARTED") or ""
        return hour, minute, dow, date, started
    now = now or _now()
    return (now.hour, now.minute, now.isoweekday(), now.date().isoformat(),
            now.isoformat(timespec="seconds"))


def window_key(name: str, date: str) -> str:
    return f"{name}:{date}"


def window_should_fire(health: dict, name: str, hour: int, minute_limit: int,
                       dow: int | None, now: datetime | None = None) -> tuple[bool, str]:
    ch, cm, cdow, date, _started = cycle_clock(now)
    if dow is not None and cdow != dow:
        return False, f"dzień {cdow} ≠ {dow}"
    if ch != hour or cm >= minute_limit:
        return False, f"start {ch:02d}:{cm:02d} poza {hour:02d}:00–{hour:02d}:{minute_limit - 1:02d}"
    key = window_key(name, date)
    done = health.get("windows_done")
    if isinstance(done, dict) and key in done:
        return False, f"{key} już zrobione"
    return True, f"{key} @ {ch:02d}:{cm:02d}"


def mark_window(health: dict, name: str, now: datetime | None = None) -> dict:
    _ch, _cm, _cdow, date, started = cycle_clock(now)
    done = health.get("windows_done")
    if not isinstance(done, dict):
        done = {}
    done[window_key(name, date)] = started or _now().isoformat(timespec="seconds")
    if len(done) > 40:
        done = {k: done[k] for k in sorted(done)[-40:]}
    health["windows_done"] = done
    return health


def cmd_window(name: str, hour: int, minute_limit: int, dow: int | None, health_path: str) -> int:
    health = load_health(health_path)
    fire, reason = window_should_fire(health, name, hour, minute_limit, dow)
    print(f"[cadence] okno {name}: {'TAK' if fire else 'nie'} — {reason}")
    return 0 if fire else 2


def cmd_window_mark(name: str, health_path: str) -> int:
    health = load_health(health_path)
    mark_window(health, name)
    with open(health_path, "w", encoding="utf-8") as fh:
        json.dump(health, fh, indent=2)
        fh.write("\n")
    print(f"[cadence] zapisano windows_done {name}")
    return 0


def run_duration_s(run: dict) -> float | None:
    try:
        start = _parse(run["run_started_at"])
        end = _parse(run.get("updated_at") or run.get("completed_at"))
    except Exception:
        return None
    return (end - start).total_seconds()


def is_cadence_skip(run: dict) -> bool:
    if run.get("conclusion") != "success":
        return False
    dur = run_duration_s(run)
    return dur is not None and dur < SHORT_SUCCESS_SECONDS


def infra_failure_streak(runs: list) -> int:
    """Ile awarii z rzędu, licząc bieżący (jeszcze nieukończony) przebieg jako +1.

    Krótki sukces (skip kadencji) i anulowanie nie przerywają serii i nie są awarią.
    Długi sukces przerywa serię — wtedy zwracane 1 oznacza „ta awaria jest pierwsza”.
    """
    ignore = {"cancelled", "skipped", "neutral", "stale"}
    n = 0
    for run in runs:
        conclusion = run.get("conclusion")
        if conclusion in ("failure", "timed_out"):
            n += 1
            continue
        if conclusion in ignore or is_cadence_skip(run):
            continue
        break
    return n + 1


def should_alert_infra(streak: int) -> bool:
    return streak == 1 or streak % INFRA_REMINDER_EVERY == 0


def cmd_infra_streak() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(1)
        return 0
    if isinstance(payload, dict):
        runs = payload.get("workflow_runs") or []
    elif isinstance(payload, list):
        runs = payload
    else:
        runs = []
    try:
        print(infra_failure_streak(runs))
    except Exception:
        print(1)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("slot")
    g = sub.add_parser("gap")
    g.add_argument("--health", required=True)
    sub.add_parser("stamp")
    w = sub.add_parser("window")
    w.add_argument("--name", required=True)
    w.add_argument("--hour", type=int, required=True)
    w.add_argument("--minute-limit", type=int, default=WINDOW_MINUTE_LIMIT)
    w.add_argument("--dow", type=int, default=None)
    w.add_argument("--health", required=True)
    m = sub.add_parser("window-mark")
    m.add_argument("--name", required=True)
    m.add_argument("--health", required=True)
    sub.add_parser("infra-streak")
    a = ap.parse_args(argv)
    if a.cmd == "slot":
        return cmd_slot()
    if a.cmd == "gap":
        return cmd_gap(a.health)
    if a.cmd == "stamp":
        return cmd_stamp()
    if a.cmd == "window":
        return cmd_window(a.name, a.hour, a.minute_limit, a.dow, a.health)
    if a.cmd == "window-mark":
        return cmd_window_mark(a.name, a.health)
    if a.cmd == "infra-streak":
        return cmd_infra_streak()
    return 2


if __name__ == "__main__":
    sys.exit(main())
