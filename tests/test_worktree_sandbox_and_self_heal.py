from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from deepseek_mcp import bash_sandbox, contract_verifier, safety, server, worktree_manager
from deepseek_mcp.agent_loop import run_agent
from deepseek_mcp.config import Config
from deepseek_mcp.handoff import build_handoff
from deepseek_mcp.job_manager import DeepSeekJobManager, JobBusy
from deepseek_mcp.policy_engine import bind_task_contract
from deepseek_mcp.task_contract import TaskContract


def _init_git_repo(repo: Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    (repo / "README.md").write_text("hello repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, env=env, check=True)


class WorktreeIsolationAndParallelismTests(unittest.TestCase):
    def test_worktree_lifecycle_create_inspect_list_remove_and_branch_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            wt_root = root / "worktrees"
            locks = root / "locks"

            with patch.object(worktree_manager, "WORKTREES_DIRECTORY", wt_root):
                info = worktree_manager.create_worktree(repo)
                self.assertTrue(info.path.is_dir())
                self.assertTrue(info.branch.startswith("deepseek/"))
                self.assertFalse(safety.is_unsafe_workspace_root(info.path))
                self.assertFalse(safety.is_protected_host_path(info.path))

                # Mutate worktree; primary repo stays clean.
                (info.path / "README.md").write_text("modified in worktree\n", encoding="utf-8")
                self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "hello repo\n")

                inspected = worktree_manager.inspect_worktree(repo, info.worktree_id)
                self.assertTrue(inspected["exists"])
                self.assertFalse(inspected["clean"])
                self.assertIn("README.md", str(inspected["git_status"]))
                self.assertIn("README.md", str(inspected["diff_stat"]))

                listed = worktree_manager.list_worktrees(repo)
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["worktree_id"], info.worktree_id)

                removed = worktree_manager.remove_worktree(
                    repo, info.worktree_id, delete_branch=True, force=True, lock_directory=locks,
                )
                self.assertTrue(removed["removed"])
                self.assertTrue(removed["branch_deleted"])
                self.assertFalse(info.path.exists())
                self.assertEqual(worktree_manager.list_worktrees(repo), [])

    def test_worktree_default_root_is_not_blocked_by_workspace_safety(self) -> None:
        with tempfile.TemporaryDirectory() as fake_home:
            home = Path(fake_home).resolve()
            with patch.object(Path, "home", return_value=home):
                wt_root = worktree_manager.worktrees_root()
                sample = wt_root / "abcd1234" / "deadbeef1234"
                sample.mkdir(parents=True)
                self.assertFalse(safety.is_protected_host_path(sample))
                self.assertFalse(safety.is_unsafe_workspace_root(sample))
                cfg = Config("", sample, allowed_tools=["Read"], delegation_capability="readonly")
                self.assertEqual(cfg.workspace, sample)

    def test_two_worktrees_run_truly_concurrently_while_same_workspace_blocks(self) -> None:
        barrier = threading.Barrier(2, timeout=5.0)
        both_running = threading.Event()
        release = threading.Event()

        def concurrent_fake_agent(_task, _config, **_kwargs):
            barrier.wait()
            both_running.set()
            release.wait(5.0)
            return {
                "final_message": f"done in {_config.workspace.name}",
                "turns_used": 1,
                "tool_calls": 0,
                "tokens": {"prompt": 5, "completion": 5, "total": 10},
                "duration_seconds": 0.05,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            wt_root = root / "worktrees"
            locks = root / "locks"
            manager = DeepSeekJobManager(lock_directory=locks)

            with (
                patch.object(worktree_manager, "WORKTREES_DIRECTORY", wt_root),
                patch("deepseek_mcp.transaction_journal.JOURNAL_DIRECTORY", root / "journal"),
                patch("deepseek_mcp.job_manager.run_agent", side_effect=concurrent_fake_agent),
            ):
                wt1 = worktree_manager.create_worktree(repo)
                wt2 = worktree_manager.create_worktree(repo)
                cfg1 = Config("sk-test", wt1.path, allowed_tools=["Read"], delegation_capability="readonly")
                cfg2 = Config("sk-test", wt2.path, allowed_tools=["Read"], delegation_capability="readonly")

                job1 = manager.start("task 1", "", cfg1, worktree_info=wt1)
                job2 = manager.start("task 2", "", cfg2, worktree_info=wt2)

                # Both threads MUST hit the barrier simultaneously!
                self.assertTrue(both_running.wait(5.0))

                # Starting a 2nd job against the SAME worktree still raises JobBusy.
                with self.assertRaises(JobBusy):
                    manager.start("conflict", "", cfg1, worktree_info=wt1)

                # Removing an active worktree fails closed while its lease is held.
                with self.assertRaisesRegex(worktree_manager.WorktreeError, "currently in use"):
                    worktree_manager.remove_worktree(
                        repo, wt1.worktree_id, force=True, lock_directory=locks,
                    )

                release.set()
                self.assertTrue(manager.wait_for_terminal(job1["job_id"], timeout=5.0))
                self.assertTrue(manager.wait_for_terminal(job2["job_id"], timeout=5.0))

                res1 = manager.result(job1["job_id"])
                res2 = manager.result(job2["job_id"])
                self.assertEqual(res1["status"], "completed")
                self.assertEqual(res2["status"], "completed")
                self.assertEqual(res1["result"]["worktree"]["worktree_id"], wt1.worktree_id)
                self.assertEqual(res2["result"]["worktree"]["worktree_id"], wt2.worktree_id)

                # Once finished, removal succeeds cleanly.
                worktree_manager.remove_worktree(repo, wt1.worktree_id, delete_branch=True, force=True, lock_directory=locks)
                worktree_manager.remove_worktree(repo, wt2.worktree_id, delete_branch=True, force=True, lock_directory=locks)

    def test_worktree_mcp_sync_list_and_remove_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            wt_root = root / "worktrees"
            locks = root / "locks"
            cfg = Config("sk-test", repo, allowed_tools=["Read"], delegation_capability="coding")
            manager = DeepSeekJobManager(lock_directory=locks)

            def fake_run(_task, active_cfg, **_kwargs):
                return {
                    "final_message": "worktree sync ok",
                    "turns_used": 1,
                    "tool_calls": 0,
                    "tokens": {"prompt": 10, "completion": 5, "total": 15},
                    "duration_seconds": 0.02,
                }

            tools_map = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
            self.assertIn("delegate_to_deepseek_in_worktree", tools_map)

            with (
                patch.object(worktree_manager, "WORKTREES_DIRECTORY", wt_root),
                patch.object(server, "job_manager", manager),
                patch.object(server, "_load_config", return_value=cfg),
                patch("deepseek_mcp.worktree_api.load_recovery_config", return_value=cfg),
                patch("deepseek_mcp.transaction_journal.JOURNAL_DIRECTORY", root / "journal"),
                patch("deepseek_mcp.job_manager.run_agent", side_effect=fake_run),
            ):
                output_blocks, _ = asyncio.run(
                    server.mcp.call_tool("delegate_to_deepseek_in_worktree", {"task": "work in wt"})
                )
                output = "\n".join(getattr(b, "text", "") for b in output_blocks)
                self.assertIn("worktree sync ok", output)
                self.assertIn("[deepseek-mcp worktree]", output)

                listed_blocks, _ = asyncio.run(server.mcp.call_tool("list_deepseek_worktrees", {}))
                listed = json.loads("\n".join(getattr(b, "text", "") for b in listed_blocks))
                self.assertTrue(listed["ok"])
                self.assertEqual(listed["count"], 1)
                wid = listed["worktrees"][0]["worktree_id"]

                rem_blocks, _ = asyncio.run(
                    server.mcp.call_tool(
                        "remove_deepseek_worktree",
                        {"worktree_id": wid, "delete_branch": True, "force": True},
                    )
                )
                rem = json.loads("\n".join(getattr(b, "text", "") for b in rem_blocks))
                self.assertTrue(rem["ok"])
                self.assertTrue(rem["removed"])
                self.assertTrue(rem["branch_deleted"])


class _FakeSelfHealHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length))
        self.requests.append(body)
        turn = len(self.requests) - 1
        if turn == 0:
            # Write buggy implementation
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-0",
                    "type": "function",
                    "function": {
                        "name": "Write",
                        "arguments": json.dumps({"path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}),
                    },
                }],
            }
            finish_reason = "tool_calls"
        elif turn == 1:
            # Prematurely claim done -> triggers host success_checks!
            message = {"role": "assistant", "content": "Implemented add()."}
            finish_reason = "stop"
        elif turn == 2:
            # Repair round after receiving host verification failure -> Edit calc.py!
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call-2",
                    "type": "function",
                    "function": {
                        "name": "Edit",
                        "arguments": json.dumps({
                            "path": "calc.py",
                            "old_string": "return a - b",
                            "new_string": "return a + b",
                        }),
                    },
                }],
            }
            finish_reason = "tool_calls"
        else:
            message = {"role": "assistant", "content": "Fixed add() after host verification."}
            finish_reason = "stop"

        payload = {
            "id": f"chatcmpl-heal-{turn}",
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


class SandboxAndContractSelfHealTests(unittest.TestCase):
    def _start_server(self) -> str:
        _FakeSelfHealHandler.requests = []
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeSelfHealHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/v1"

    def test_sandbox_resolution_and_argv_builders_fail_closed(self) -> None:
        self.assertEqual(bash_sandbox.resolve_sandbox_mode("trusted_host"), "trusted_host")
        with self.assertRaises(bash_sandbox.SandboxUnavailableError):
            bash_sandbox.resolve_sandbox_mode("bogus")

        digest_img = f"python:3.12-slim@sha256:{'a' * 64}"
        with patch.object(bash_sandbox.shutil, "which", return_value="/usr/bin/docker"):
            self.assertEqual(
                bash_sandbox.resolve_sandbox_mode("docker", docker_image=digest_img), "docker",
            )
            with self.assertRaisesRegex(bash_sandbox.SandboxUnavailableError, "@sha256"):
                bash_sandbox.resolve_sandbox_mode("docker", docker_image="python:3.12-slim")

        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            bwrap_argv = bash_sandbox.build_sandbox_argv("bwrap", "echo hi", ws, ws)
            self.assertIn("--unshare-net", bwrap_argv)
            self.assertIn("--ro-bind", bwrap_argv)

            docker_argv = bash_sandbox.build_sandbox_argv(
                "docker", "echo hi", ws, ws, docker_image=digest_img,
            )
            self.assertIn("--pull=never", docker_argv)
            self.assertIn("--network=none", docker_argv)
            self.assertIn("--cap-drop=ALL", docker_argv)
            self.assertIn("--read-only", docker_argv)

    def test_bwrap_masks_sensitive_home_subpaths_without_hiding_home(self) -> None:
        with tempfile.TemporaryDirectory() as home_tmp, tempfile.TemporaryDirectory() as ws_tmp:
            home = Path(home_tmp).resolve()
            ws = Path(ws_tmp).resolve()
            ssh_dir = home / ".ssh"
            ssh_dir.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text("//registry.npmjs.org/:_authToken=secret", encoding="utf-8")
            venv_dir = home / ".local" / "venv"
            venv_dir.mkdir(parents=True)

            with patch.object(Path, "home", return_value=home):
                argv = bash_sandbox.build_sandbox_argv("bwrap", "echo ok", ws, ws)

            pairs = list(zip(argv, argv[1:]))
            self.assertNotIn(("--tmpfs", str(home)), pairs)
            self.assertIn(("--tmpfs", str(ssh_dir)), pairs)
            self.assertIn(("--ro-bind", "/dev/null"), pairs)
            self.assertIn(str(npmrc), argv)
            self.assertNotIn(str(venv_dir), argv)

    def test_sandbox_windows_process_attaches_and_closes_job_object(self) -> None:
        import io
        from unittest.mock import MagicMock

        fake_proc = MagicMock()
        fake_proc.pid = 1234
        fake_proc.returncode = 0
        fake_proc.stdout = io.BytesIO(b"ok")
        fake_proc.stderr = io.BytesIO(b"")
        fake_proc.wait.return_value = 0
        fake_proc.poll.return_value = 0
        fake_job = MagicMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            with (
                patch.object(bash_sandbox.os, "name", "nt"),
                patch.object(bash_sandbox.subprocess, "Popen", return_value=fake_proc),
                patch("deepseek_mcp.bash_tool._create_windows_job", return_value=fake_job) as create_job,
            ):
                code, out, _err, timed_out = bash_sandbox._run_process_bounded(
                    ["docker", "run"], ws, {}, 5,
                )

        self.assertEqual(code, 0)
        self.assertEqual(bytes(out.data), b"ok")
        self.assertFalse(timed_out)
        create_job.assert_called_once_with(fake_proc)
        fake_job.close.assert_called_once()

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "real Seatbelt sandbox-exec test requires macOS",
    )
    def test_real_macos_sandbox_exec_blocks_outside_writes_secrets_and_network(self) -> None:
        with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            ws = Path(ws_tmp).resolve()
            outside_file = Path(outside_tmp).resolve() / "escaped.txt"

            # 1) Write inside workspace succeeds.
            ok = bash_sandbox.run_sandboxed_command(
                "echo inside-ok > ok.txt && cat ok.txt",
                ws, requested_mode="sandbox_exec", timeout=10,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr.decode("utf-8", "replace"))
            self.assertEqual(ok.sandbox, "sandbox_exec")
            self.assertEqual((ws / "ok.txt").read_text(encoding="utf-8").strip(), "inside-ok")

            # 2) Write outside workspace is denied by kernel Seatbelt policy.
            blocked_write = bash_sandbox.run_sandboxed_command(
                f"echo nope > '{outside_file}'",
                ws, requested_mode="sandbox_exec", timeout=10,
            )
            self.assertNotEqual(blocked_write.returncode, 0)
            self.assertFalse(outside_file.exists())

            # 3) Reading ~/.deepseek-mcp is denied by kernel Seatbelt policy.
            secret_dir = Path.home() / ".deepseek-mcp"
            if secret_dir.exists():
                blocked_secret = bash_sandbox.run_sandboxed_command(
                    f"ls '{secret_dir}'",
                    ws, requested_mode="sandbox_exec", timeout=10,
                )
                self.assertNotEqual(blocked_secret.returncode, 0)

            # 4) Network access is denied by kernel Seatbelt policy.
            blocked_net = bash_sandbox.run_sandboxed_command(
                f"'{sys.executable}' -c \"import socket; s=socket.socket(); s.settimeout(2); s.connect(('1.1.1.1', 80))\"",
                ws, requested_mode="sandbox_exec", timeout=10,
            )
            self.assertNotEqual(blocked_net.returncode, 0)

    def test_contract_auto_verification_and_self_heal_repair_loop_end_to_end(self) -> None:
        base_url = self._start_server()
        sandbox_mode = (
            "auto"
            if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()
            else "trusted_host"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            (ws / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            check_cmd = f"{sys.executable} -m unittest test_calc.py"
            config = Config(
                api_key="local-no-auth",
                workspace=ws,
                model="deepseek-flash",
                base_url=base_url,
                allowed_tools=["Read", "Write", "Edit", "Bash"],
                delegation_capability="coding",
                max_turns=10,
            )
            bind_task_contract(
                config,
                {
                    "version": 1,
                    "intent": "implement",
                    "permissions": {
                        "tools": ["Read", "Write", "Edit"],
                        "read_paths": ["**"],
                        "write_paths": ["calc.py"],
                    },
                    "constraints": {
                        "success_checks": [check_cmd],
                    },
                    "verification": {
                        "run_success_checks": True,
                        "sandbox": sandbox_mode,
                        "timeout_seconds": 20,
                        "max_repair_attempts": 1,
                    },
                },
            )
            with (
                patch("deepseek_mcp.config.runtime_is_within_workspace", return_value=False),
                patch("deepseek_mcp.transaction_journal.JOURNAL_DIRECTORY", ws / ".journal_test_outside"),
            ):
                # Keep journal outside workspace
                with tempfile.TemporaryDirectory() as jdir:
                    with patch("deepseek_mcp.transaction_journal.JOURNAL_DIRECTORY", Path(jdir)):
                        result = run_agent("Implement add(a, b) in calc.py", config)

        # Agent ran 4 turns: Write bug -> Stop (check fails!) -> Edit fix -> Stop (check passes!).
        self.assertEqual(len(_FakeSelfHealHandler.requests), 4)
        self.assertIn("Fixed add()", result["final_message"])
        # Turn 3 request received the host verification failure prompt!
        repair_msgs = [
            m for m in _FakeSelfHealHandler.requests[2]["messages"]
            if m.get("role") == "user" and "Host verification failure (repair attempt 1/1)" in str(m.get("content", ""))
        ]
        self.assertEqual(len(repair_msgs), 1)
        self.assertEqual(len(result["check_results"]), 1)
        self.assertEqual(result["check_results"][0]["status"], "passed")
        self.assertEqual(result["check_results"][0]["exit_code"], 0)

        handoff = build_handoff(result)
        assert handoff is not None
        self.assertEqual(handoff["verification"]["overall_status"], "checks_passed")
        self.assertEqual(handoff["verification"]["success_checks"][0]["status"], "passed")
        self.assertEqual(handoff["verification"]["success_checks"][0]["evidence"]["exit_code"], 0)
        self.assertEqual(handoff["verification"]["functional_correctness"], "checks_passed")

    def test_contract_without_verification_preserves_legacy_canonical_dict_and_not_run(self) -> None:
        raw = {
            "version": 1,
            "intent": "implement",
            "permissions": {"tools": ["Read"], "read_paths": ["src/**"]},
            "constraints": {"success_checks": ["pytest -q"]},
        }
        contract = TaskContract.from_dict(raw)
        self.assertNotIn("verification", contract.canonical_dict())
        self.assertIsNone(contract.verification)

        # Running contract_verifier with no verification config returns empty list safely.
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Config("sk-test", Path(tmpdir), allowed_tools=["Read"], delegation_capability="readonly")
            bind_task_contract(cfg, raw)
            self.assertEqual(contract_verifier.run_contract_success_checks(cfg, cfg.effective_policy), [])


if __name__ == "__main__":
    unittest.main()
