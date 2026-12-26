from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from deepseek_mcp import (
    context_compactor,
    host_diff,
    multimodal,
    session_api,
    session_store,
    session_trace,
    tools,
)
from deepseek_mcp.agent_loop import run_agent
from deepseek_mcp.config import Config
from deepseek_mcp.policy_engine import bind_task_contract

# Valid 1x1 transparent PNG
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\x0bIDATx\x9cc`\x00\x02\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeVisionHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    call_read_image: bool = True

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        self.requests.append(body)
        turn = len(self.requests) - 1
        if self.call_read_image and turn == 0:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-img-0",
                    "type": "function",
                    "function": {"name": "Read", "arguments": json.dumps({"path": "ui.png"})},
                }],
            }
            finish_reason = "tool_calls"
        else:
            message = {"role": "assistant", "content": "Vision inspection complete."}
            finish_reason = "stop"
        payload = {
            "id": f"chatcmpl-v-{turn}",
            "model": body.get("model", "deepseek-flash"),
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        }
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format: str, *_args) -> None:
        pass


class CodingToolEnhancementTests(unittest.TestCase):
    def test_read_numbered_with_offset_limit_and_plain_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "sample.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
            plain = tools._execute_read({"path": "sample.py"}, ws)
            self.assertEqual(plain, "line1\nline2\nline3\nline4\n")

            numbered = tools._execute_read(
                {"path": "sample.py", "offset": 1, "limit": 2, "numbered": True}, ws,
            )
            self.assertEqual(numbered, "[lines 2-3 of 4]\n   2 | line2\n   3 | line3")

    def test_edit_multi_edit_atomic_success_and_rollback_with_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            target = ws / "app.py"
            original = "def alpha():\n    return 1\n\ndef beta():\n    return 2\n"
            target.write_text(original, encoding="utf-8")

            ok = tools._execute_edit(
                {
                    "path": "app.py",
                    "edits": [
                        {"old_string": "return 1", "new_string": "return 10"},
                        {"old_string": "return 2", "new_string": "return 20"},
                    ],
                },
                ws,
            )
            self.assertIn("replaced 2 occurrence(s)", ok)
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "def alpha():\n    return 10\n\ndef beta():\n    return 20\n",
            )

            # Second edit fails (wrong indentation at line start) -> atomic rollback leaves file unchanged + provides line hint.
            before = target.read_text(encoding="utf-8")
            err = tools._execute_edit(
                {
                    "path": "app.py",
                    "edits": [
                        {"old_string": "return 10", "new_string": "return 99"},
                        {"old_string": "\n  return 20", "new_string": "\n  return 88"},
                    ],
                },
                ws,
            )
            self.assertTrue(err.startswith("ERROR:"))
            self.assertIn("Hint:", err)
            self.assertIn("5", err)
            self.assertEqual(target.read_text(encoding="utf-8"), before)

            # Fuzzy near-match hint when trimmed line differs slightly.
            fuzzy_err = tools._execute_edit(
                {"path": "app.py", "old_string": "def alph():", "new_string": "def gamma():"},
                ws,
            )
            self.assertIn("closest match near line 1", fuzzy_err)

    def test_grep_ignore_case_context_lines_and_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "notes.txt").write_text(
                "intro\nTarget Alpha\nmiddle\nfiller\nfiller2\ntarget beta\noutro\n",
                encoding="utf-8",
            )
            case_sensitive = tools._execute_grep({"pattern": "TARGET", "path": "."}, ws)
            self.assertIn("No matches", case_sensitive)

            ci_ctx = tools._execute_grep(
                {"pattern": "TARGET", "path": ".", "ignore_case": True, "context_lines": 1},
                ws,
            )
            self.assertIn("notes.txt-1- intro", ci_ctx)
            self.assertIn("notes.txt:2: Target Alpha", ci_ctx)
            self.assertIn("notes.txt-3- middle", ci_ctx)
            self.assertIn("--", ci_ctx)
            self.assertIn("notes.txt:6: target beta", ci_ctx)

            files_only = tools._execute_grep(
                {"pattern": "target", "path": ".", "ignore_case": True, "files_only": True},
                ws,
            )
            self.assertIn("notes.txt: 2 match(es)", files_only)

    def test_context_compactor_preserves_reasoning_content_and_recent_messages(self) -> None:
        big_output = "A" * 500 + "\n" + ("middle\n" * 600) + "Z" * 300
        messages: list[dict] = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "CRITICAL_REASONING_MUST_STAY",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": big_output},
            {"role": "user", "content": "steering instruction"},
        ]
        # Add recent tail messages
        for idx in range(6):
            messages.append({"role": "assistant", "content": f"step {idx}", "reasoning_content": f"reason-{idx}"})
            messages.append({"role": "user", "content": f"ack {idx}"})

        # Below trigger -> no-op
        self.assertEqual(context_compactor.compact_messages_if_needed(messages, trigger_bytes=10_000_000), 0)

        # Above trigger -> folds older tool output only
        compacted = context_compactor.compact_messages_if_needed(messages, trigger_bytes=1024, keep_recent=6)
        self.assertEqual(compacted, 1)
        self.assertEqual(messages[0]["content"], "sys")
        self.assertEqual(messages[1]["content"], "task")
        self.assertEqual(messages[2]["reasoning_content"], "CRITICAL_REASONING_MUST_STAY")
        self.assertEqual(messages[3]["tool_call_id"], "c1")
        self.assertTrue(messages[3]["content"].startswith("[compacted Read output:"))
        self.assertIn("A" * 100, messages[3]["content"])
        self.assertIn("Z" * 100, messages[3]["content"])
        self.assertEqual(messages[4]["content"], "steering instruction")

    def test_host_diff_collects_git_status_diff_stat_and_mutated_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@e"}
            subprocess.run(["git", "init", "-q"], cwd=ws, env=env, check=True)
            (ws / "tracked.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.txt"], cwd=ws, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=ws, env=env, check=True)
            (ws / "tracked.txt").write_text("v2\n", encoding="utf-8")
            (ws / "new.txt").write_text("brand new\n", encoding="utf-8")

            self.assertIsNone(host_diff.collect_host_diff(ws, [{"path": "tracked.txt"}], "readonly"))
            summary = host_diff.collect_host_diff(ws, [{"path": "tracked.txt"}], "coding")
            assert summary is not None
            self.assertEqual(summary["mutated_files"], ["tracked.txt"])
            self.assertIn("tracked.txt", str(summary["git_status"]))
            self.assertIn("new.txt", str(summary["git_status"]))
            self.assertIn("tracked.txt", str(summary["diff_stat"]))


class MultimodalVisionTests(unittest.TestCase):
    def _start_server(self, *, call_read_image: bool) -> str:
        _FakeVisionHandler.requests = []
        _FakeVisionHandler.call_read_image = call_read_image
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeVisionHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/v1"

    def test_detect_image_mime_magic_headers_and_reject_spoofed_png(self) -> None:
        self.assertEqual(multimodal.detect_image_mime(MINIMAL_PNG), "image/png")
        self.assertEqual(multimodal.detect_image_mime(b"\xff\xd8\xff\xe0test"), "image/jpeg")
        self.assertEqual(multimodal.detect_image_mime(b"GIF89a123"), "image/gif")
        self.assertEqual(multimodal.detect_image_mime(b"RIFF\x00\x00\x00\x00WEBP"), "image/webp")
        self.assertIsNone(multimodal.detect_image_mime(b"not really a png"))

        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "fake.png").write_text("plain text disguised as png", encoding="utf-8")
            result = tools._execute_read({"path": "fake.png"}, ws)
            self.assertTrue(result.startswith("ERROR:"))
            self.assertIn("valid PNG", result)

    def test_read_tool_on_png_attaches_vision_message_in_agent_loop(self) -> None:
        base_url = self._start_server(call_read_image=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "ui.png").write_bytes(MINIMAL_PNG)
            config = Config(
                api_key="local-no-auth",
                workspace=ws,
                model="deepseek-flash",
                base_url=base_url,
                allowed_tools=["Read"],
                delegation_capability="readonly",
            )
            result = run_agent("Inspect ui.png", config)

        self.assertEqual(result["final_message"], "Vision inspection complete.")
        self.assertEqual(len(_FakeVisionHandler.requests), 2)
        turn2_msgs = _FakeVisionHandler.requests[1]["messages"]
        vision_msgs = [
            m for m in turn2_msgs
            if m.get("role") == "user" and isinstance(m.get("content"), list)
        ]
        self.assertEqual(len(vision_msgs), 1)
        image_parts = [p for p in vision_msgs[0]["content"] if p.get("type") == "image_url"]
        self.assertEqual(len(image_parts), 1)
        self.assertTrue(image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_initial_images_parameter_and_session_store_strips_base64(self) -> None:
        base_url = self._start_server(call_read_image=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "diagram.png").write_bytes(MINIMAL_PNG)
            config = Config(
                api_key="local-no-auth",
                workspace=ws,
                model="deepseek-flash",
                base_url=base_url,
                allowed_tools=["Read"],
                delegation_capability="readonly",
            )
            result = run_agent("Describe diagram", config, images=["diagram.png"])

        self.assertEqual(result["final_message"], "Vision inspection complete.")
        sent_user = _FakeVisionHandler.requests[0]["messages"][1]
        self.assertIsInstance(sent_user["content"], list)
        self.assertTrue(any(p.get("type") == "image_url" for p in sent_user["content"]))

        # Session storage strips raw base64 payloads, and trace/messages views stay clean.
        stored, truncated = session_store.storable_messages(_FakeVisionHandler.requests[0]["messages"])
        self.assertTrue(truncated)
        serialized = json.dumps(stored)
        self.assertNotIn("data:image/png;base64,", serialized)
        self.assertIn("image payload omitted", serialized)
        formatted = session_api._format_one_message(1, stored[1], 500)
        self.assertIn("Describe diagram", formatted["content"])
        self.assertIn("image payload omitted", formatted["content"])
        activity = session_trace.extract_activity(stored)
        self.assertIsInstance(activity, dict)

    def test_multimodal_rejects_symlink_escape_and_contract_denied_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, tempfile.TemporaryDirectory() as outside:
            ws = Path(tmpdir)
            ext = Path(outside) / "secret.png"
            ext.write_bytes(MINIMAL_PNG)
            if os.name != "nt":
                (ws / "escape.png").symlink_to(ext)
                config = Config("sk-test", ws, allowed_tools=["Read"], delegation_capability="readonly")
                with self.assertRaisesRegex(ValueError, "invalid image"):
                    multimodal.build_initial_user_content("inspect", ["escape.png"], config)

            # Contract deny_paths blocks image attachment too.
            (ws / "private").mkdir()
            (ws / "private" / "snap.png").write_bytes(MINIMAL_PNG)
            cfg = Config("sk-test", ws, allowed_tools=["Read"], delegation_capability="readonly")
            bind_task_contract(
                cfg,
                {
                    "version": 1,
                    "intent": "review",
                    "permissions": {
                        "tools": ["Read"],
                        "read_paths": ["**"],
                        "deny_paths": ["private/**"],
                    },
                },
            )
            with self.assertRaisesRegex(ValueError, "invalid image"):
                multimodal.build_initial_user_content("inspect", ["private/snap.png"], cfg)


if __name__ == "__main__":
    unittest.main()
