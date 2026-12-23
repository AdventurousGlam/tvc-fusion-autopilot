#!/usr/bin/env python3
"""Stan i wyniki bota w PRYWATNYM gist-cie zamiast w commitach publicznego repo.

Komendy (uruchamiane z katalogu repo, tam gdzie leży paper_trades.db):

  tvc_state.py pull  --state-dir DIR [--no-skip-worktree]
      Klonuje gist (depth 1), sprawdza sumy, kopiuje pliki stanu do katalogu roboczego.
      Wyjście 0 = stan wczytany (status=ok) albo gist oznaczony do pierwszego zasilenia
      plikiem BOOTSTRAP_ALLOWED (status=bootstrap: bierze stan z checkoutu repo).
      Każdy inny przypadek (brak sekretu, brak sieci, 404, rozjazd sum, pusty gist
      bez BOOTSTRAP_ALLOWED) = kod != 0 i NICZEGO nie zapisujemy.

  tvc_state.py push  --state-dir DIR [--logs-dir DIR]
      Sprawdza integralność (SQLite integrity_check, liczba pozycji nie spada, JSON-y
      parsują się, brak znaczników konfliktu), potem dopisuje JEDEN commit do gista.
      Bez --force. Tip sprawdzamy przez ls-remote (fetch --depth na płytkim klonie
      potrafi zepsuć następny push). Kod 6 i brak nadpisania TYLKO gdy tip naprawdę
      się ruszył. Odrzucenie przy tym samym tipie (shallow, hook, ochrona pusha)
      jest ponawiane bez --force: najpierw unshallow, potem commit bez nowego logu.

  tvc_state.py push-log --state-dir DIR --log-file PATH [--log-name NAME]
      Dopisuje WYŁĄCZNIE plik diagnostyczny do prywatnego gista. Nie rusza plików
      stanu Paper Trader / Northstar / autopilota i nie nadpisuje ich treścią z cwd.

Sekrety: URL, ID gista i token nigdy nie trafiają do stdout/stderr (publiczne logi
Actions). Wszystko, co drukujemy z gita, przechodzi przez _scrub().
Zmienne: GITHUB_TOKEN (w workflow = secrets.GIST_PAT), TVC_STATE_GIST_ID,
(test) TVC_STATE_GIST_URL — lokalne bare repo zamiast GitHuba.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "tvc.state/1"
MANIFEST = "STATE_VERSION.json"
BOOTSTRAP_MARK = "BOOTSTRAP_ALLOWED"
BASE_FILE = "BASE_SHA"
DB = "paper_trades.db"
# Dokładny opis sekretnego gista, na który autopilot przechodzi sam.
# Stary gist (sekret TVC_STATE_GIST_ID) zostaje kopią zapasową i nie jest ruszany.
ACTIVE_GIST_DESCRIPTION = "TVC Fusion state (active)"
TIP_WARN_BYTES = 40 * 1024 * 1024

# Pliki stanu i wyników, które dotąd commitował workflow (git add ... w kroku "Commit").
STATE_FILES = [
    "paper_trades.db",
    "results.json",
    "crypto_picks.json",
    "crypto_picks_history.json",
    "layers_cache.json",
    "pump_radar.json",
    "pump_radar_alerts.json",
    "pump_radar_test45.json",
    "correlation_data.json",
    "market_predictions.json",
    "content_queue.json",
    "weekly_recap.json",
    "om_cache.json",
    "tg_sent.json",
    "autopilot_health.json",
    # Paper Trader + Northstar (osobny workflow). Autopilot ich nie liczy,
    # ale musi je zachować przy zapisie jednej rewizji gista.
    "paper_trader_state.json",
    "paper_trader_trades.csv",
    "northstar_state.json",
    "northstar_live_signals.csv",
]
# Pliki, których tvc-autopilot nie tworzy. Gdy nie ma ich w katalogu roboczym,
# push bierze kopię z klonu gista — inaczej aktywny gist (jedna rewizja) by je skasował.
BOT_STATE_FILES = [
    "paper_trader_state.json",
    "paper_trader_trades.csv",
    "northstar_state.json",
    "northstar_live_signals.csv",
]
MAX_FILE_BYTES = 90 * 1024 * 1024      # twardy limit gista przy git push = 100 MB / plik
LOG_MAX_BYTES = 400 * 1024
CONFLICT = re.compile(rb"^(<<<<<<< |>>>>>>> |=======$)", re.M)
LOG_NAME_OK = re.compile(r"^[A-Za-z0-9._-]+$")
DEFAULT_ERROR_LOG = "paper_northstar_last_error.log"

_SECRETS: list[str] = []


def _register_secrets() -> None:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("TVC_STATE_TOKEN") or ""
    gid = os.environ.get("TVC_STATE_GIST_ID") or ""
    for s in (tok, gid, base64.b64encode(f"x-access-token:{tok}".encode()).decode() if tok else ""):
        if s and len(s) >= 6:
            _SECRETS.append(s)


def _scrub(text: str) -> str:
    for s in _SECRETS:
        text = text.replace(s, "***")
    text = re.sub(r"https://[^\s'\"]*gist\.github\.com/[^\s'\"]*", "https://gist.github.com/***", text)
    text = re.sub(r"(?i)authorization: *[^\n]*", "authorization: ***", text)
    return text


def say(msg: str) -> None:
    print(_scrub(msg), flush=True)


def die(code: int, msg: str, error: str = "") -> "None":
    say(f"[tvc_state] BŁĄD({code}): {msg}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"state_status=error{code}\n")
            if error:
                f.write(f"state_error={error}\n")
    sys.exit(code)


def set_output(key: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"{key}={value}\n")


def git(cwd: Path, *args: str, check: bool = True, auth: bool = False,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    cmd = ["git"]
    if auth:
        tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("TVC_STATE_TOKEN") or ""
        if tok and not os.environ.get("TVC_STATE_GIST_URL"):
            b64 = base64.b64encode(f"x-access-token:{tok}".encode()).decode()
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.https://gist.github.com/.extraheader"
            env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {b64}"
    cmd += list(args)
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git przekroczył limit {timeout}s")
    if check and proc.returncode != 0:
        raise RuntimeError(_scrub((proc.stderr or proc.stdout or "git error").strip())[:300])
    return proc


def classify_push_failure(err: str) -> str:
    """Klasa odrzucenia pusha. 'rejected' NIE oznacza, że tip się ruszył —
    GitHub dopisuje 'remote rejected' także przy hooku, shallow i ochronie pusha.
    'size' (quota / za duży plik) nie jest do ponawiania ani do unshallow."""
    e = (err or "").lower()
    if ("size quota" in e or "above its size quota" in e or "size limit" in e
            or "gh001" in e or "large files" in e or "pack exceeds" in e
            or "exceeds github" in e or "file size limit" in e):
        return "size"
    if "shallow update" in e:
        return "shallow"
    if "gh013" in e or "push protection" in e or "cannot contain secrets" in e or "repository rule violations" in e:
        return "secrets"
    if "does not support directories" in e:
        return "directories"
    if "non-fast-forward" in e or "fetch first" in e or "rejected" in e:
        return "rejected"
    return "other"


def _quota_die(base: str) -> None:
    die(6,
        f"gist stanu przekroczył limit rozmiaru GitHuba (quota), tip {base[:8]} nietknięty — "
        "nie ponawiam, nie ściągam historii i nie robię force. "
        "Skopiuj tip workflowem „TVC — nowy gist stanu” (opis: "
        f"{ACTIVE_GIST_DESCRIPTION}).",
        error="quota")


def mask_secret(value: str) -> None:
    """Id gista / token: od tej linii log Actions je wycina. Nie drukujemy ich inaczej."""
    if not value or len(value) < 6:
        return
    if value not in _SECRETS:
        _SECRETS.append(value)
    print(f"::add-mask::{value}", flush=True)


def select_active_gist(gists: list[dict], description: str = ACTIVE_GIST_DESCRIPTION) -> str | None:
    """Jeden sekretny gist o dokładnym opisie. Więcej niż jeden = błąd, zero = None."""
    hits: list[str] = []
    for gist in gists:
        if gist.get("public"):
            continue
        if (gist.get("description") or "") != description:
            continue
        gid = str(gist.get("id") or "")
        if re.fullmatch(r"[0-9a-fA-F]{8,64}", gid):
            hits.append(gid)
    if len(hits) > 1:
        raise RuntimeError("ambiguous")
    return hits[0] if hits else None


def redact_push_error(err: str) -> str:
    """Stderr gita do publicznego logu: sekrety i adres gista wycięte, krótko."""
    text = _scrub(err or "")
    text = re.sub(r"(?i)\b(ghp_|github_pat_|gho_|ghu_|ghs_|ghr_)[A-Za-z0-9_]+", r"\1***", text)
    text = re.sub(r"(?i)\b(xox[baprs]-)[A-Za-z0-9-]+", r"\1***", text)
    text = re.sub(r"(?i)\b(sk-[A-Za-z0-9]{8})[A-Za-z0-9_-]+", r"\1***", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300]


def remote_tip(sd: Path, branch: str) -> str:
    """SHA gałęzi na zdalnym gist-cie. ls-remote nie rusza płytkiego klonu."""
    try:
        proc = git(sd, "ls-remote", "origin", f"refs/heads/{branch}", auth=True)
    except RuntimeError as e:
        die(6, f"nie mogę sprawdzić gista: {e}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        die(6, f"zdalna gałąź {branch} nie istnieje — nie tworzę jej i nic nie nadpisuję")
    sha = lines[0].split()[0]
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        die(6, "ls-remote zwrócił nie-SHA — nie pcham")
    return sha


def _push_ff(sd: Path, branch: str, base: str) -> tuple[bool, str]:
    """Fast-forward albo (False, stderr) gdy tip został na base.
    Gdy tip się ruszył — koniec, bez force i bez ponawiania."""
    last = ""
    for i in range(1, 4):
        proc = git(sd, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}",
                   check=False, auth=True)
        if proc.returncode == 0:
            return True, ""
        err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        last = err
        tip = remote_tip(sd, branch)
        if tip != base:
            die(6, f"gist zmienił się w trakcie przebiegu (base {base[:8]} -> {tip[:8]}) — NIE nadpisuję")
        if classify_push_failure(err) != "other" or i == 3:
            return False, err
        say(f"[tvc_state] push nieudany (próba {i}/3): {redact_push_error(err)}")
        time.sleep(3 * i)
    return False, last


def _unshallow(sd: Path) -> None:
    """Pełna historia commitów, bez ściągania starych blobów bazy, jeśli serwer umie filter.
    Klient przestaje być shallow, więc push nie niesie granicy shallow. Bez --force."""
    if git(sd, "rev-parse", "--is-shallow-repository").stdout.strip() != "true":
        return
    say("[tvc_state] klon jest płytki, a tip gista stoi — dociągam commity (bez blobów) "
        "i pcham zwykły fast-forward, bez --force.")
    try:
        git(sd, "fetch", "--quiet", "--filter=blob:none", "--unshallow", "origin",
            auth=True, timeout=120)
    except RuntimeError as e:
        say(f"[tvc_state] unshallow z filtrem nie wszedł ({e}); próbuję pełnego.")
    if git(sd, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        git(sd, "fetch", "--quiet", "--unshallow", "origin", auth=True, timeout=180)


def _sync_error_log(sd: Path, clear: bool) -> None:
    """Keep the Paper/Northstar diagnostic log unless this cycle is allowed to drop it."""
    path = sd / DEFAULT_ERROR_LOG
    if clear:
        if path.exists():
            path.unlink()
        git(sd, "rm", "-q", "-f", "--ignore-unmatch", DEFAULT_ERROR_LOG)
        return
    # Autopilot and other state writers must not invent or rewrite this file.


def _commit_state(sd: Path, present: list[str], new_n: int, logs_dir: str | None,
                  clear_error_log: bool = False) -> str | None:
    """Zapisuje manifest i commit. None = brak zmian względem tipu klonu."""
    root = Path.cwd()
    for f in present:
        shutil.copy2(root / f, sd / f)
    logs_note = None
    # last_cycle.log w historii gista rósł co cykl i potrafił nieść sekret.
    # Zostaje tylko przy TVC_STATE_KEEP_LOGS=1 (testy).
    if os.environ.get("TVC_STATE_KEEP_LOGS") == "1" and logs_dir and Path(logs_dir).is_dir():
        parts = []
        for lp in sorted(Path(logs_dir).glob("*.log")):
            parts.append(f"===== {lp.stem} =====\n" + lp.read_text(errors="replace"))
        blob = "\n".join(parts).encode()[-LOG_MAX_BYTES:]
        (sd / "last_cycle.log").write_bytes(blob)
        logs_note = "last_cycle.log"
    elif (sd / "last_cycle.log").exists():
        git(sd, "rm", "-q", "-f", "--ignore-unmatch", "last_cycle.log")
    _sync_error_log(sd, clear_error_log)
    manifest = {
        "schema": SCHEMA,
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "run_number": os.environ.get("GITHUB_RUN_NUMBER", "local"),
        "positions": new_n,
        "files": {f: sha256(sd / f) for f in present},
    }
    (sd / MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    if (sd / BOOTSTRAP_MARK).exists():
        git(sd, "rm", "-q", "-f", BOOTSTRAP_MARK)
    git(sd, "config", "user.name", "tvc-autopilot")
    git(sd, "config", "user.email", "autopilot@tvcfusion.local")
    add = present + [MANIFEST] + ([logs_note] if logs_note else [])
    if not clear_error_log and (sd / DEFAULT_ERROR_LOG).is_file():
        add.append(DEFAULT_ERROR_LOG)
    git(sd, "add", "--", *add)
    if git(sd, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    git(sd, "commit", "--quiet", "-m", f"state {manifest['written_at']} run {manifest['run_number']}")
    return git(sd, "rev-parse", "HEAD").stdout.strip()


def _recommit_without_new_log(sd: Path, base: str, present: list[str],
                             clear_error_log: bool = False) -> str:
    """Nowy commit na base bez świeżego last_cycle.log (zostaje log z tipu, jeśli był).
    Zwraca 'committed', 'empty' albo rzuca."""
    say("[tvc_state] ponawiam commit bez nowego last_cycle.log — pliki stanu zostają.")
    git(sd, "update-ref", "HEAD", base)
    git(sd, "reset", "-q", "--mixed", base)
    logp = sd / "last_cycle.log"
    if logp.exists():
        logp.unlink()
    _sync_error_log(sd, clear_error_log)
    add = list(present) + [MANIFEST]
    if not clear_error_log and (sd / DEFAULT_ERROR_LOG).is_file():
        add.append(DEFAULT_ERROR_LOG)
    git(sd, "add", "--", *add)
    if git(sd, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return "empty"
    git(sd, "commit", "--quiet", "-m",
        f"state {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
        f"run {os.environ.get('GITHUB_RUN_NUMBER', 'local')} bez-logu")
    return "committed"


def _token() -> str:
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("TVC_STATE_TOKEN") or "").strip()


def _api(method: str, path: str, body: dict | None = None) -> dict:
    import urllib.error
    import urllib.request
    token = _token()
    if not token:
        die(2, "brak GITHUB_TOKEN (GIST_PAT)")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "tvc-state",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # Ciało potrafi zawierać id gista — nie drukujemy go.
        die(2, f"GitHub API {e.code} przy {method} {path}")
    except Exception as e:
        die(2, f"GitHub API niedostępne ({type(e).__name__})")
    try:
        parsed = json.loads(raw.decode() or "{}")
    except Exception:
        die(2, "GitHub API zwróciło nie-JSON")
    if isinstance(parsed, dict) and parsed.get("id"):
        mask_secret(str(parsed["id"]))
    return parsed if isinstance(parsed, dict) else {}


def _list_own_gists() -> list[dict]:
    import urllib.error
    import urllib.request
    token = _token()
    if not token:
        die(2, "brak GITHUB_TOKEN (GIST_PAT)")
    found: list[dict] = []
    for page in range(1, 11):
        req = urllib.request.Request(
            f"https://api.github.com/gists?per_page=100&page={page}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "tvc-state",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                batch = json.loads(resp.read().decode() or "[]")
        except urllib.error.HTTPError as e:
            die(2, f"GitHub API {e.code} przy liście gistów")
        except Exception as e:
            die(2, f"lista gistów niedostępna ({type(e).__name__})")
        if not isinstance(batch, list) or not batch:
            break
        for gist in batch:
            if isinstance(gist, dict) and gist.get("id"):
                mask_secret(str(gist["id"]))
            if isinstance(gist, dict):
                found.append(gist)
        if len(batch) < 100:
            break
    return found


def _secret_gist_id() -> str:
    gid = (os.environ.get("TVC_STATE_GIST_ID") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{8,64}", gid):
        die(2, "TVC_STATE_GIST_ID pusty lub w złym formacie (secret nie ustawiony?)")
    mask_secret(gid)
    return gid


def gist_url() -> str:
    url = os.environ.get("TVC_STATE_GIST_URL")
    if url:
        return url
    if not _token():
        die(2, "brak GITHUB_TOKEN (GIST_PAT)")
    # Rotacja czyta WYŁĄCZNIE sekret — nigdy nie nadpisuje nim nowego gista
    # i nie bierze gista aktywnego jako źródła.
    if os.environ.get("TVC_STATE_USE_SECRET_ONLY") == "1":
        return f"https://gist.github.com/{_secret_gist_id()}.git"
    if os.environ.get("TVC_STATE_SKIP_DISCOVERY") != "1":
        try:
            chosen = select_active_gist(_list_own_gists())
        except RuntimeError:
            die(2, "więcej niż jeden sekretny gist z opisem aktywnego stanu — nie zgaduję")
        if chosen:
            mask_secret(chosen)
            os.environ["TVC_STATE_ACTIVE"] = "1"
            say(f"[tvc_state] gist o opisie „{ACTIVE_GIST_DESCRIPTION}” (id zamaskowane).")
            return f"https://gist.github.com/{chosen}.git"
    say("[tvc_state] brak gista o opisie aktywnego stanu — zostaję przy TVC_STATE_GIST_ID "
        "(kopia zapasowa, bez nadpisywania historii).")
    os.environ.pop("TVC_STATE_ACTIVE", None)
    return f"https://gist.github.com/{_secret_gist_id()}.git"


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def positions_count(db: Path) -> int | None:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return int(c.execute("SELECT COUNT(*) FROM positions").fetchone()[0])
        finally:
            c.close()
    except Exception:
        return None


def db_ok(db: Path) -> bool:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            c.close()
    except Exception:
        return False


def skip_worktree(root: Path, files: list[str]) -> None:
    """Pliki stanu w checkoucie są śledzone w repo (stare wersje). Oznaczamy je, żeby
    git status ich nie pokazywał i żaden `git add`/`commit -a` ich nie zabrał."""
    if not (root / ".git").exists():
        return
    tracked = git(root, "ls-files", "--", *files, check=False).stdout.split()
    if tracked:
        git(root, "update-index", "--skip-worktree", "--", *tracked, check=False)


def _keep_names(group: str) -> list[str]:
    if group == "bots":
        return list(BOT_STATE_FILES)
    if group == "autopilot":
        return [f for f in STATE_FILES if f not in BOT_STATE_FILES]
    die(2, f"nieznana grupa plików {group!r} (bots|autopilot)")
    return []


def cmd_pull_keep(a: argparse.Namespace) -> None:
    """Pull najnowszy gist, ale zostaw w cwd pliki, które ten workflow właśnie policzył.

    Paper/Northstar i autopilot mogą iść równolegle. Każdy zapisuje cały gist
    przez git, więc przed pushem trzeba wziąć cudze pliki z aktualnego tipu
    i nałożyć z powrotem własne. Inaczej spóźniony pisarz cofnąłby drugi cykl.
    """
    root = Path.cwd()
    keep = _keep_names(a.keep)
    snap: dict[str, bytes] = {}
    for name in keep:
        path = root / name
        if path.is_file():
            snap[name] = path.read_bytes()
    cmd_pull(a)
    for name, data in snap.items():
        (root / name).write_bytes(data)
    say(f"[tvc_state] pull-keep={a.keep}: przywrócono {len(snap)} własnych plików po odświeżeniu gista.")


def cmd_pull(a: argparse.Namespace) -> None:
    root = Path.cwd()
    url = gist_url()
    sd = Path(a.state_dir)
    if sd.exists():
        shutil.rmtree(sd)
    last = ""
    for i in range(1, 4):
        try:
            git(root, "clone", "--quiet", "--depth", "1", url, str(sd), auth=True)
            break
        except RuntimeError as e:
            last = str(e)
            say(f"[tvc_state] clone nieudany (próba {i}/3): {last[:120]}")
            if sd.exists():
                shutil.rmtree(sd, ignore_errors=True)
            time.sleep(3 * i)
    else:
        die(3, "gist niedostępny — przebieg NIE zapisuje stanu i NIE commituje do repo")
    sha = git(sd, "rev-parse", "HEAD").stdout.strip()
    (sd / ".git" / BASE_FILE).write_text(sha)
    man_path = sd / MANIFEST
    if man_path.exists():
        try:
            man = json.loads(man_path.read_text())
            files = man["files"]
        except Exception as e:
            die(4, f"{MANIFEST} nieczytelny: {e}")
        if DB not in files:
            die(4, f"w manifeście brak {DB}")
        for name, want in files.items():
            p = sd / name
            if not p.is_file():
                die(4, f"manifest wymienia {name}, a pliku nie ma w gist-cie")
            if sha256(p) != want:
                die(4, f"suma {name} nie zgadza się z manifestem (uszkodzony gist?)")
        if not db_ok(sd / DB):
            die(4, f"{DB} z gista nie przechodzi integrity_check")
        copied = list(files)
        for name in files:
            shutil.copy2(sd / name, root / name)
        # Seed mógł wrzucić księgi botów do gista zanim manifest je objął.
        # Bez tej kopii cykl w CI startowałby z pustych książek albo, po
        # późniejszym dopisaniu manifestu, z książek których lokalny bieg nie widział.
        for name in BOT_STATE_FILES:
            if name in copied:
                continue
            src = sd / name
            if src.is_file():
                shutil.copy2(src, root / name)
                copied.append(name)
        if not a.no_skip_worktree:
            skip_worktree(root, copied)
        n = positions_count(root / DB)
        say(f"[tvc_state] stan wczytany z gista: {len(files)} plików, pozycji w bazie: {n}, base={sha[:8]}")
        set_output("state_status", "ok")
        return
    if (sd / BOOTSTRAP_MARK).exists():
        if not (root / DB).is_file() or not db_ok(root / DB):
            die(5, f"bootstrap: brak poprawnego {DB} w checkoucie")
        if not a.no_skip_worktree:
            skip_worktree(root, STATE_FILES)
        say(f"[tvc_state] BOOTSTRAP: gist pusty z {BOOTSTRAP_MARK} — stan startowy z checkoutu repo "
            f"(pozycji: {positions_count(root / DB)}), base={sha[:8]}")
        set_output("state_status", "bootstrap")
        return
    die(5, f"gist nie ma {MANIFEST} ani {BOOTSTRAP_MARK} — nie wiem, czy to właściwy gist; nic nie zapisuję")


def _active_mode() -> bool:
    return os.environ.get("TVC_STATE_ACTIVE") == "1"


def _pin_previous_day(sd: Path) -> None:
    """Jedna rewizja drzewa z poprzedniego dnia UTC, bez jego rodziców.
    Archiwum dzienne czyta refs/heads/daily-YYYY-MM-DD, gdy master jest już z dzisiaj.
    Tylko na giście aktywnym."""
    if not _active_mode():
        return
    iso = git(sd, "log", "-1", "--format=%cI").stdout.strip()
    day = iso[:10]
    today = datetime.now(timezone.utc).date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day >= today:
        return
    ref = f"refs/heads/daily-{day}"
    if git(sd, "ls-remote", "origin", ref, auth=True).stdout.strip():
        return
    pin = Path(tempfile.mkdtemp(prefix="tvc-day-"))
    try:
        git(pin, "init", "-q", "-b", f"daily-{day}")
        git(pin, "config", "user.name", "tvc-autopilot")
        git(pin, "config", "user.email", "autopilot@tvcfusion.local")
        for name in STATE_FILES + [MANIFEST]:
            src = sd / name
            if src.is_file() and name != "last_cycle.log":
                shutil.copy2(src, pin / name)
        names = [p.name for p in pin.iterdir() if p.is_file()]
        if DB not in names:
            say(f"[tvc_state] pomijam odcisk {day}: brak bazy w tipie.")
            return
        git(pin, "add", "--", *names)
        env = os.environ.copy()
        env["GIT_AUTHOR_DATE"] = iso
        env["GIT_COMMITTER_DATE"] = iso
        proc = subprocess.run(
            ["git", "commit", "-q", "-m", f"state day {day}"],
            cwd=str(pin), env={**env, "GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            die(6, f"nie umiem zapisać odcisku dnia {day}")
        git(pin, "remote", "add", "origin", gist_url())
        git(pin, "push", "--quiet", "origin", f"HEAD:{ref}", auth=True)
        say(f"[tvc_state] odcisk dnia {day} (jedna rewizja, bez historii gista).")
    finally:
        shutil.rmtree(pin, ignore_errors=True)


def _push_single_commit(sd: Path, branch: str, base: str, present: list[str]) -> tuple[bool, str]:
    """Jedna rewizja aktualnych plików. --force-with-lease na dokładny tip z pull.
    Stary łańcuch commitów odpada. Nie rusza innego gista."""
    tmp = Path(tempfile.mkdtemp(prefix="tvc-tip-"))
    try:
        git(tmp, "init", "-q", "-b", branch)
        git(tmp, "config", "user.name", "tvc-autopilot")
        git(tmp, "config", "user.email", "autopilot@tvcfusion.local")
        names = []
        for name in list(present) + [MANIFEST]:
            if name not in names:
                names.append(name)
        if DEFAULT_ERROR_LOG not in names and (sd / DEFAULT_ERROR_LOG).is_file():
            names.append(DEFAULT_ERROR_LOG)
        for name in names:
            shutil.copy2(sd / name, tmp / name)
        git(tmp, "add", "--", *names)
        git(tmp, "commit", "-q", "-m",
            f"state {datetime.now(timezone.utc).isoformat(timespec='seconds')} tip")
        git(tmp, "remote", "add", "origin", gist_url())
        proc = git(
            tmp, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{base}",
            "origin", f"HEAD:refs/heads/{branch}", check=False, auth=True,
        )
        if proc.returncode == 0:
            return True, ""
        err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        tip = remote_tip(sd, branch)
        if tip != base:
            die(6, f"gist zmienił się w trakcie przebiegu (base {base[:8]} -> {tip[:8]}) — NIE nadpisuję")
        return False, err
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _clone_files(sd: Path) -> list[str]:
    names = []
    for p in sorted(sd.iterdir()):
        if not p.is_file():
            continue
        if p.name in {MANIFEST, BASE_FILE} or p.name.startswith("."):
            continue
        names.append(p.name)
    return names


def cmd_push_log(a: argparse.Namespace) -> None:
    """Wrzuca jeden plik diagnostyczny. Stan transakcyjny w klonie zostaje nietknięty."""
    sd = Path(a.state_dir)
    if not (sd / ".git").exists():
        die(6, "brak sklonowanego gista (krok pull nie przeszedł) — nic nie zapisuję")
    log_name = (a.log_name or DEFAULT_ERROR_LOG).strip()
    if not LOG_NAME_OK.fullmatch(log_name) or log_name in STATE_FILES or log_name == MANIFEST:
        die(2, "niedozwolona nazwa pliku diagnostycznego")
    src = Path(a.log_file)
    if not src.is_file():
        die(2, "brak pliku diagnostycznego — nic nie zapisuję")
    chosen = gist_url()
    cloned = git(sd, "remote", "get-url", "origin").stdout.strip()

    def _norm(url: str) -> str:
        url = url.strip().rstrip("/")
        return url[:-4] if url.endswith(".git") else url

    if _norm(chosen) != _norm(cloned):
        die(6, "klon stanu i gist wybrany teraz to nie to samo — nie pcham")
    base = (sd / ".git" / BASE_FILE).read_text().strip()
    branch = git(sd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "HEAD" or not re.fullmatch(r"[A-Za-z0-9._-]+", branch):
        die(6, "nieoczekiwana gałąź gista — nie pcham")
    tip = remote_tip(sd, branch)
    if tip != base:
        die(6, f"gist zmienił się w trakcie przebiegu (base {base[:8]} -> {tip[:8]}) — NIE nadpisuję")
    blob = src.read_bytes()[-LOG_MAX_BYTES:]
    text = _scrub(blob.decode("utf-8", errors="replace"))
    (sd / log_name).write_text(text, encoding="utf-8")
    present = _clone_files(sd)
    if log_name not in present:
        present.append(log_name)
    git(sd, "config", "user.name", "tvc-autopilot")
    git(sd, "config", "user.email", "autopilot@tvcfusion.local")
    if _active_mode():
        ok, err = _push_single_commit(sd, branch, base, present)
        if ok:
            say(f"[tvc_state] diagnostyka zapisana ({log_name}), pliki stanu nietknięte.")
            set_output("diag_saved", "yes")
            return
        kind = classify_push_failure(err)
        die(6, f"zapis diagnostyki nie przeszedł (klasa={kind}), tip bez zmian {base[:8]} — NIE nadpisuję")
    git(sd, "add", "--", log_name)
    if git(sd, "diff", "--cached", "--quiet", check=False).returncode == 0:
        say("[tvc_state] diagnostyka bez zmian.")
        set_output("diag_saved", "nochange")
        return
    git(sd, "commit", "--quiet", "-m",
        f"diag {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
        f"run {os.environ.get('GITHUB_RUN_NUMBER', 'local')}")
    ok, err = _push_ff(sd, branch, base)
    if ok:
        say(f"[tvc_state] diagnostyka zapisana ({log_name}), pliki stanu nietknięte.")
        set_output("diag_saved", "yes")
        return
    kind = classify_push_failure(err)
    if kind == "size":
        _quota_die(base)
    try:
        _unshallow(sd)
    except RuntimeError:
        pass
    tip = remote_tip(sd, branch)
    if tip != base:
        die(6, f"gist zmienił się w trakcie zapisu diagnostyki ({base[:8]} -> {tip[:8]}) — NIE nadpisuję")
    ok, err = _push_ff(sd, branch, base)
    if ok:
        say(f"[tvc_state] diagnostyka zapisana ({log_name}), pliki stanu nietknięte.")
        set_output("diag_saved", "yes")
        return
    die(6, f"zapis diagnostyki nie przeszedł (klasa={classify_push_failure(err)}), tip bez zmian {base[:8]} — NIE nadpisuję")


def cmd_push(a: argparse.Namespace) -> None:
    root = Path.cwd()
    sd = Path(a.state_dir)
    if not (sd / ".git").exists():
        die(6, "brak sklonowanego gista (krok pull nie przeszedł) — nic nie zapisuję")
    chosen = gist_url()
    cloned = git(sd, "remote", "get-url", "origin").stdout.strip()

    def _norm(url: str) -> str:
        url = url.strip().rstrip("/")
        return url[:-4] if url.endswith(".git") else url

    if _norm(chosen) != _norm(cloned):
        die(6, "klon stanu i gist wybrany teraz to nie to samo — nie pcham")
    base = (sd / ".git" / BASE_FILE).read_text().strip()
    # --- walidacja przed zapisem ---
    # Autopilot nie rusza stanu Paper Trader / Northstar. Jeśli pull skopiował
    # te pliki, zostają w katalogu roboczym. Jeśli z jakiegoś powodu ich nie ma,
    # a są w klonie gista, przywracamy je ZANIM zbudujemy listę `present`.
    for f in BOT_STATE_FILES:
        if not (root / f).is_file() and (sd / f).is_file():
            shutil.copy2(sd / f, root / f)
    present = [f for f in STATE_FILES if (root / f).is_file()]
    if DB not in present:
        die(7, f"brak {DB} — nie zapisuję")
    if (root / (DB + "-wal")).exists() or (root / (DB + "-journal")).exists():
        die(7, "baza ma niezamknięty -wal/-journal — nie zapisuję")
    if not db_ok(root / DB):
        die(7, f"{DB} nie przechodzi integrity_check — nie zapisuję")
    new_n = positions_count(root / DB)
    old_n = positions_count(sd / DB) if (sd / DB).is_file() else None
    if new_n is None:
        die(7, "nie umiem policzyć pozycji w bazie")
    if old_n is not None and new_n < old_n and os.environ.get("TVC_STATE_ALLOW_SHRINK") != "1":
        die(7, f"liczba pozycji spadła {old_n} -> {new_n} — nie nadpisuję (TVC_STATE_ALLOW_SHRINK=1 omija)")
    for f in present:
        p = root / f
        if p.stat().st_size > MAX_FILE_BYTES:
            die(7, f"{f} ma {p.stat().st_size} B > limit gista")
        if f.endswith(".json"):
            raw = p.read_bytes()
            if CONFLICT.search(raw):
                die(7, f"{f} ma znaczniki konfliktu — nie zapisuję")
            try:
                json.loads(raw)
            except Exception as e:
                die(7, f"{f} nie jest poprawnym JSON-em ({e.__class__.__name__}) — nie zapisuję")
    # Tip sprawdzamy ls-remote, bez fetch --depth (ten na płytkim klonie git 2.56
    # skraca historię). Samo słowo "rejected" w stderr to często hook, nie wyścig.
    branch = git(sd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch == "HEAD" or not re.fullmatch(r"[A-Za-z0-9._-]+", branch):
        die(6, "nieoczekiwana gałąź gista — nie pcham")
    tip = remote_tip(sd, branch)
    if tip != base:
        die(6, f"gist zmienił się w trakcie przebiegu (base {base[:8]} -> {tip[:8]}) — NIE nadpisuję")
    total = sum((root / f).stat().st_size for f in present)
    if total >= TIP_WARN_BYTES:
        say(f"[tvc_state] pliki stanu mają {total // (1024 * 1024)} MB — blisko sensownego limitu tipu.")
        set_output("state_error", "size_warn")
    _pin_previous_day(sd)
    clear_error_log = bool(getattr(a, "clear_error_log", False))
    our = _commit_state(sd, present, new_n, a.logs_dir, clear_error_log=clear_error_log)
    if our is None:
        say("[tvc_state] brak zmian w stanie.")
        set_output("state_saved", "nochange")
        return
    if _active_mode():
        ok, err = _push_single_commit(sd, branch, base, present)
        if ok:
            say(f"[tvc_state] stan zapisany jako jedna rewizja (force-with-lease na {base[:8]}): "
                f"{len(present)} plików, pozycji {new_n}.")
            set_output("state_saved", "yes")
            return
        kind = classify_push_failure(err)
        say(f"[tvc_state] push jednej rewizji odrzucony, klasa={kind}, tip bez zmian {base[:8]}. "
            f"{redact_push_error(err)}")
        if kind == "size":
            _quota_die(base)
        die(6, f"push jednej rewizji nie przeszedł (klasa={kind}), tip bez zmian {base[:8]} — NIE nadpisuję")
    ok, err = _push_ff(sd, branch, base)
    if ok:
        say(f"[tvc_state] stan zapisany do gista: {len(present)} plików, pozycji {new_n}.")
        set_output("state_saved", "yes")
        return
    kind = classify_push_failure(err)
    say(f"[tvc_state] push odrzucony, klasa={kind}, tip bez zmian {base[:8]}. {redact_push_error(err)}")
    if kind == "size":
        _quota_die(base)
    if kind == "directories":
        die(6, f"push odrzucony ({kind}), tip bez zmian {base[:8]} — NIE nadpisuję i nie robię force")
    if kind != "secrets":
        try:
            _unshallow(sd)
        except RuntimeError as e:
            say(f"[tvc_state] unshallow nie wszedł ({e}) — próbuję jeszcze commit bez nowego logu.")
        else:
            if git(sd, "rev-parse", "HEAD").stdout.strip() != our:
                die(6, "unshallow ruszył lokalny HEAD — nie pcham")
            tip = remote_tip(sd, branch)
            if tip != base:
                die(6, f"gist zmienił się w trakcie unshallow (base {base[:8]} -> {tip[:8]}) — NIE nadpisuję")
            ok, err = _push_ff(sd, branch, base)
            if ok:
                say(f"[tvc_state] stan zapisany do gista po unshallow (fast-forward, bez --force): "
                    f"{len(present)} plików, pozycji {new_n}.")
                set_output("state_saved", "yes")
                return
            kind = classify_push_failure(err)
            say(f"[tvc_state] push po unshallow nadal odrzucony, klasa={kind}. {redact_push_error(err)}")
            if kind == "size":
                _quota_die(base)
            if kind == "directories":
                die(6, f"push odrzucony ({kind}) po unshallow, tip bez zmian — NIE nadpisuję")
    if _recommit_without_new_log(sd, base, present, clear_error_log=clear_error_log) == "empty":
        say("[tvc_state] po odcięciu logu brak zmian stanu — gist zostaje.")
        set_output("state_saved", "nochange")
        return
    tip = remote_tip(sd, branch)
    if tip != base:
        die(6, f"gist zmienił się przed ponowieniem bez logu ({base[:8]} -> {tip[:8]}) — NIE nadpisuję")
    ok, err = _push_ff(sd, branch, base)
    if ok:
        say(f"[tvc_state] stan zapisany do gista bez nowego last_cycle.log: {len(present)} plików, pozycji {new_n}.")
        set_output("state_saved", "yes")
        return
    kind = classify_push_failure(err)
    die(6, f"push nie przeszedł (klasa={kind}), tip bez zmian {base[:8]} — NIE nadpisuję")


def _clone_tip(url: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    git(Path.cwd(), "clone", "--quiet", "--depth", "1", url, str(dest), auth=True)


def _dir_has_db(path: Path) -> bool:
    return (path / DB).is_file() and db_ok(path / DB)


def cmd_rotate(a: argparse.Namespace) -> None:
    """Kopiuje AKTUALNY tip źródła do nowego sekretnego gista. Źródła nie rusza."""
    offline = os.environ.get("TVC_STATE_NEW_GIST_URL") or ""
    if not offline:
        try:
            chosen = select_active_gist(_list_own_gists())
        except RuntimeError:
            die(2, "więcej niż jeden sekretny gist z opisem aktywnego stanu — nie zgaduję")
        if chosen:
            mask_secret(chosen)
            probe = Path(tempfile.mkdtemp(prefix="tvc-probe-"))
            try:
                _clone_tip(f"https://gist.github.com/{chosen}.git", probe / "g")
                if _dir_has_db(probe / "g"):
                    n = positions_count(probe / "g" / DB)
                    say(f"[tvc_state] aktywny gist już ma bazę ({n} pozycji). "
                        "Nic nie tworzę. Stary gist nietknięty.")
                    _rotate_instructions()
                    return
            finally:
                shutil.rmtree(probe, ignore_errors=True)
            new_id = chosen
            say("[tvc_state] aktywny gist nie ma bazy — wgrywam aktualny tip.")
        else:
            created = _api("POST", "/gists", {
                "description": ACTIVE_GIST_DESCRIPTION,
                "public": False,
                "files": {
                    "README.md": {
                        "content": (
                            "TVC Fusion private state. Current tip only. Do not edit by hand.\n"
                        ),
                    },
                },
            })
            new_id = str(created.get("id") or "")
            mask_secret(new_id)
            if not re.fullmatch(r"[0-9a-fA-F]{8,64}", new_id):
                die(2, "API nie zwróciło identyfikatora nowego gista")
            say(f"[tvc_state] utworzony sekretny gist. Opis: {ACTIVE_GIST_DESCRIPTION}")
        new_url = f"https://gist.github.com/{new_id}.git"
    else:
        new_url = offline
        say("[tvc_state] cel rotacji z TVC_STATE_NEW_GIST_URL (test).")

    os.environ["TVC_STATE_USE_SECRET_ONLY"] = "1"
    source_url = gist_url()
    source_tip_before = None
    src = Path(a.state_dir)
    _clone_tip(source_url, src)
    source_tip_before = git(src, "rev-parse", "HEAD").stdout.strip()
    if not _dir_has_db(src):
        die(4, "źródło nie ma poprawnej bazy — nic nie kopiuję")
    n = positions_count(src / DB)
    names = [name for name in STATE_FILES + [MANIFEST] if (src / name).is_file() and name != "last_cycle.log"]
    if DB not in names or MANIFEST not in names:
        die(4, "źródło nie ma manifestu — nic nie kopiuję")

    dest = Path(tempfile.mkdtemp(prefix="tvc-dest-"))
    try:
        _clone_tip(new_url, dest / "g")
        repo = dest / "g"
        for name in STATE_FILES + [MANIFEST, "last_cycle.log", "README.md"]:
            target = repo / name
            if name in names:
                shutil.copy2(src / name, target)
            elif target.exists() and name in ("last_cycle.log", "README.md"):
                git(repo, "rm", "-q", "-f", "--ignore-unmatch", name)
        git(repo, "config", "user.name", "tvc-autopilot")
        git(repo, "config", "user.email", "autopilot@tvcfusion.local")
        git(repo, "add", "--", *names)
        if git(repo, "diff", "--cached", "--quiet", check=False).returncode != 0:
            git(repo, "commit", "-q", "-m",
                f"state tip {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
                f"positions {n}")
            branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", auth=True)
        say(f"[tvc_state] tip skopiowany: {len(names)} plików, pozycji {n}.")
    finally:
        shutil.rmtree(dest, ignore_errors=True)

    # Źródło nie mogło się ruszyć od naszego klonu — i na pewno nie przez nas.
    os.environ["TVC_STATE_USE_SECRET_ONLY"] = "1"
    check = Path(tempfile.mkdtemp(prefix="tvc-src-check-"))
    try:
        _clone_tip(source_url, check / "g")
        after = git(check / "g", "rev-parse", "HEAD").stdout.strip()
    finally:
        shutil.rmtree(check, ignore_errors=True)
    if after != source_tip_before:
        die(6, "tip źródła zmienił się w trakcie kopiowania — nowego gista nie uznaję za jedyny")
    say("[tvc_state] stary gist nietknięty.")
    _rotate_instructions()


def _rotate_instructions() -> None:
    say("Gotowe.")
    say(f"Opis gista: {ACTIVE_GIST_DESCRIPTION}")
    say("Gdzie go znaleźć: https://gist.github.com/ → Twoje gisty, filtr sekretnych. Szukaj tego opisu.")
    say("Autopilot sam wybierze ten gist po opisie. Sekret TVC_STATE_GIST_ID nie musi się zmienić.")
    say("Nie wklejaj identyfikatora do repo, issue ani logu.")


def main() -> None:
    _register_secrets()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull")
    p.add_argument("--state-dir", required=True)
    p.add_argument("--no-skip-worktree", action="store_true")
    p.set_defaults(fn=cmd_pull)
    k = sub.add_parser("pull-keep")
    k.add_argument("--state-dir", required=True)
    k.add_argument("--keep", required=True, choices=("bots", "autopilot"))
    k.add_argument("--no-skip-worktree", action="store_true")
    k.set_defaults(fn=cmd_pull_keep)
    q = sub.add_parser("push")
    q.add_argument("--state-dir", required=True)
    q.add_argument("--logs-dir")
    q.add_argument("--clear-error-log", action="store_true",
                   help="Drop paper_northstar_last_error.log after a successful Paper/Northstar cycle")
    q.set_defaults(fn=cmd_push)
    d = sub.add_parser("push-log")
    d.add_argument("--state-dir", required=True)
    d.add_argument("--log-file", required=True)
    d.add_argument("--log-name", default=DEFAULT_ERROR_LOG)
    d.set_defaults(fn=cmd_push_log)
    r = sub.add_parser("rotate")
    r.add_argument("--state-dir", required=True)
    r.set_defaults(fn=cmd_rotate)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
