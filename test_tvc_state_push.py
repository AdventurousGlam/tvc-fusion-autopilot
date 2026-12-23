#!/usr/bin/env python3
"""Push stanu: wyścig nie nadpisuje tipu, a odrzucenie przy tym samym tipie nie udaje wyścigu."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import tvc_state

ROOT = Path(__file__).resolve().parent
FAILS: list[str] = []


def fail(msg: str) -> None:
    FAILS.append(msg)
    print(f"✗ {msg}")


def ok(msg: str) -> None:
    print(f"✓ {msg}")


def git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{args}\n{proc.stderr}\n{proc.stdout}")
    return proc


def make_db(n: int) -> bytes:
    fd, raw = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    path = Path(raw)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, status TEXT)")
    for i in range(n):
        conn.execute("INSERT INTO positions (status) VALUES (?)", (f"s{i}",))
    conn.commit()
    conn.close()
    data = path.read_bytes()
    path.unlink()
    return data


def manifest_for(files: dict[str, bytes], n: int) -> bytes:
    body = {
        "schema": "tvc.state/1",
        "written_at": "2026-12-09T19:10:10+00:00",
        "run_id": "seed",
        "run_number": "1",
        "positions": n,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
    }
    return (json.dumps(body, indent=1, sort_keys=True) + "\n").encode()


def init_bare(path: Path) -> None:
    git(["init", "--bare", "-b", "master", str(path)], path.parent)
    git(["config", "uploadpack.allowFilter", "true"], path)
    git(["config", "uploadpack.allowAnySHA1InWant", "true"], path)


def seed(bare: Path, files: dict[str, bytes]) -> str:
    src = bare.parent / f"seed-{bare.name}"
    git(["clone", "-q", bare.as_uri(), str(src)], bare.parent)
    git(["config", "user.email", "t@t.local"], src)
    git(["config", "user.name", "t"], src)
    for name, data in files.items():
        (src / name).write_bytes(data)
    git(["add", "-A"], src)
    git(["commit", "-q", "-m", "seed"], src)
    git(["push", "-q", "origin", "HEAD:master"], src)
    return git(["rev-parse", "HEAD"], src).stdout.strip()


def env_for(bare: Path) -> dict:
    env = os.environ.copy()
    env["TVC_STATE_GIST_URL"] = bare.as_uri()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "protocol.file.allow"
    env["GIT_CONFIG_VALUE_0"] = "always"
    for key in ("GITHUB_TOKEN", "TVC_STATE_TOKEN", "TVC_STATE_GIST_ID"):
        env.pop(key, None)
    return env


def run_state(args: list[str], cwd: Path, bare: Path, extra: dict | None = None) -> subprocess.CompletedProcess:
    env = env_for(bare)
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(ROOT / "tvc_state.py"), *args],
        cwd=cwd, env=env, capture_output=True, text=True,
    )


def tip(bare: Path) -> str:
    return git(["rev-parse", "HEAD"], bare).stdout.strip()


def install_hook(bare: Path, body: str) -> None:
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(body)
    hook.chmod(0o755)


def positions(db: Path) -> int:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0])
    finally:
        conn.close()


def fresh_db_workdir(parent: Path, name: str, n: int) -> tuple[Path, bytes]:
    work = parent / name
    work.mkdir()
    data = make_db(n)
    (work / "paper_trades.db").write_bytes(data)
    return work, data


def test_classify_and_redact():
    samples = {
        "! [remote rejected] HEAD -> master (shallow update not allowed)": "shallow",
        "remote: error: GH013: Repository rule violations found\nPush cannot contain secrets": "secrets",
        "remote: denying the push because the repository is over its size limit\n! [remote rejected]": "size",
        "remote: Gist does not support directories.": "directories",
        "! [rejected] HEAD -> master (fetch first)\nhint: non-fast-forward": "rejected",
        "fatal: unable to access: The requested URL returned error: 503": "other",
        "remote: error: Repository is above its size quota. Contact GitHub Support\n"
        "! [remote rejected] HEAD -> master (pre-receive hook declined)": "size",
    }
    for text, want in samples.items():
        got = tvc_state.classify_push_failure(text)
        if got != want:
            fail(f"klasa {got!r} zamiast {want!r} dla {text[:60]!r}")
            return
    red = tvc_state.redact_push_error("odrzucono ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 w logu")
    if "ghp_ABCDEF" in red or "NOPQRST" in red:
        fail(f"redakcja zostawiła token: {red}")
        return
    ok("klasyfikacja pusha nie myli shallow/sekretu/rozmiaru z wyścigiem; token jest ucięty")


def test_fast_shallow_push_and_race(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    files = {"paper_trades.db": db}
    files["STATE_VERSION.json"] = manifest_for(files, 2)
    base = seed(bare, files)
    w1 = tmp / "w1"
    w2 = tmp / "w2"
    w1.mkdir(); w2.mkdir()
    s1 = tmp / "s1"
    s2 = tmp / "s2"
    p1 = run_state(["pull", "--state-dir", str(s1)], w1, bare)
    p2 = run_state(["pull", "--state-dir", str(s2)], w2, bare)
    if p1.returncode or p2.returncode:
        fail(f"pull nie wszedł:\n{p1.stderr}\n{p1.stdout}\n{p2.stdout}")
        return
    if not (s1 / ".git" / "shallow").exists():
        fail("pull nie jest płytkim klonem — test fast-path nic nie mówi")
        return
    conn = sqlite3.connect(w1 / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('from-w1')")
    conn.commit(); conn.close()
    push1 = run_state(["push", "--state-dir", str(s1)], w1, bare)
    if push1.returncode != 0 or "stan zapisany" not in push1.stdout:
        fail(f"szybki push z płytkiego klonu nie wszedł:\n{push1.stdout}\n{push1.stderr}")
        return
    if "unshallow" in push1.stdout or "force" in push1.stdout:
        fail(f"udany push nie powinien iść w unshallow/force:\n{push1.stdout}")
        return
    if not git(["merge-base", "--is-ancestor", base, "HEAD"], bare, check=False).returncode == 0:
        fail("zapis nie jest fast-forwardem tipu")
        return
    conn = sqlite3.connect(w2 / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('from-w2')")
    conn.commit(); conn.close()
    push2 = run_state(["push", "--state-dir", str(s2)], w2, bare)
    if push2.returncode != 6 or "NIE nadpisuję" not in push2.stdout:
        fail(f"drugi pisarz powinien dostać kod 6 bez nadpisania:\nrc={push2.returncode}\n{push2.stdout}\n{push2.stderr}")
        return
    if "from-w2" in git(["grep", "-l", "from-w2", "HEAD"], bare, check=False).stdout:
        fail("przegrany pisarz nadpisał gist")
        return
    # treść tipu = zapis w1
    chk = tmp / "chk"
    git(["clone", "-q", "--depth", "1", bare.as_uri(), str(chk)], tmp)
    n = positions(chk / "paper_trades.db")
    if n != 3:
        fail(f"tip ma {n} pozycji, oczekiwano 3 (został zapis pierwszego)")
        return
    ok("płytki push wchodzi fast-forwardem; drugi pisarz dostaje kod 6 i nie rusza tipu")


def test_shallow_rejection_recovers_without_force(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    files = {"paper_trades.db": db}
    files["STATE_VERSION.json"] = manifest_for({"paper_trades.db": db}, 2)
    base = seed(bare, files)
    install_hook(bare, """#!/bin/sh
