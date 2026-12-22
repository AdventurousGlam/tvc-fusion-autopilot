#!/usr/bin/env python3
"""Odczyt i merge-safe PATCH bots_journal.json. Token nigdy nie jest drukowany."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

GIST_FILE = "bots_journal.json"


def _token():
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("TVC_BOTS_GIST_TOKEN") or "").strip()


def gist_id():
    return (os.environ.get("TVC_BOTS_JOURNAL_GIST_ID") or "").strip()


def _api(method, url, body=None):
    token = _token()
    if not token:
        raise RuntimeError("brak GITHUB_TOKEN")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "tvc-bots-journal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub HTTP {e.code}") from None


def fetch_journal() -> dict | None:
    gid = gist_id()
    if not gid:
        return None
    data = _api("GET", f"https://api.github.com/gists/{gid}")
    files = data.get("files") or {}
    meta = files.get(GIST_FILE) or {}
    content = meta.get("content")
    if meta.get("truncated") and meta.get("raw_url"):
        req = urllib.request.Request(meta["raw_url"], headers={"User-Agent": "tvc-bots-journal"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read().decode()
    if not content:
        return {"schema": "tvc.bots_journal.v1", "bots": [], "open_positions": [], "closed_trades": []}
    return json.loads(content)


def push_journal(view: dict) -> str:
    gid = gist_id()
    if not gid:
        return "dry-run"
    body = json.dumps(view, ensure_ascii=False, indent=1)
    _api("PATCH", f"https://api.github.com/gists/{gid}", {"files": {GIST_FILE: {"content": body}}})
    return "pushed"
