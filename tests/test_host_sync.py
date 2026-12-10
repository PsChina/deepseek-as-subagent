"""Tests for zero-false-positive host-synced DeepSeek session deletion."""
from __future__ import annotations

import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from deepseek_mcp import (
    agent_loop,
    server,
    session_api,
    session_host_probes,
    session_io,
    session_lease,
    windows_host_evidence,
    session_host_sync,
    session_runner,
    session_store,
)
from deepseek_mcp.config import Config


class _MockAntigravityServer:
    def __init__(self, conversations: dict[str, dict], statuses: dict[str, tuple[int, dict]] | None = None) -> None:
        self.conversations = conversations
        self.statuses = statuses or {}
        self.calls: list[tuple[str, dict]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                if self.headers.get("x-antigravity-csrf-token") != "csrf-secret":
                    self._reply(403, {"code": "permission_denied"})
                    return
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                method = self.path.rsplit("/", 1)[-1]
                outer.calls.append((method, body))
                if method == "GetConversation":
                    cid = body.get("conversationId", "")
                    if cid in outer.statuses:
                        code, payload = outer.statuses[cid]
                        self._reply(code, payload)
                    elif cid in outer.conversations:
                        self._reply(200, outer.conversations[cid])
                    else:
                        self._reply(404, {"code": "not_found", "message": "not found"})
                    return
                if method == "ListConversations":
                    items = [outer.conversations[k] for k in sorted(outer.conversations)]
                    token = body.get("pageToken", "")
                    if not token and len(items) > 1:
                        self._reply(200, {"conversations": items[:1], "nextPageToken": "page-2"})
                    elif token == "page-2":
                        self._reply(200, {"conversations": items[1:]})
                    else:
                        self._reply(200, {"conversations": items})
                    return
                self._reply(404, {"code": "unimplemented"})

            def _reply(self, code: int, payload: dict) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addr = f"127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockAntigravityServer":
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


@unittest.skipIf(os.name == "nt", "legacy POSIX fixture and symlink semantics; see WindowsHostSyncTests")
class HostSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        self.codex_dir = self.root / "codex_home"
        self.claude_dir = self.root / "claude_home"
        (self.codex_dir / "sessions" / "2026" / "04" / "12").mkdir(parents=True)
        (self.codex_dir / "archived_sessions").mkdir(parents=True)
        (self.claude_dir / "projects" / "proj-a").mkdir(parents=True)
        patch_dir = patch.object(session_store, "SESSIONS_DIRECTORY", self.sessions)
        patch_dir.start()
        self.addCleanup(patch_dir.stop)
        was_enabled = session_store.enabled()
        session_store.enable()
        self.addCleanup(lambda: session_store.enable() if was_enabled else session_store.disable())

    def _seed(self, sid: str, cid: str, host_kind: str, updated_at: float) -> None:
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        session_store.save(
            self.workspace,
            {"session_id": sid, "conversation_id": cid, "host_kind": host_kind, "updated_at": updated_at, "status": "completed"},
            msgs,
        )

    def test_antigravity_sync_preserves_active_archived_and_uncertain_and_deletes_not_found(self) -> None:
        now = time.time()
        old = now - 3600
        c_active = "ag-active-1111"
        c_archived = "ag-archiv-2222"
        c_deleted = "ag-delete-3333"
        c_err500 = "ag-err500-4444"
        c_err404 = "ag-err404-5555"
        c_unknown_backfill = "ag-backfl-6666"
        c_codex_other = "cdx-other-7777"
        c_unknown_orphan = "unk-orpha-8888"

        self._seed("111111111111", c_active, "antigravity", old)
        self._seed("222222222222", c_archived, "antigravity", old)
        self._seed("333333333333", c_deleted, "antigravity", old)
        self._seed("444444444444", c_err500, "antigravity", old)
        self._seed("555555555555", c_err404, "antigravity", old)
        self._seed("666666666666", c_unknown_backfill, "unknown", old)
        self._seed("777777777777", c_codex_other, "codex", old)
        self._seed("888888888888", c_unknown_orphan, "unknown", old)
        session_host_sync.register_host_conversation("antigravity", c_deleted, sessions_root=self.sessions, now=old)

        convs = {
            c_active: {"id": c_active, "annotations": {}},
            c_archived: {"id": c_archived, "annotations": {"archived": True}},
            c_unknown_backfill: {"id": c_unknown_backfill, "annotations": {}},
        }
        statuses = {
            c_err500: (500, {"code": "internal"}),
            c_err404: (404, {"code": "unavailable"}),  # 404 without code=not_found -> fail-safe
        }
        with _MockAntigravityServer(convs, statuses) as srv:
            res = session_host_sync.sync_deleted_conversations(
                self.sessions, set(), hosts=("antigravity",), now=now,
                antigravity_addr=srv.addr, antigravity_token="csrf-secret",
                codex_dir=self.codex_dir, claude_dir=self.claude_dir,
            )

        self.assertEqual(res["deleted_conversations"], [c_deleted])
        self.assertEqual(res["deleted_sessions"], 1)
        self.assertIsNone(session_store.load_meta(self.workspace, "333333333333"))
        for alive_sid in ("111111111111", "222222222222", "444444444444", "555555555555", "666666666666", "777777777777", "888888888888"):
            self.assertIsNotNone(session_store.load_meta(self.workspace, alive_sid), alive_sid)
        reg = session_host_sync._load_registry(self.sessions.parent / "host-conversations.json")
        self.assertNotIn(c_deleted, reg["antigravity"])
        self.assertIn(c_unknown_backfill, reg["antigravity"])

    def test_antigravity_rejects_non_loopback_address(self) -> None:
        now = time.time()
        self._seed("111111111111", "ag-remote-1111", "antigravity", now - 3600)
        res = session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("antigravity",), now=now,
            antigravity_addr="example.com:60417", antigravity_token="csrf-secret",
            codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(res["deleted_conversations"], [])
        self.assertIsNotNone(session_store.load_meta(self.workspace, "111111111111"))

    def test_codex_sync_preserves_active_archived_sqlite_and_corrupt_db(self) -> None:
        now = time.time()
        old = now - 3600
        c_roll_active = "019d0000-0000-7000-8000-000000000001"
        c_roll_arch = "019d0000-0000-7000-8000-000000000002"
        c_db_active = "019d0000-0000-7000-8000-000000000003"
        c_db_arch = "019d0000-0000-7000-8000-000000000004"
        c_deleted = "019d0000-0000-7000-8000-000000000005"
        c_ag_other = "ag-other-9999"

        (self.codex_dir / "sessions" / "2026" / "04" / "12" / f"rollout-2026-{c_roll_active}.jsonl").write_text("{}\n")
        (self.codex_dir / "archived_sessions" / f"rollout-2026-{c_roll_arch}.jsonl.zst").write_bytes(b"zst")
        db_path = self.codex_dir / "state_5.sqlite"
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0)")
        con.execute("INSERT INTO threads (id, archived) VALUES (?, 0)", (c_db_active,))
        con.execute("INSERT INTO threads (id, archived) VALUES (?, 1)", (c_db_arch,))
        con.commit()
        con.close()

        self._seed("111111111111", c_roll_active, "codex", old)
        self._seed("222222222222", c_roll_arch, "codex", old)
        self._seed("333333333333", c_db_active, "unknown", old)  # backfilled to codex
        self._seed("444444444444", c_db_arch, "codex", old)
        self._seed("555555555555", c_deleted, "codex", old)
        self._seed("666666666666", c_ag_other, "antigravity", old)

        res = session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("codex",), now=now,
            antigravity_addr="", antigravity_token="", codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(res["deleted_conversations"], [c_deleted])
        self.assertIsNone(session_store.load_meta(self.workspace, "555555555555"))
        for keep in ("111111111111", "222222222222", "333333333333", "444444444444", "666666666666"):
            self.assertIsNotNone(session_store.load_meta(self.workspace, keep), keep)

        # Corrupt sqlite fails safe and prevents deleting an otherwise absent codex thread.
        self._seed("777777777777", "019d0000-0000-7000-8000-000000000007", "codex", old)
        db_path.write_bytes(b"not-a-sqlite-file")
        res2 = session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("codex",), now=now,
            antigravity_addr="", antigravity_token="", codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(res2["deleted_conversations"], [])
        self.assertIsNotNone(session_store.load_meta(self.workspace, "777777777777"))

    def test_claude_sync_and_safety_guards_and_dry_run(self) -> None:
        now = time.time()
        old = now - 3600
        c_alive = "claude-alive-1111"
        c_deleted = "claude-deltd-2222"
        c_fresh = "claude-fresh-3333"
        c_current = "claude-curnt-4444"
        c_live_sid = "claude-lives-5555"
        c_ambig = "claude-ambig-6666"
        c_backfill = "claude-bkfil-7777"
        c_conflict = "split-host-8888"

        (self.claude_dir / "projects" / "proj-a" / f"{c_alive}.jsonl").write_text("{}\n")
        (self.claude_dir / "projects" / "proj-a" / f"{c_backfill}.jsonl").write_text("{}\n")
        self._seed("111111111111", c_alive, "claude", old)
        self._seed("222222222222", c_deleted, "claude", old)
        self._seed("333333333333", c_fresh, "claude", now - 10)  # inside 60s grace window
        self._seed("444444444444", c_current, "claude", old)
        self._seed("555555555555", c_live_sid, "claude", old)
        self._seed("666666666666", c_ambig, "unknown", old)
        self._seed("777777777777", c_backfill, "unknown", old)
        self._seed("888888888888", c_conflict, "claude", old)
        self._seed("999999999999", c_conflict, "codex", old)
        # Ambiguous cid present under two hosts in registry must never be deleted.
        session_host_sync.register_host_conversation("claude", c_ambig, sessions_root=self.sessions, now=old)
        session_host_sync.register_host_conversation("codex", c_ambig, sessions_root=self.sessions, now=old)

        preview = session_host_sync.sync_deleted_conversations(
            self.sessions, {"555555555555"}, hosts=("claude",), current_conversation_id=c_current,
            dry_run=True, now=now, antigravity_addr="", antigravity_token="",
            codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(preview["deleted_conversations"], [c_deleted])
        self.assertIsNotNone(session_store.load_meta(self.workspace, "222222222222"))

        real = session_host_sync.sync_deleted_conversations(
            self.sessions, {"555555555555"}, hosts=("claude",), current_conversation_id=c_current,
            dry_run=False, now=now, antigravity_addr="", antigravity_token="",
            codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(real["deleted_conversations"], [c_deleted])
        self.assertIsNone(session_store.load_meta(self.workspace, "222222222222"))
        for keep in ("111111111111", "333333333333", "444444444444", "555555555555", "666666666666", "777777777777", "888888888888", "999999999999"):
            self.assertIsNotNone(session_store.load_meta(self.workspace, keep), keep)

    def test_cli_hooks_and_codex_env_origin_fallback(self) -> None:
        now = time.time()
        self._seed("111111111111", "claude-old-missing", "claude", now - 3600)
        ag_buf = io.StringIO()
        with patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), \
             patch.object(sys, "stdin", io.StringIO(json.dumps({"conversationId": "ag-hook-123456"}))), \
             patch.object(sys, "stdout", ag_buf):
            rc = session_host_sync.cli_main(["--from-antigravity-hook", "--sessions-dir", str(self.sessions)])
        self.assertEqual(rc, 0)
        self.assertEqual(ag_buf.getvalue().strip(), "{}")
        reg = session_host_sync._load_registry(self.sessions.parent / "host-conversations.json")
        self.assertIn("ag-hook-123456", reg["antigravity"])
        status = json.loads((self.sessions.parent / "host-sync-status.json").read_text(encoding="utf-8"))
        self.assertFalse(status["antigravity_env_present"])

        cl_buf = io.StringIO()
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_dir)}), \
             patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "claude-new-9999"}))), \
             patch.object(sys, "stdout", cl_buf):
            rc2 = session_host_sync.cli_main(["--from-claude-hook", "--sessions-dir", str(self.sessions)])
        self.assertEqual(rc2, 0)
        self.assertEqual(cl_buf.getvalue().strip(), "{}")
        self.assertIsNone(session_store.load_meta(self.workspace, "111111111111"))

        with patch.dict(os.environ, {
            "CODEX_THREAD_ID": "019d0000-0000-7000-8000-000000000099",
            "ANTIGRAVITY_CONVERSATION_ID": "", "ANTIGRAVITY_LS_ADDRESS": "", "CLAUDE_SESSION_ID": "",
        }):
            origin = session_runner.make_origin()
        self.assertEqual(origin.conversation_id, "019d0000-0000-7000-8000-000000000099")
        self.assertEqual(origin.host_kind, "codex")
        self.assertEqual(session_host_sync.infer_host_kind("Antigravity"), "antigravity")
        self.assertEqual(session_host_sync.infer_host_kind("claude-code"), "claude")

    def test_cross_host_resume_does_not_corrupt_host_kind_or_delete_live_session(self) -> None:
        now = time.time()
        old = now - 3600
        cfg = Config("sk-test", self.workspace, allowed_tools=["Read"])
        was_dir = session_store.scope_directory(self.workspace, create=True)
        assert was_dir is not None

        # Path 1: Antigravity session resumed in Claude without new conversation_id keeps antigravity host_kind.
        cid_ag = "ag-keep-cross-1111"
        sid1 = "aaaaaaaaaaaa"
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        session_store.save(self.workspace, {
            "session_id": sid1, "conversation_id": cid_ag, "host_kind": "antigravity",
            "capability": "readonly", "updated_at": old, "status": "completed",
        }, msgs)
        claude_ctx = SimpleNamespace(session=SimpleNamespace(
            client_params=SimpleNamespace(clientInfo=SimpleNamespace(name="claude-code"))
        ))
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "", "ANTIGRAVITY_LS_ADDRESS": "", "CODEX_THREAD_ID": "", "CLAUDE_SESSION_ID": ""}), \
             patch.object(session_api, "load_recovery_config", return_value=cfg), \
             patch.object(agent_loop, "run_agent", return_value={"final_message": "ok", "turns_used": 1, "tool_calls": 0, "tokens": {"prompt": 1, "completion": 1, "total": 2}, "duration_seconds": 0.1, "bash": {}, "mutations": []}):
            async def _fake_del(_msg, _ctx, _prof, _model, _c):
                return session_runner.run_agent("next", cfg)["final_message"]
            import asyncio
            asyncio.run(session_api._resume_session(
                _fake_del, None, cfg, sid1, "next", "flash", "", True, claude_ctx, "readonly",
            ))
        meta1 = session_store.load_meta(self.workspace, sid1)
        assert meta1 is not None
        self.assertEqual(meta1["conversation_id"], cid_ag)
        self.assertEqual(meta1["host_kind"], "antigravity")

        # Path 2: Claude session resumed by unknown client with new conversation_id drops claude host_kind.
        sid2 = "bbbbbbbbbbbb"
        session_store.save(self.workspace, {
            "session_id": sid2, "conversation_id": "claude-orig-2222", "host_kind": "claude",
            "capability": "readonly", "updated_at": old, "status": "completed",
        }, msgs)
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "", "ANTIGRAVITY_LS_ADDRESS": "", "CODEX_THREAD_ID": "", "CLAUDE_SESSION_ID": ""}), \
             patch.object(session_api, "load_recovery_config", return_value=cfg), \
             patch.object(agent_loop, "run_agent", return_value={"final_message": "ok", "turns_used": 1, "tool_calls": 0, "tokens": {"prompt": 1, "completion": 1, "total": 2}, "duration_seconds": 0.1, "bash": {}, "mutations": []}):
            import asyncio
            asyncio.run(session_api._resume_session(
                _fake_del, None, cfg, sid2, "next", "flash", "cursor-new-3333", True, None, "readonly",
            ))
        meta2 = session_store.load_meta(self.workspace, sid2)
        assert meta2 is not None
        self.assertEqual(meta2["conversation_id"], "cursor-new-3333")
        self.assertEqual(meta2["host_kind"], "unknown")

        # Running Codex+Claude sync with aged timestamps must keep BOTH sessions alive.
        os.utime(was_dir / f"{sid1}.meta.json", (old, old))
        for sid_keep, cid_keep, hk in ((sid1, cid_ag, "antigravity"), (sid2, "cursor-new-3333", "unknown")):
            m = session_store.load_meta(self.workspace, sid_keep)
            assert m is not None
            m["updated_at"] = old
            session_store.save(self.workspace, m, msgs)
        res = session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("codex", "claude"), now=now,
            antigravity_addr="", antigravity_token="", codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(res["deleted_conversations"], [])
        self.assertIsNotNone(session_store.load_meta(self.workspace, sid1))
        self.assertIsNotNone(session_store.load_meta(self.workspace, sid2))

    def test_redirect_no_follow_endpoint_validation_and_symlinks_fail_safe(self) -> None:
        self.assertIsNone(session_host_probes.parse_loopback_endpoint("127.0.0.1:0"))
        self.assertIsNone(session_host_probes.parse_loopback_endpoint("http://@127.0.0.1:8080"))
        self.assertIsNone(session_host_probes.parse_loopback_endpoint("127.0.0.1:8080#frag"))

        sink_hits: list[str] = []

        class SinkHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                sink_hits.append(self.headers.get("x-antigravity-csrf-token") or "none")
                self.send_response(200)
                self.end_headers()

        sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
        threading.Thread(target=sink.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (sink.shutdown(), sink.server_close()))

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{sink.server_port}/steal")
                self.end_headers()

        redir = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        threading.Thread(target=redir.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (redir.shutdown(), redir.server_close()))

        now = time.time()
        self._seed("111111111111", "ag-redir-1111", "antigravity", now - 3600)
        res = session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("antigravity",), now=now,
            antigravity_addr=f"127.0.0.1:{redir.server_port}", antigravity_token="csrf-secret",
            codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        self.assertEqual(sink_hits, [])
        self.assertEqual(res["hosts"]["antigravity"]["unknown"], 1)  # type: ignore[index]
        self.assertIsNotNone(session_store.load_meta(self.workspace, "111111111111"))

        # Codex symlinked -wal & VIEW threads must fail safe as unknown.
        db_path = self.codex_dir / "state_5.sqlite"
        con = sqlite3.connect(db_path)
        con.execute("CREATE VIEW threads AS SELECT 'x' AS id")
        con.commit()
        con.close()
        self.assertEqual(session_host_probes.probe_codex_batch({"c-view-1111"}, self.codex_dir)["c-view-1111"], "unknown")

        # Symlinked claude project dir fails safe as unknown.
        link_proj = self.claude_dir / "projects" / "linked-proj"
        link_proj.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(session_host_probes.probe_claude_batch({"c-sym-2222"}, self.claude_dir)["c-sym-2222"], "unknown")

        # Malformed hook stdin writes error status while exiting 0 with {}.
        buf = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("{bad-json")), patch.object(sys, "stdout", buf):
            rc = session_host_sync.cli_main(["--from-antigravity-hook", "--sessions-dir", str(self.sessions)])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "{}")
        err_status = json.loads((self.sessions.parent / "host-sync-status.json").read_text(encoding="utf-8"))
        self.assertFalse(err_status["ok"])

        # Missing host dirs return unknown & stale registry entries older than 7 days get pruned.
        self.assertEqual(session_host_probes.probe_codex_batch({"missing-1111"}, self.root / "absent"), {"missing-1111": "unknown"})
        self.assertEqual(session_host_probes.probe_claude_batch({"missing-2222"}, self.root / "absent"), {"missing-2222": "unknown"})
        session_host_sync.register_host_conversation("codex", "stale-reg-9999", sessions_root=self.sessions, now=now - 10 * 86_400)
        session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=("claude",), now=now,
            antigravity_addr="", antigravity_token="", codex_dir=self.codex_dir, claude_dir=self.claude_dir,
        )
        reg = session_host_sync._load_registry(self.sessions.parent / "host-conversations.json")
        self.assertNotIn("stale-reg-9999", reg["codex"])

    def test_codex_sqlite_authorizer_blocks_disallowed_operations(self) -> None:
        normal_db = self.codex_dir / "state_normal.sqlite"
        with closing(sqlite3.connect(normal_db)) as con:
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
            con.execute("INSERT INTO threads (id, title) VALUES ('t1', 'secret')")
            con.commit()

        with closing(sqlite3.connect(f"{normal_db.as_uri()}?mode=ro", uri=True, timeout=1.0)) as ro:
            ro.execute("PRAGMA trusted_schema = OFF")
            ro.execute("PRAGMA query_only = ON")
            ro.set_authorizer(session_host_probes._sqlite_authorizer)
            self.assertEqual(
                ro.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone(),
                (1,),
            )
            self.assertEqual(
                ro.execute("SELECT id FROM threads WHERE id IN (?)", ["t1"]).fetchall(),
                [("t1",)],
            )
            for disallowed_sql in (
                "SELECT title FROM threads",
                "SELECT sql FROM sqlite_master",
                "PRAGMA table_info(threads)",
                "SELECT lower(id) FROM threads",
            ):
                with self.assertRaises(sqlite3.DatabaseError, msg=disallowed_sql):
                    ro.execute(disallowed_sql).fetchall()

        self.assertEqual(session_host_probes._query_codex_db(normal_db, ["t1", "missing"]), ({"t1"}, True))

        view_db = self.codex_dir / "state_view.sqlite"
        with closing(sqlite3.connect(view_db)) as con:
            con.execute("CREATE TABLE other (x TEXT)")
            con.execute("INSERT INTO other (x) VALUES ('t1')")
            con.execute("CREATE VIEW threads AS SELECT x AS id FROM other")
            con.commit()
        with closing(sqlite3.connect(f"{view_db.as_uri()}?mode=ro", uri=True, timeout=1.0)) as ro:
            ro.execute("PRAGMA trusted_schema = OFF")
            ro.execute("PRAGMA query_only = ON")
            ro.set_authorizer(session_host_probes._sqlite_authorizer)
            with self.assertRaises(sqlite3.DatabaseError):
                ro.execute("SELECT id FROM threads WHERE id IN (?)", ["t1"]).fetchall()
        self.assertEqual(session_host_probes._query_codex_db(view_db, ["t1"]), (set(), False))