nfile="$(dirname "$0")/../push-count"
n=0
[ -f "$nfile" ] && n=$(cat "$nfile")
echo $((n+1)) > "$nfile"
if [ "$n" = "0" ]; then
  echo "shallow update not allowed" >&2
  exit 1
fi
exit 0
""")
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    pull = run_state(["pull", "--state-dir", str(state)], work, bare)
    if pull.returncode:
        fail(f"pull: {pull.stdout}\n{pull.stderr}")
        return
    conn = sqlite3.connect(work / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('recovered')")
    conn.commit(); conn.close()
    push = run_state(["push", "--state-dir", str(state)], work, bare)
    if push.returncode != 0 or "po unshallow" not in push.stdout:
        fail(f"odrzucenie shallow nie weszło po unshallow:\n{push.stdout}\n{push.stderr}")
        return
    if "bez --force" not in push.stdout:
        fail(f"odzyskanie nie zaznaczyło, że idzie bez --force:\n{push.stdout}")
        return
    if git(["merge-base", "--is-ancestor", base, "HEAD"], bare).returncode != 0:
        fail("po unshallow tip nie jest potomkiem poprzedniego — to byłby force")
        return
    chk = tmp / "chk"
    git(["clone", "-q", "--depth", "1", bare.as_uri(), str(chk)], tmp)
    if positions(chk / "paper_trades.db") != 3:
        fail("po odzyskaniu w tipie nie ma nowej pozycji")
        return
    ok("odrzucony shallow push wchodzi zwykłym fast-forwardem po unshallow, bez force")


def test_size_rejection_does_not_rewrite(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    files = {"paper_trades.db": db}
    files["STATE_VERSION.json"] = manifest_for({"paper_trades.db": db}, 2)
    base = seed(bare, files)
    install_hook(bare, """#!/bin/sh
