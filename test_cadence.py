#!/usr/bin/env python3
"""Kadencja 10 min, okna godzinowe i seria alarmu — bez sieci."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cadence

FAILS: list[str] = []


def fail(msg: str) -> None:
    FAILS.append(msg)
    print(f"✗ {msg}")


def ok(msg: str) -> None:
    print(f"✓ {msg}")


UTC = timezone.utc


def test_five_minute_cron_hits_every_window():
    """Cron co 5 min, dowolna faza: każde okno dostaje ≥1 start, recap tylko w niedzielę, raz."""
    # 2026-12-06 to niedziela. Tydzień od soboty 2026-12-05 00:00.
    start = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
    for phase in range(5):
        ticks = []
        t = start + timedelta(minutes=phase)
        end = start + timedelta(days=7)
        while t < end:
            ticks.append(t)
            t += timedelta(minutes=5)
        accepted = []
        for tick in ticks:
            health = {}
            if accepted:
                health["cycle_started_at"] = accepted[-1].isoformat()
            run, _why = cadence.due_for_cycle(tick, health, False)
            if not run:
                continue
            accepted.append(tick)
        # odstęp między pełnymi cyklami: 10 min (dwa ticki co 5, jeden odpuszczony)
        gaps = [(b - a).total_seconds() for a, b in zip(accepted, accepted[1:])]
        if any(g < cadence.MIN_GAP_SECONDS for g in gaps):
            fail(f"faza {phase}: pełne cykle bliżej niż 9,5 min")
            return
        if any(g > 10 * 60 + 1 for g in gaps):
            fail(f"faza {phase}: dziura większa niż 10 min ({max(gaps) if gaps else None})")
            return
        # każde z okien 04:00, 20:00 i niedziela 18:00
        days = {d.date() for d in accepted}
        for day in days:
            for hour in (4, 20):
                hits = [d for d in accepted if d.date() == day and d.hour == hour and d.minute < cadence.WINDOW_MINUTE_LIMIT]
                if len(hits) < 1:
                    fail(f"faza {phase}: {day} {hour:02d} bez startu w oknie")
                    return
        sundays = [d for d in accepted if d.isoweekday() == 7 and d.hour == 18 and d.minute < cadence.WINDOW_MINUTE_LIMIT]
        if len(sundays) < 1:
            fail(f"faza {phase}: niedzielny recap bez startu")
            return
        # deduplikacja: drugi start w tym samym oknie nie odpala treści
        health: dict = {}
        fires = 0
        for tick in accepted:
            if tick.isoweekday() != 7 or tick.hour != 18:
                continue
            os.environ["TVC_CYCLE_HOUR"] = f"{tick.hour:02d}"
            os.environ["TVC_CYCLE_MIN"] = f"{tick.minute:02d}"
            os.environ["TVC_CYCLE_DOW"] = str(tick.isoweekday())
            os.environ["TVC_CYCLE_DATE"] = tick.date().isoformat()
            os.environ["TVC_CYCLE_STARTED"] = tick.isoformat(timespec="seconds")
            fire, _reason = cadence.window_should_fire(health, "weekly", 18, cadence.WINDOW_MINUTE_LIMIT, 7)
            if fire:
                fires += 1
                cadence.mark_window(health, "weekly")
        for key in list(os.environ):
            if key.startswith("TVC_CYCLE_"):
                del os.environ[key]
        if fires != 1:
            fail(f"faza {phase}: recap odpalił się {fires} razy, oczekiwano 1")
            return
    ok("cron co 5 min, fazy 0–4: cykl co 10 min, okna 04/18/20 łapią ≥1 start, recap raz")


def test_missed_dispatch_still_runs():
    """07:30 nie przyszło. Następny dispatch o 07:35 (poza dawnym slotem) robi pełny cykl."""
    started = datetime(2026, 12, 10, 7, 20, tzinfo=UTC)
    health = {"cycle_started_at": started.isoformat()}
    missed_followup = datetime(2026, 12, 10, 7, 25, tzinfo=UTC)  # 5 min — za wcześnie
    late = datetime(2026, 12, 10, 7, 35, tzinfo=UTC)  # 15 min, minuta :35
    too_early, _ = cadence.due_for_cycle(missed_followup, health, False)
    caught, why = cadence.due_for_cycle(late, health, False)
    if too_early:
        fail("5 min po starcie nie może być pełnym cyklem")
        return
    if not caught:
        fail(f"07:35 po zgubionym 07:30 powinno iść ({why})")
        return
    if cadence.on_slot(late.minute):
        fail("07:35 nie jest dawnym slotem — test ma łapać właśnie taki dispatch")
        return
    ok("zgubiony dispatch :30 nadrabia kolejny strzał po 9,5 min, także poza slotem")


def test_late_start_still_inside_widened_window():
    late = datetime(2026, 12, 13, 18, 45, tzinfo=UTC)
    os.environ["TVC_CYCLE_HOUR"] = "18"
    os.environ["TVC_CYCLE_MIN"] = "45"
    os.environ["TVC_CYCLE_DOW"] = "7"
    os.environ["TVC_CYCLE_DATE"] = "2026-12-13"
    os.environ["TVC_CYCLE_STARTED"] = late.isoformat(timespec="seconds")
    fire, _ = cadence.window_should_fire({}, "weekly", 18, cadence.WINDOW_MINUTE_LIMIT, 7)
    too_late, _ = cadence.window_should_fire({}, "weekly", 18, 15, 7)
    for key in list(os.environ):
        if key.startswith("TVC_CYCLE_"):
            del os.environ[key]
    if not fire:
        fail("start 18:45 wypadł z okna całej godziny")
        return
    if too_late:
        fail("limit 15 nie powinien łapać 18:45")
        return
    ok("spóźniony start 18:45 łapie okno godziny; wąskie 15 min już nie")


def test_gap_and_force(tmp: Path):
    health = {"cycle_started_at": "2026-12-10T12:00:00+00:00"}
    path = tmp / "autopilot_health.json"
    path.write_text(json.dumps(health))
    now = datetime(2026, 12, 10, 12, 9, tzinfo=UTC)  # 9 min później
    os.environ["TVC_NOW"] = now.isoformat()
    os.environ.pop("FORCE", None)
    if not cadence.too_soon(cadence.load_health(str(path)), now):
        fail("9 min < 9,5 min powinno zablokować")
        return
    later = datetime(2026, 12, 10, 12, 10, tzinfo=UTC)  # 10 min
    if cadence.too_soon(cadence.load_health(str(path)), later):
        fail("10 min nie powinno blokować progu 9,5")
        return
    os.environ["FORCE"] = "true"
    if cadence.cmd_gap(str(path)) != 0:
        fail("gap przy force zwrócił błąd")
        return
    os.environ.pop("FORCE", None)
    # brak cycle_started_at (stary plik) nie blokuje
    if cadence.too_soon({"last_ok": "2026-12-10T12:09:00+00:00"}, now):
        fail("sam last_ok nie może blokować — to czas KOŃCA cyklu")
        return
    os.environ.pop("TVC_NOW", None)
    ok("próg 9,5 min liczy start cyklu; force i stary last_ok nie blokują")


def test_off_slot_exit_and_windows_mark(tmp: Path):
    os.environ.pop("FORCE", None)
    recent = {"cycle_started_at": "2026-12-10T12:05:00+00:00"}
    early, _ = cadence.due_for_cycle(datetime(2026, 12, 10, 12, 7, tzinfo=UTC), recent, False)
    late, _ = cadence.due_for_cycle(datetime(2026, 12, 10, 12, 20, tzinfo=UTC), recent, False)
    if early or not late:
        fail(f"próg 9,5 min: 12:07={early} 12:20={late}")
        return
    os.environ["TVC_NOW"] = "2026-12-10T12:07:00+00:00"
    path = tmp / "recent.json"
    path.write_text(json.dumps(recent))
    if cadence.cmd_slot(str(path)) != 0:
        fail("za wczesny dispatch nie może kończyć się błędem")
        return
    os.environ.pop("TVC_NOW", None)
    health_path = tmp / "h.json"
    health_path.write_text("{}\n")
    os.environ["TVC_CYCLE_HOUR"] = "20"
    os.environ["TVC_CYCLE_MIN"] = "02"
    os.environ["TVC_CYCLE_DOW"] = "4"
    os.environ["TVC_CYCLE_DATE"] = "2026-12-10"
    os.environ["TVC_CYCLE_STARTED"] = "2026-12-10T20:02:00+00:00"
    if cadence.cmd_window("eod", 20, 20, None, str(health_path)) != 0:
        fail("EOD 20:02 powinien się odpalić")
        return
    if cadence.cmd_window_mark("eod", str(health_path)) != 0:
        fail("zapis znacznika EOD nie wszedł")
        return
    if cadence.cmd_window("eod", 20, 20, None, str(health_path)) != 2:
        fail("drugi EOD tego dnia powinien być skip (kod 2, nie awaria)")
        return
    saved = json.loads(health_path.read_text())
    if "eod:2026-12-10" not in saved.get("windows_done", {}):
        fail("brak klucza windows_done")
        return
    # sobota nie jest niedzielą
    os.environ["TVC_CYCLE_DOW"] = "6"
    if cadence.cmd_window("weekly", 18, 20, 7, str(health_path)) != 2:
        fail("sobota nie może odpalić recapu")
        return
    for key in list(os.environ):
        if key.startswith("TVC_CYCLE_"):
            del os.environ[key]
    ok("skip slota i drugi strzał okna kończą się czysto; recap nie w sobotę")


def test_infra_streak_ignores_skips():
    def run(conclusion, seconds, started="2026-12-10T12:00:00Z"):
        end = datetime(2026, 12, 10, 12, 0, tzinfo=UTC) + timedelta(seconds=seconds)
        return {
            "conclusion": conclusion,
            "run_started_at": started,
            "updated_at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    # najnowsze pierwsze: fail, krótki sukces (skip), fail, długi sukces
    runs = [
        run("failure", 400),
        run("success", 40),
        run("cancelled", 30),
        run("failure", 500),
        run("success", 360),
    ]
    streak = cadence.infra_failure_streak(runs)
    # bieżący + 2 failure (krótki sukces i cancel pominięte), długi sukces ucina
    if streak != 3:
        fail(f"seria infra = {streak}, oczekiwano 3")
        return
    if cadence.infra_failure_streak([run("success", 400)]) != 1:
        fail("długi sukces powinien wyzerować serię do bieżącej pierwszej awarii")
        return
    if not cadence.should_alert_infra(1) or not cadence.should_alert_infra(6) or cadence.should_alert_infra(2):
        fail("alarm infra: pierwsza i co 6., nie każda")
        return
    if cadence.SHORT_SUCCESS_SECONDS >= 180:
        fail("próg krótkiego sukcesu za wysoki — pełny cykl trwa dłużej, skip musi być krótszy")
        return
    ok("skip kadencji i cancel nie psują serii alarmu; przypomnienie co 6 awarii")


def test_workflow_contract():
    root = Path(__file__).resolve().parent
    auto = (root / ".github/workflows/tvc-autopilot.yml").read_text(encoding="utf-8")
    sync = (root / ".github/workflows/tvc-state-syncback.yml").read_text(encoding="utf-8")
    arch = (root / ".github/workflows/tvc-archive-daily.yml").read_text(encoding="utf-8")
    aud = (root / ".github/workflows/tvc-audyt-tygodniowy.yml").read_text(encoding="utf-8")
    if "group: tvc-fusion" not in auto or "group: tvc-fusion" not in sync:
        fail("autopilot i syncback muszą dzielić grupę tvc-fusion")
        return
    if "group: tvc-fusion" in arch or "group: tvc-fusion" in aud:
        fail("archiwum i audyt tylko czytają gist — nie mogą stać w kolejce tvc-fusion")
        return
    if "cancel-in-progress: false" not in auto:
        fail("autopilot nie może kasować trwającego cyklu")
        return
    # concurrency jest przy jobie run, nie na poziomie workflow (tam skip kasowałby kolejkę)
    head, _, jobs = auto.partition("\njobs:\n")
    if "concurrency:" in head:
        fail("concurrency na poziomie workflow wpuszcza skip do kolejki i kasuje oczekujący cykl")
        return
    if "group: tvc-fusion" not in jobs:
        fail("grupa tvc-fusion ma być przy jobie, który naprawdę pisze")
        return
    if "cadence.py slot" not in auto or "cadence.py gap" not in auto:
        fail("workflow nie woła bramki kadencji")
        return
    if "minute-limit 60" not in auto:
        fail("okna nie obejmują całej godziny (spóźniony dispatch)")
        return
    if "cadence.py slot --health" not in auto:
        fail("bramka nie czyta cycle_started_at")
        return
    rotate = (root / ".github/workflows/tvc-state-rotate.yml").read_text(encoding="utf-8")
    if "group: tvc-fusion" not in rotate or "potwierdzam == 'TAK'" not in rotate:
        fail("rotacja gista ma iść w tej samej kolejce i tylko po TAK")
        return
    if "INFRA_REMINDER" in auto:
        pass
    if "% 6" not in auto and "INFRA_REMINDER_EVERY" not in auto:
        fail("przypomnienie alarmu infra nie jest przestawione na co 6. awarię (~1 h)")
        return
    if "streak >= 3" in auto:
        fail("próg alarmu cyklu nadal jest 3 (to było ~15 min przy cronie co 5)")
        return
    ok("workflow: kolejka pisarzy, próg 9,5 min, okna na całą godzinę, rotacja za TAK")


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        test_five_minute_cron_hits_every_window()
        test_missed_dispatch_still_runs()
        test_late_start_still_inside_widened_window()
        test_gap_and_force(tmp)
        test_off_slot_exit_and_windows_mark(tmp)
        test_infra_streak_ignores_skips()
        test_workflow_contract()
    print()
    if FAILS:
        print(f"✗ nie przeszło: {len(FAILS)}")
        return 1
    print("✓ kadencja")
    return 0


if __name__ == "__main__":
    sys.exit(main())
