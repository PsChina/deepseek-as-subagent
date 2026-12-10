"""Hardened host-existence probes for Antigravity, Codex, and Claude Code."""
from __future__ import annotations

import http.client
import json
import logging
import os
import sqlite3
import stat
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

from . import session_io, windows_host_evidence

logger = logging.getLogger(__name__)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_SQLITE_STEPS = 500_000


def _parse_url_parts(raw: str) -> tuple[urllib.parse.ParseResult, int] | None:
    try:
        parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
        port = parsed.port
    except ValueError:
        return None
    if port is None or not (1 <= port <= 65535):
        return None
    return parsed, port


def _has_forbidden_url_parts(parsed: urllib.parse.ParseResult) -> bool:
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return True
    return any((parsed.path.strip("/"), parsed.params, parsed.query, parsed.fragment))


def parse_loopback_endpoint(addr: str) -> tuple[str, int] | None:
    """Validate an explicit loopback HTTP host:port without creds or fragments."""
    raw = addr.strip()
    if not raw:
        return None
    result = _parse_url_parts(raw)
    if result is None:
        return None
    parsed, port = result
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in _LOOPBACK_HOSTS or _has_forbidden_url_parts(parsed):
        return None
    return host, port


def _parse_json_dict(raw: bytes) -> dict | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, ValueError):
        return None


def _antigravity_post(
    addr: str, token: str, method: str, payload: dict, *, timeout: float = 2.5,
) -> tuple[int, dict | None]:
    endpoint, csrf = parse_loopback_endpoint(addr), token.strip()
    if endpoint is None or not csrf:
        return 0, None
    host, port = endpoint
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
        "Connection": "close",
    }
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", f"/product.v1.ConversationService/{method}", body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024 if resp.status == 200 else 65_536)
        return resp.status, _parse_json_dict(raw)
    except (http.client.HTTPException, OSError, TimeoutError, ValueError) as error:
        logger.debug("antigravity RPC failed method=%s category=%s", method, type(error).__name__)
        return 0, None
    finally:
        conn.close()


def _verdict_from_response(status: int, body: dict | None) -> str:
    if status == 200 and isinstance(body, dict) and "code" not in body:
        return "alive"
    if status == 404 and isinstance(body, dict) and body.get("code") == "not_found":
        return "deleted"
    return "unknown"


def _antigravity_ready(addr: str, token: str) -> bool:
    return parse_loopback_endpoint(addr) is not None and bool(token.strip())


def _remaining_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return 2.5
    remaining = deadline - time.monotonic()
    return None if remaining <= 0 else min(2.5, max(0.2, remaining))


def probe_antigravity_batch(
    cids: set[str], addr: str, token: str, *, deadline: float | None = None,
) -> dict[str, str]:
    """Probe Antigravity conversations using direct no-redirect HTTP connections."""
    if not cids:
        return {}
    if not _antigravity_ready(addr, token):
        return {cid: "unknown" for cid in cids}
    outcomes: dict[str, str] = {}
    failures = 0
    for cid in sorted(cids):
        timeout = None if failures >= 2 else _remaining_timeout(deadline)
        if timeout is None:
            outcomes[cid] = "unknown"
            continue
        status, body = _antigravity_post(addr, token, "GetConversation", {"conversationId": cid}, timeout=timeout)
        failures = failures + 1 if status == 0 else 0
        outcomes[cid] = _verdict_from_response(status, body)
    return outcomes


def _page_matches(body: dict, unknown_cids: set[str]) -> tuple[set[str], str]:
    convs = body.get("conversations")
    found = {
        conv["id"] for conv in (convs if isinstance(convs, list) else ())
        if isinstance(conv, dict) and isinstance(conv.get("id"), str) and conv["id"] in unknown_cids
    }
    token = body.get("nextPageToken")
    return found, token if isinstance(token, str) else ""


def _list_conversations_page(addr: str, token: str, page_token: str, timeout: float) -> dict | None:
    payload: dict[str, object] = {"pageSize": 100, "includeArchived": True}
    if page_token:
        payload["pageToken"] = page_token
    status, body = _antigravity_post(addr, token, "ListConversations", payload, timeout=timeout)
    return body if (status == 200 and isinstance(body, dict)) else None


def backfill_antigravity(unknown_cids: set[str], addr: str, token: str, *, deadline: float | None = None) -> set[str]:
    if not unknown_cids or not _antigravity_ready(addr, token):
        return set()
    matched: set[str] = set()
    page_token = ""
    for _ in range(5):
        timeout = _remaining_timeout(deadline)
        body = _list_conversations_page(addr, token, page_token, timeout) if timeout is not None else None
        if body is None:
            break
        page_hits, page_token = _page_matches(body, unknown_cids)
        matched.update(page_hits)
        if matched == unknown_cids or not page_token:
            break
    return matched


def _sidecars_safe(db: Path) -> bool:
    for suffix in ("-wal", "-shm"):
        sidecar = db.with_name(f"{db.name}{suffix}")
        try:
            os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not windows_host_evidence.host_regular(sidecar):
            return False
    return True


_ALLOWED_SQLITE_READS = frozenset({
    ("sqlite_master", "type"),
    ("sqlite_master", "name"),
    ("sqlite_schema", "type"),
    ("sqlite_schema", "name"),
    ("threads", "id"),
})