echo "remote: error: denying the push because the repository is over its size limit" >&2
echo "! [remote rejected] HEAD -> master (pre-receive hook declined)" >&2
exit 1
""")
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    if run_state(["pull", "--state-dir", str(state)], work, bare).returncode:
        fail("pull size")
        return
    conn = sqlite3.connect(work / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('nope')")
    conn.commit(); conn.close()
    push = run_state(["push", "--state-dir", str(state)], work, bare)
    if push.returncode != 6 or "klasa=size" not in push.stdout:
        fail(f"limit rozmiaru nie został nazwany:\n{push.stdout}\n{push.stderr}")
        return
    if tip(bare) != base:
        fail("odrzucony push z limitem ruszył tip")
        return
    if not (state / ".git" / "shallow").exists():
        fail("przy limicie rozmiaru nie wolno ściągać całej historii")
        return
    if "gist ruszył się w trakcie" in push.stdout:
        fail("limit rozmiaru został opisany jako wyścig")
        return
    ok("limit rozmiaru zostawia tip i płytki klon; to nie jest wyścig")


def test_secret_in_log_retries_without_log(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    files = {"paper_trades.db": db, "last_cycle.log": b"stary log bez markera\n"}
    man_files = {"paper_trades.db": db}
    files["STATE_VERSION.json"] = manifest_for(man_files, 2)
    seed(bare, files)
    install_hook(bare, """#!/bin/sh
while read old new ref; do
  if git cat-file -e "$new:last_cycle.log" 2>/dev/null; then
    if git cat-file blob "$new:last_cycle.log" | grep -q SECRET_MARKER; then
      echo "remote: error: GH013: Repository rule violations found" >&2
      echo "remote: Push cannot contain secrets" >&2
      exit 1
    fi
  fi