class WindowsDeletionEvidenceTests(unittest.TestCase):
    def test_two_negative_scans_with_prior_positive_and_unknown_reset(self):
        seen = {}
        apply = windows_host_evidence._apply_one
        cid = "codex-thread-0001"
        self.assertEqual(apply(seen, cid, "deleted", 100), "unknown")
        self.assertEqual(apply(seen, cid, "alive", 200), "alive")
        self.assertEqual(apply(seen, cid, "deleted", 300), "unknown")
        self.assertEqual(apply(seen, cid, "deleted", 359), "unknown")
        self.assertEqual(apply(seen, cid, "unknown", 360), "unknown")
        self.assertEqual(apply(seen, cid, "deleted", 400), "unknown")
        self.assertEqual(apply(seen, cid, "deleted", 460), "deleted")
        self.assertEqual(apply(seen, cid, "alive", 461), "alive")
        self.assertEqual(apply(seen, cid, "deleted", 462), "unknown")


@unittest.skipUnless(os.name == "nt", "native Windows ACL and host-store acceptance")
class WindowsHostSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        self.codex = self.root / "codex"
        self.claude = self.root / "claude"
        for directory in (self.sessions, self.codex, self.codex / "sessions",
                          self.codex / "archived_sessions", self.claude,
                          self.claude / "projects", self.claude / "projects" / "project"):
            session_io.ensure_private_dir(directory, create=True)
        patcher = patch.object(session_store, "SESSIONS_DIRECTORY", self.sessions)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = time.time()

    def _seed(self, sid, cid, host, **extra):
        session_store.save(self.workspace, {"session_id": sid, "conversation_id": cid,
            "host_kind": host, "updated_at": self.now - 3600, "status": "completed",
            **extra}, [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            maintenance=False)

    def _sync(self, host, offset, **kwargs):
        return session_host_sync.sync_deleted_conversations(
            self.sessions, set(), hosts=(host,), now=self.now + offset,
            codex_dir=kwargs.pop("codex_dir", self.codex), claude_dir=self.claude,
            antigravity_addr=kwargs.pop("antigravity_addr", ""),
            antigravity_token=kwargs.pop("antigravity_token", ""), **kwargs)

    def _exists(self, sid):
        return session_store.load_meta(self.workspace, sid) is not None

    def test_codex_lifecycle_archive_and_unknown_preserved(self):
        gone, archived, unknown = "codex-delete-1111", "codex-archive-2222", "codex-unknown-3333"
        self._seed("111111111111", gone, "codex")
        self._seed("222222222222", archived, "codex")
        self._seed("333333333333", unknown, "codex")
        path = self.codex / "sessions" / f"rollout-{gone}.jsonl"
        archive = self.codex / "archived_sessions" / f"rollout-{archived}.jsonl.zst"
        session_io.atomic_write_bytes(path, b"{}")
        session_io.atomic_write_bytes(archive, b"archive")
        self.assertEqual(self._sync("codex", 0)["hosts"]["codex"]["alive"], 2)
        path.unlink()
        self.assertEqual(self._sync("codex", 61)["deleted_sessions"], 0)
        self.assertEqual(self._sync("codex", 122, dry_run=True)["deleted_sessions"], 1)
        self.assertTrue(self._exists("111111111111"))
        self.assertEqual(self._sync("codex", 123)["deleted_sessions"], 1)
        self.assertFalse(self._exists("111111111111"))
        self.assertTrue(self._exists("222222222222"))
        self.assertTrue(self._exists("333333333333"))

    def test_codex_database_and_corruption_fail_closed(self):
        cid = "codex-db-11111111"
        sid = "111111111111"
        self._seed(sid, cid, "codex")
        db = self.codex / "state_5.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO threads VALUES (?)", (cid,))
            conn.commit()
        self.assertEqual(self._sync("codex", 0)["hosts"]["codex"]["alive"], 1)
        db.write_bytes(b"corrupt")
        for offset in (61, 122):
            self.assertEqual(self._sync("codex", offset)["deleted_sessions"], 0)
        self.assertTrue(self._exists(sid))

    def test_other_local_store_cannot_inherit_deletion_witness(self):
        cid, sid = "codex-other-store-1111", "111111111111"
        self._seed(sid, cid, "codex")
        path = self.codex / "sessions" / f"{cid}.jsonl"
        session_io.atomic_write_bytes(path, b"{}")
        self._sync("codex", 0)
        other = self.root / "other-codex"
        session_io.ensure_private_dir(other, create=True)
        session_io.ensure_private_dir(other / "sessions", create=True)
        for offset in (61, 122, 183):
            self.assertEqual(self._sync("codex", offset, codex_dir=other)["deleted_sessions"], 0)
        self.assertTrue(self._exists(sid))

    def test_claude_live_lease_and_pending_effect_protection(self):
        cid = "claude-deleted-1111"
        sid, pending = "111111111111", "222222222222"
        self._seed(sid, cid, "claude")
        self._seed(pending, cid, "claude", pending_effect={"id": "tool1", "tool": "Edit"})
        path = self.claude / "projects" / "project" / f"{cid}.jsonl"
        session_io.atomic_write_bytes(path, b"{}")
        self._sync("claude", 0)
        path.unlink()
        self._sync("claude", 61)
        scope = session_store.scope_directory(self.workspace, create=False)
        with session_lease.acquire(scope, sid):
            self.assertEqual(self._sync("claude", 122)["deleted_sessions"], 0)
        self.assertTrue(self._exists(sid))
        self.assertEqual(self._sync("claude", 183)["deleted_sessions"], 1)
        self.assertFalse(self._exists(sid))
        self.assertTrue(self._exists(pending))

    def test_antigravity_authenticated_not_found_and_registry(self):
        cid, sid = "ag-deleted-1111", "111111111111"
        self._seed(sid, cid, "antigravity")
        self.assertTrue(session_host_sync.register_host_conversation(
            "antigravity", cid, sessions_root=self.sessions, now=self.now))
        registry, _, _ = session_host_sync._registry_paths(self.sessions)
        self.assertIn(cid, session_host_sync._load_registry(registry)["antigravity"])
        with _MockAntigravityServer({}) as srv:
            result = self._sync("antigravity", 0, antigravity_addr=srv.addr,
                                antigravity_token="csrf-secret")
        self.assertEqual(result["deleted_sessions"], 1)
        self.assertFalse(self._exists(sid))

    def test_windows_junction_prevents_negative_scan(self):
        import subprocess
        target = self.root / "outside"
        target.mkdir()
        link = self.codex / "sessions" / "linked"
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(lambda: link.rmdir() if link.exists() else None)
        cid = "codex-junction-1111"
        self.assertEqual(session_host_probes.probe_codex_batch({cid}, self.codex)[cid], "unknown")


if __name__ == "__main__":
    unittest.main()