def _sqlite_authorizer(
    action: int, arg1: str | None, arg2: str | None, dbname: str | None, source: str | None,
) -> int:
    if source is not None:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and dbname == "main" and (arg1, arg2) in _ALLOWED_SQLITE_READS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _fetch_codex_thread_ids(con: sqlite3.Connection, cids: list[str], found: set[str]) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone()
    if row is None:
        return False
    for offset in range(0, len(cids), 500):
        chunk = cids[offset : offset + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = con.execute(f"SELECT id FROM threads WHERE id IN ({placeholders})", chunk).fetchall()
        found.update(item[0] for item in rows if item and isinstance(item[0], str))
    return True


def _query_codex_db(db: Path, cids: list[str]) -> tuple[set[str], bool]:
    if not windows_host_evidence.host_regular(db) or not _sidecars_safe(db):
        return set(), False
    found: set[str] = set()
    budget = [0]

    def _progress() -> int:
        budget[0] += 1000
        return 1 if budget[0] > _MAX_SQLITE_STEPS else 0

    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1.0)) as con:
            con.execute("PRAGMA trusted_schema = OFF")
            con.execute("PRAGMA query_only = ON")
            con.set_authorizer(_sqlite_authorizer)
            con.set_progress_handler(_progress, 1000)
            return found, _fetch_codex_thread_ids(con, cids, found)
    except (sqlite3.Error, OSError):
        return found, False


def _codex_sqlite_ids(codex_dir: Path, cids: set[str]) -> tuple[set[str], bool]:
    try:
        dbs = sorted(p for p in codex_dir.iterdir() if p.match("state_*.sqlite")) if cids else []
    except OSError:
        return set(), False
    if not dbs:
        return set(), True
    found, all_ok, cid_list = set(), True, sorted(cids)
    for db in dbs:
        db_found, ok = _query_codex_db(db, cid_list)
        found.update(db_found)
        all_ok = all_ok and ok
    return found, all_ok


def _scan_rollout_dir(folder: Path, needles: list[tuple[str, str, str]], found: set[str], target_count: int) -> bool:
    scan_ok = True

    def _on_err(_err: OSError) -> None:
        nonlocal scan_ok
        scan_ok = False

    for root, dirs, files in os.walk(folder, onerror=_on_err, followlinks=False):
        if os.name == "nt":
            if not windows_host_evidence.safe_walk_dirs(Path(root), dirs):
                scan_ok = False
        for name in files:
            for mid, prefix, cid in needles:
                if cid not in found and (mid in name or name.startswith(prefix)):
                    found.add(cid)
            if len(found) == target_count:
                return scan_ok
    return scan_ok


def _codex_rollout_matches(codex_dir: Path, cids: set[str]) -> tuple[set[str], bool]:
    if not cids:
        return set(), True
    needles = [(f"-{cid}.", f"{cid}.", cid) for cid in cids]
    found: set[str] = set()
    scan_ok = True
    for name in ("sessions", "archived_sessions"):
        folder = codex_dir / name
        try:
            os.lstat(folder)
        except FileNotFoundError:
            continue
        except OSError:
            scan_ok = False
            continue
        if not windows_host_evidence.host_directory(folder):
            scan_ok = False
            continue
        if not _scan_rollout_dir(folder, needles, found, len(cids)):
            scan_ok = False
    return found, scan_ok


def probe_codex_batch(cids: set[str], codex_dir: Path) -> dict[str, str]:
    """Check Codex sqlite & rollout files fail-safely (symlinks/errors -> unknown)."""
    if not cids:
        return {}
    if not windows_host_evidence.host_directory(codex_dir) or not windows_host_evidence.host_directory(codex_dir / "sessions"):
        return {cid: "unknown" for cid in cids}
    found_db, sqlite_ok = _codex_sqlite_ids(codex_dir, cids)
    remaining = cids - found_db
    found_files, scan_ok = _codex_rollout_matches(codex_dir, remaining) if remaining else (set(), True)
    alive = found_db | found_files
    fallback = "deleted" if (sqlite_ok and scan_ok) else "unknown"
    return {cid: ("alive" if cid in alive else fallback) for cid in cids}


def _list_claude_projects(projects: Path) -> tuple[list[Path], bool]:
    if not windows_host_evidence.host_directory(projects):
        return [], False
    try:
        entries = list(projects.iterdir())
    except OSError:
        return [], False
    proj_dirs: list[Path] = []
    scan_ok = True
    for entry in entries:
        kind = windows_host_evidence.project_entry(entry)
        if kind == "unsafe":
            scan_ok = False
        elif kind == "directory":
            proj_dirs.append(entry)
    return proj_dirs, scan_ok


def _claude_cid_state(cid: str, proj_dirs: list[Path], scan_ok: bool) -> str:
    errored = False
    for proj in proj_dirs:
        try:
            info = os.lstat(proj / f"{cid}.jsonl")
            if stat.S_ISREG(info.st_mode):
                return "alive"
            errored = True
        except FileNotFoundError:
            continue
        except OSError:
            errored = True
    return "unknown" if (errored or not scan_ok) else "deleted"


def probe_claude_batch(cids: set[str], claude_dir: Path) -> dict[str, str]:
    """Check Claude projects/*/<session>.jsonl fail-safely."""
    if not cids:
        return {}
    if not windows_host_evidence.host_directory(claude_dir):
        return {cid: "unknown" for cid in cids}
    proj_dirs, scan_ok = _list_claude_projects(claude_dir / "projects")
    if not scan_ok and not proj_dirs:
        return {cid: "unknown" for cid in cids}
    return {cid: _claude_cid_state(cid, proj_dirs, scan_ok) for cid in cids}