done
exit 0
""")
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    logs = tmp / "logs"
    logs.mkdir()
    (logs / "cycle.log").write_text("oops SECRET_MARKER ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ\n")
    if run_state(["pull", "--state-dir", str(state)], work, bare).returncode:
        fail("pull secrets")
        return
    conn = sqlite3.connect(work / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('kept')")
    conn.commit(); conn.close()
    push = run_state(["push", "--state-dir", str(state), "--logs-dir", str(logs)], work, bare)
    if push.returncode != 0:
        fail(f"push bez logu w giście nie wszedł:\n{push.stdout}\n{push.stderr}")
        return
    if "ghp_ABCDEFGHIJKLMNOP" in push.stdout or "SECRET_MARKER" in push.stdout:
        fail("publiczny log pusha zawiera sekret")
        return
    chk = tmp / "chk"
    git(["clone", "-q", bare.as_uri(), str(chk)], tmp)
    if positions(chk / "paper_trades.db") != 3:
        fail("po odcięciu logu zginęła nowa pozycja")
        return
    if (chk / "last_cycle.log").exists():
        fail("last_cycle.log nadal jest w tipie gista")
        return
    ok("log cyklu nie wchodzi do gista; stan z nową pozycją tak")


def test_select_active_gist():
    try:
        tvc_state.select_active_gist([
            {"id": "aaaabbbb", "description": tvc_state.ACTIVE_GIST_DESCRIPTION, "public": True},
        ])
    except SystemExit:
        fail("publiczny gist nie może być wybrany ani ubić procesu")
        return
    one = tvc_state.select_active_gist([
        {"id": "aaaabbbbccccdddd", "description": "inne", "public": False},
        {"id": "1111222233334444", "description": tvc_state.ACTIVE_GIST_DESCRIPTION, "public": False},
    ])
    if one != "1111222233334444":
        fail(f"wybór aktywnego gista: {one}")
        return
    try:
        tvc_state.select_active_gist([
            {"id": "1111222233334444", "description": tvc_state.ACTIVE_GIST_DESCRIPTION, "public": False},
            {"id": "aaaabbbbccccdddd", "description": tvc_state.ACTIVE_GIST_DESCRIPTION, "public": False},
        ])
        fail("dwa aktywne gisty powinny być błędem")
        return
    except RuntimeError:
        pass
    ok("wybór gista: jeden sekretny o dokładnym opisie, publiczny i dublet odpadają")


def test_pull_keep_preserves_foreign_gist_files(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    bot_csv = b"signal_id,source,symbol\nsynthetic-1,northstar,AAA\n"
    files = {
        "paper_trades.db": db,
        "northstar_live_signals.csv": bot_csv,
        "northstar_state.json": b'{"signals":[]}\n',
        "paper_trader_state.json": b'{"ok":true}\n',
        "paper_trader_trades.csv": b"id,source\n",
    }
    files["STATE_VERSION.json"] = manifest_for(files, 2)
    seed(bare, files)

    bots = tmp / "bots"
    auto = tmp / "auto"
    bots.mkdir(); auto.mkdir()
    sb = tmp / "sb"
    sa = tmp / "sa"
    if run_state(["pull", "--state-dir", str(sb)], bots, bare).returncode:
        fail("pull bots")
        return
    if run_state(["pull", "--state-dir", str(sa)], auto, bare).returncode:
        fail("pull auto")
        return

    (bots / "northstar_live_signals.csv").write_bytes(
        b"signal_id,source,symbol\nsynthetic-1,northstar,AAA\nsynthetic-2,northstar,BBB\n"
    )
    keep_b = run_state(["pull-keep", "--state-dir", str(sb), "--keep", "bots"], bots, bare)
    if keep_b.returncode:
        fail(f"pull-keep bots: {keep_b.stdout}\n{keep_b.stderr}")
        return
    push_b = run_state(["push", "--state-dir", str(sb)], bots, bare)
    if push_b.returncode:
        fail(f"push bots: {push_b.stdout}\n{push_b.stderr}")
        return

    conn = sqlite3.connect(auto / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('from-auto')")
    conn.commit(); conn.close()
    keep_a = run_state(["pull-keep", "--state-dir", str(sa), "--keep", "autopilot"], auto, bare)
    if keep_a.returncode:
        fail(f"pull-keep autopilot: {keep_a.stdout}\n{keep_a.stderr}")
        return
    if b"synthetic-2" not in (auto / "northstar_live_signals.csv").read_bytes():
        fail("autopilot pull-keep zgubił zapis Paper/Northstar")
        return
    push_a = run_state(["push", "--state-dir", str(sa)], auto, bare)
    if push_a.returncode:
        fail(f"push autopilot po bots: {push_a.stdout}\n{push_a.stderr}")
        return
    chk = tmp / "chk"
    git(["clone", "-q", "--depth", "1", bare.as_uri(), str(chk)], tmp)
    if positions(chk / "paper_trades.db") != 3:
        fail("tip zgubił pozycję autopilota")
        return
    if b"synthetic-2" not in (chk / "northstar_live_signals.csv").read_bytes():
        fail("tip zgubił sygnał Paper/Northstar")
        return
    ok("pull-keep: równoległy zapis botów i autopilota nie cofa cudzych plików")


def test_push_log_does_not_rewrite_trading_state(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    paper = b'{"open_positions":[],"equity":10000}\n'
    files = {
        "paper_trades.db": db,
        "paper_trader_state.json": paper,
        "northstar_state.json": b'{"signals":[]}\n',
        "northstar_live_signals.csv": b"signal_id,symbol\nseed,AAA\n",
        "paper_trader_trades.csv": b"id,source\n",
    }
    files["STATE_VERSION.json"] = manifest_for(files, 2)
    seed(bare, files)
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    if run_state(["pull", "--state-dir", str(state)], work, bare).returncode:
        fail("pull przed push-log")
        return
    (work / "paper_trader_state.json").write_text('{"tampered":true}\n', encoding="utf-8")
    log = tmp / "paper_northstar_last_error.log"
    log.write_text("RuntimeError: synthetic\ntraceback follows\n", encoding="utf-8")
    pushed = run_state(
        ["push-log", "--state-dir", str(state), "--log-file", str(log)],
        work, bare, extra={"TVC_STATE_ACTIVE": "1"},
    )
    if pushed.returncode:
        fail(f"push-log: {pushed.stdout}\n{pushed.stderr}")
        return
    if "paper_trader_state.json" in pushed.stdout and "tampered" in pushed.stdout:
        fail("push-log wypisał stan")
        return
    chk = tmp / "chk"
    git(["clone", "-q", bare.as_uri(), str(chk)], tmp)
    if (chk / "paper_trader_state.json").read_bytes() != paper:
        fail("push-log nadpisał paper_trader_state.json")
        return
    if positions(chk / "paper_trades.db") != 2:
        fail("push-log ruszył paper_trades.db")
        return
    if b"synthetic" not in (chk / "paper_northstar_last_error.log").read_bytes():
        fail("push-log nie zapisał pliku diagnostycznego")
        return
    ok("push-log dopisuje tylko diagnostykę i nie rusza ksiąg")


def test_autopilot_push_preserves_paper_error_log(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    err = b"RuntimeError: synthetic-keep\ntraceback follows\n"
    files = {
        "paper_trades.db": db,
        "paper_northstar_last_error.log": err,
    }
    files["STATE_VERSION.json"] = manifest_for({"paper_trades.db": db}, 2)
    seed(bare, files)
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    if run_state(["pull", "--state-dir", str(state)], work, bare).returncode:
        fail("pull przed zachowaniem logu błędu")
        return
    conn = sqlite3.connect(work / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('from-auto')")
    conn.commit(); conn.close()
    push = run_state(["push", "--state-dir", str(state)], work, bare,
                     extra={"TVC_STATE_ACTIVE": "1"})
    if push.returncode != 0:
        fail(f"push autopilota nie wszedł:\n{push.stdout}\n{push.stderr}")
        return
    chk = tmp / "chk"
    git(["clone", "-q", "--depth", "1", bare.as_uri(), str(chk)], tmp)
    kept = chk / "paper_northstar_last_error.log"
    if not kept.is_file() or kept.read_bytes() != err:
        fail("push stanu autopilota skasował paper_northstar_last_error.log")
        return
    if positions(chk / "paper_trades.db") != 3:
        fail("push autopilota zgubił nową pozycję przy zachowaniu logu")
        return

    work2 = tmp / "w2"
    work2.mkdir()
    (work2 / "paper_trades.db").write_bytes((work / "paper_trades.db").read_bytes())
    state2 = tmp / "state2"
    if run_state(["pull", "--state-dir", str(state2)], work2, bare).returncode:
        fail("pull przed clear-error-log")
        return
    cleared = run_state(
        ["push", "--state-dir", str(state2), "--clear-error-log"],
        work2, bare, extra={"TVC_STATE_ACTIVE": "1"},
    )
    if cleared.returncode != 0:
        fail(f"push --clear-error-log nie wszedł:\n{cleared.stdout}\n{cleared.stderr}")
        return
    chk2 = tmp / "chk2"
    git(["clone", "-q", "--depth", "1", bare.as_uri(), str(chk2)], tmp)
    if (chk2 / "paper_northstar_last_error.log").exists():
        fail("udany cykl Paper/Northstar powinien zdjąć paper_northstar_last_error.log")
        return
    ok("push stanu zachowuje paper_northstar_last_error.log; --clear-error-log go zdejmuje")


def test_active_squash_and_rotate(tmp: Path):
    bare = tmp / "gist.git"
    init_bare(bare)
    db = make_db(2)
    files = {"paper_trades.db": db}
    files["STATE_VERSION.json"] = manifest_for({"paper_trades.db": db}, 2)
    seed(bare, files)
    # Tip sprzed dzisiaj, żeby pin dnia miał sens.
    src = tmp / "redate"
    git(["clone", "-q", bare.as_uri(), str(src)], tmp)
    git(["config", "user.email", "t@t.local"], src)
    git(["config", "user.name", "t"], src)
    env = os.environ.copy()
    env["GIT_COMMITTER_DATE"] = "2026-12-09T18:00:00Z"
    env["GIT_AUTHOR_DATE"] = "2026-12-09T18:00:00Z"
    amended = subprocess.run(
        ["git", "commit", "--amend", "--no-edit", "--date", "2026-12-09T18:00:00Z"],
        cwd=src, env=env, capture_output=True, text=True,
    )
    if amended.returncode != 0:
        fail(f"amend daty nie wszedł: {amended.stderr}")
        return
    git(["push", "--force", "origin", "HEAD:master"], src)
    old = tip(bare)
    work = tmp / "w"
    work.mkdir()
    state = tmp / "state"
    if run_state(["pull", "--state-dir", str(state)], work, bare).returncode:
        fail("pull active")
        return
    conn = sqlite3.connect(work / "paper_trades.db")
    conn.execute("INSERT INTO positions (status) VALUES ('today')")
    conn.commit(); conn.close()
    push = run_state(["push", "--state-dir", str(state)], work, bare,
                     extra={"TVC_STATE_ACTIVE": "1"})
    if push.returncode != 0 or "jedna rewizja" not in push.stdout:
        fail(f"squash tipu nie wszedł:\n{push.stdout}\n{push.stderr}")
        return
    if git(["rev-list", "--count", "HEAD"], bare).stdout.strip() != "1":
        fail("aktywny gist ma więcej niż jedną rewizję na master")
        return
    if git(["rev-parse", "--verify", "daily-2026-12-09"], bare, check=False).returncode != 0:
        fail("brak odcisku daily-2026-12-09")
        return
    day = tmp / "day"
    git(["clone", "-q", "--branch", "daily-2026-12-09", bare.as_uri(), str(day)], tmp)
    if positions(day / "paper_trades.db") != 2:
        fail("odcisk dnia nie trzyma stanu sprzed pusha")
        return
    chk = tmp / "chk"
    git(["clone", "-q", bare.as_uri(), str(chk)], tmp)
    if positions(chk / "paper_trades.db") != 3:
        fail("master po squashu nie ma nowej pozycji")
        return
    if tip(bare) == old:
        fail("master nie przyjął nowego tipu")
        return

    dest = tmp / "new.git"
    init_bare(dest)
    readme = tmp / "readme"
    git(["clone", "-q", dest.as_uri(), str(readme)], tmp)
    git(["config", "user.email", "t@t.local"], readme)
    git(["config", "user.name", "t"], readme)
    (readme / "README.md").write_text("placeholder\n")
    git(["add", "README.md"], readme)
    git(["commit", "-q", "-m", "readme"], readme)
    git(["push", "-q", "origin", "HEAD:master"], readme)
    source_before = tip(bare)
    rot = run_state(
        ["rotate", "--state-dir", str(tmp / "rot")],
        tmp, bare,
        extra={"TVC_STATE_NEW_GIST_URL": dest.as_uri()},
    )
    if rot.returncode != 0 or "stary gist nietknięty" not in rot.stdout:
        fail(f"rotacja nie weszła:\n{rot.stdout}\n{rot.stderr}")
        return
    if tip(bare) != source_before:
        fail("rotacja ruszyła gist źródłowy")
        return
    copied = tmp / "copied"
    git(["clone", "-q", dest.as_uri(), str(copied)], tmp)
    if positions(copied / "paper_trades.db") != 3:
        fail("nowy gist nie dostał aktualnego tipu")
        return
    if "aaaabbbbccccdddd" in rot.stdout:
        fail("log rotacji zawiera przykładowe id")
        return
    ok("aktywny gist: jedna rewizja + odcisk dnia; rotacja kopiuje tip i nie rusza źródła")


def main() -> int:
    test_classify_and_redact()
    test_select_active_gist()
    with tempfile.TemporaryDirectory() as raw:
        base = Path(raw)
        for name, fn in (
            ("fast", test_fast_shallow_push_and_race),
            ("shallow", test_shallow_rejection_recovers_without_force),
            ("size", test_size_rejection_does_not_rewrite),
            ("secret", test_secret_in_log_retries_without_log),
            ("keep", test_pull_keep_preserves_foreign_gist_files),
            ("diag", test_push_log_does_not_rewrite_trading_state),
            ("keeplog", test_autopilot_push_preserves_paper_error_log),
            ("squash", test_active_squash_and_rotate),
        ):
            sub = base / name
            sub.mkdir()
            fn(sub)
    print()
    if FAILS:
        print(f"✗ nie przeszło: {len(FAILS)}")
        return 1
    print("✓ push stanu")
    return 0


if __name__ == "__main__":
    sys.exit(main())
