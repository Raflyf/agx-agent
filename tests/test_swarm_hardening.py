#!/usr/bin/env python3
"""Regression tests for swarm/agx hardening: auto-finalize, approval flow, command hygiene, verification gates."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agx_cli as ga  # noqa: E402
import mcp_server as ms  # noqa: E402
import snapgent_bridge as sb  # noqa: E402
import swarm_manager as sm  # noqa: E402

_STATE = {"logged_in": True, "available_models": []}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name)
        self._patches = [
            mock.patch.dict("os.environ", {"AGX_HOME": str(self.base_dir)}, clear=False),
            mock.patch.object(ga, "BASE_DIR", self.base_dir),
            mock.patch.object(sm, "_spawn_detached_swarm_worker", return_value=424242),
            mock.patch.object(sm, "_process_create_time", return_value=777),
            mock.patch.object(sm, "_terminate_worker_pid", return_value=True),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _add(self, session_key: str = "sess_fin", name: str = "alpha") -> dict:
        return sm.swarm_action(
            {
                "action": "add",
                "session_key": session_key,
                "name": name,
                "brief": "audit the parser",
                "model": "auto",
                "effort": "high",
            },
            state=_STATE,
        )

    def _mark_waiting(self, sid: str) -> None:
        with sm._swarm_flock(sid):
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            for member in (swarm.get("members") or {}).values():
                if member.get("status") != "killed":
                    member["status"] = "waiting"
            swarm["queue"] = []
            sm._write_swarm_unlocked(swarm)


class SwarmAutoFinalizeTests(_Base):
    def test_finalize_swarm_on_completed_clears_worker_and_latest_returns_empty(self) -> None:
        view = self._add("sess_fin", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        done = sm.finalize_swarm_for_session("sess_fin", status="completed", reason="orchestrator done")
        assert done is not None
        self.assertEqual(done["status"], "completed")
        self.assertTrue(done["finalized"])
        self.assertTrue(done["worker_signal_sent"])
        self.assertEqual(done["queue"], [])
        self.assertEqual(done["worker_pid"], 0)
        self.assertEqual([m["status"] for m in done["members"]], ["stopped"])
        sm._terminate_worker_pid.assert_called_with(424242)  # type: ignore[attr-defined]
        self.assertEqual(sm.latest_swarm_id_for_session("sess_fin"), "")
        self.assertIsNone(sm.finalize_swarm_for_session("sess_fin", status="completed"))

        # A completed swarm is terminal: the next add creates a brand-new swarm without attaching to the old one.
        fresh = self._add("sess_fin", "beta")
        self.assertTrue(fresh["created_swarm"])
        self.assertNotEqual(fresh["swarm_id"], sid)
        self.assertEqual(fresh["members"][0]["name"], "beta")

    def test_finalize_cancelled_marks_members_killed_and_wait_returns_terminal(self) -> None:
        view = self._add("sess_can", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        cancelled = sm.finalize_swarm_for_session("sess_can", status="cancelled", reason="task cancelled")
        assert cancelled is not None
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual([m["status"] for m in cancelled["members"]], ["killed"])
        waited = sm.wait_for_board({"swarm_id": sid, "since": cancelled["board_head"], "wait_seconds": 0.05})
        self.assertEqual(waited["status"], "cancelled")
        self.assertEqual(waited["swarm_status"], "cancelled")

    def test_finalize_failed_records_note_and_terminal_wait(self) -> None:
        view = self._add("sess_fail", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        failed = sm.finalize_swarm_for_session("sess_fail", status="failed", reason="worker crashed")
        assert failed is not None
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["finish_reason"], "worker crashed")
        self.assertEqual(failed["members"][0]["status"], "stopped")
        self.assertTrue(any("auto-finalized" in e.lower() for e in failed["members"][0]["errors"]))
        waited = sm.wait_for_board({"swarm_id": sid, "since": failed["board_head"], "wait_seconds": 0.05})
        self.assertEqual(waited["status"], "failed")

    def test_task_cancel_finalizes_orchestrator_swarm(self) -> None:
        view = self._add("sess_cancel_task", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        tid = "gt_1700000000_deadbeef"
        task = {
            "task_id": tid,
            "status": "running",
            "worker_pid": 0,
            "worker_create_time": 0,
            "worker_token": "tok",
            "relay_session_key": "sess_cancel_task",
            "pending_request": {"prompt": "do it", "snapgent": {"swarm_orchestrator": True}},
        }
        ms._write_task_unlocked(tid, task)
        res = ms._tool_task_cancel({"task_id": tid})
        self.assertEqual(res["status"], "cancelled")
        swarm = sm._read_swarm_file(sid)
        assert swarm is not None
        self.assertEqual(swarm["status"], "cancelled")
        self.assertEqual(swarm["queue"], [])
        self.assertEqual(sm.latest_swarm_id_for_session("sess_cancel_task"), "")

    def test_reconcile_dead_orchestrator_worker_marks_task_failed_and_finalizes_swarm(self) -> None:
        view = self._add("sess_dead", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        tid = "gt_1700000001_deadbeef"
        task = {
            "task_id": tid,
            "status": "running",
            "worker_pid": 0,
            "worker_create_time": 0,
            "round_started_ts": 1.0,
            "relay_session_key": "sess_dead",
            "pending_request": {"prompt": "do it", "snapgent": {"swarm_orchestrator": True}},
        }
        reconciled = ms._reconcile_task_unlocked(tid, task)
        self.assertEqual(reconciled["status"], "failed")
        swarm = sm._read_swarm_file(sid)
        assert swarm is not None
        self.assertEqual(swarm["status"], "failed")

    def test_finalized_swarm_rejects_late_mutations_and_cancel_is_guarded(self) -> None:
        view = self._add("sess_final", "alpha")
        sid = view["swarm_id"]
        self._mark_waiting(sid)
        sm.finalize_swarm_for_session("sess_final", status="completed", reason="done")
        with self.assertRaises(ValueError):
            sm.swarm_action({"action": "cancel", "swarm_id": sid}, state=_STATE)
        with self.assertRaises(ValueError):
            sm.swarm_action({"action": "title", "swarm_id": sid, "title": "late"}, state=_STATE)
        with self.assertRaises(ValueError):
            sm.swarm_action({"action": "model", "swarm_id": sid, "name": "alpha", "model": "neon"}, state=_STATE)
        with self.assertRaises(ValueError):
            sm.swarm_action({"action": "kill", "swarm_id": sid, "name": "alpha"}, state=_STATE)
        swarm = sm._read_swarm_file(sid)
        assert swarm is not None
        self.assertEqual(swarm["status"], "completed")
        self.assertEqual(swarm["title"], view["title"])
        ok, msg = sm._agent_post_message(sid, "alpha", "late post")
        self.assertFalse(ok)
        self.assertIn("not active", msg)
        ok, msg = sm._agent_read_board(sid, "alpha", since=0, limit=5)
        self.assertFalse(ok)
        self.assertIn("not active", msg)

        # Cancelling an already-cancelled swarm stays idempotent (no error, no extra signal).
        view2 = self._add("sess_can2", "beta")
        sid2 = view2["swarm_id"]
        first = sm.swarm_action({"action": "cancel", "swarm_id": sid2}, state=_STATE)
        self.assertEqual(first["status"], "cancelled")
        again = sm.swarm_action({"action": "cancel", "swarm_id": sid2}, state=_STATE)
        self.assertEqual(again["status"], "cancelled")
        self.assertFalse(again["signal_sent"])

    def test_round_result_tracks_deleted_files_failures_and_pauses_on_prompts(self) -> None:
        view = self._add("sess_mem", "alpha")
        sid = view["swarm_id"]
        with sm._swarm_flock(sid):
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            member = swarm["members"]["alpha"]
            member["modified_files"] = ["a.txt", "b.txt"]
            sm._apply_round_result_unlocked(
                swarm,
                member,
                {
                    "ok": True,
                    "modified_files": [],
                    "deleted_files": ["a.txt"],
                    "tool_failures": [{"step": 1, "tool": "vscode__run_command", "error": "boom"}],
                    "interactive_prompts": [{"kind": "action_card", "title": "Allow"}],
                    "verification_checks": ["vscode__run_command:FAIL"],
                    "verified_after_write": False,
                    "text": "Waiting for approval",
                },
            )
            self.assertEqual(member["deleted_files"], ["a.txt"])
            self.assertEqual(member["modified_files"], ["b.txt"])
            self.assertEqual(member["tool_failures"][0]["tool"], "vscode__run_command")
            self.assertEqual(member["status"], "stopped")
            self.assertTrue(any("interactive prompt" in e.lower() for e in member["errors"]))
            view_member = sm._public_member_view(member, 4000)
            self.assertEqual(view_member["deleted_files"], ["a.txt"])
            self.assertEqual(len(view_member["interactive_prompts"]), 1)

    def test_non_orchestrator_task_does_not_finalize_swarm(self) -> None:
        view = self._add("sess_plain", "alpha")
        sid = view["swarm_id"]
        with mock.patch.object(sm, "finalize_swarm_for_session") as fin:
            ms._maybe_finalize_orchestrator_swarm(
                {"task_id": "gt_1", "relay_session_key": "sess_plain", "pending_request": {"snapgent": {"cwd": "x"}}},
                "completed",
            )
            fin.assert_not_called()
        swarm = sm._read_swarm_file(sid)
        assert swarm is not None
        self.assertEqual(swarm["status"], "active")


class TaskApprovalFlowTests(_Base):
    def test_task_reply_approval_gate_and_snapgent_config_preserved(self) -> None:
        tid = "gt_1700000002_cafebabe"
        sg_cfg = {"swarm_orchestrator": True, "cwd": str(self.base_dir), "max_steps": 12, "all_mcps": False}
        task = {
            "task_id": tid,
            "status": "needs_approval",
            "conversation_id": "c_abc",
            "parent_request_id": "r_1",
            "parent_response_id": "rc_1",
            "worker_pid": 0,
            "worker_create_time": 0,
            "worker_token": "old-token",
            "relay_session_key": "sess_reply",
            "rounds": [],
            "live_thoughts": [],
            "live_statuses": [],
            "interactive_prompts": [
                {
                    "kind": "action_card",
                    "title": "Confirm shell command",
                    "options": [
                        {"label": "Allow", "value": "allow"},
                        {"label": "Deny", "value": "deny"},
                    ],
                }
            ],
            "pending_request": {
                "prompt": "original",
                "model": "neon",
                "effort": "high",
                "feature_mode": "remy",
                "timeout": 60,
                "snapgent": sg_cfg,
            },
        }
        ms._write_task_unlocked(tid, task)
        with (
            mock.patch.object(ms, "_load_auth_or_auto_refresh", return_value=(_STATE, "cookie=1")),
            mock.patch.object(ms, "_validate_mcp_feature_arg", return_value="remy"),
            mock.patch.object(ms, "_spawn_detached_worker", return_value=9999) as spawn,
            mock.patch.object(ms, "_get_win32_process_create_time", return_value=123),
        ):
            with self.assertRaises(PermissionError):
                ms._tool_task_reply({"task_id": tid, "action_choice": "allow"})
            with self.assertRaises(ValueError):
                ms._tool_task_reply({"task_id": tid, "action_choice": "maybe", "user_confirmed": True})
            view = ms._tool_task_reply({"task_id": tid, "action_choice": "allow", "user_confirmed": True})
        self.assertEqual(view["task_id"], tid)
        self.assertEqual(view["status"], "running")
        spawn.assert_called_once()
        stored = ms._read_task_unlocked(tid)
        assert stored is not None
        self.assertEqual(stored["status"], "running")
        self.assertEqual(stored["pending_request"]["prompt"], "allow")
        self.assertEqual(stored["pending_request"]["snapgent"], sg_cfg)
        self.assertEqual(stored["worker_pid"], 9999)
        self.assertEqual(stored["interactive_prompts"], [])

    def test_derive_terminal_status_cards(self) -> None:
        self.assertEqual(ms._derive_terminal_status(True, [{"kind": "action_card"}], False), "needs_approval")
        self.assertEqual(ms._derive_terminal_status(True, [{"kind": "questionnaire"}], False), "needs_input")
        self.assertEqual(ms._derive_terminal_status(True, [], False), "completed")
        self.assertEqual(ms._derive_terminal_status(False, [], False), "failed")
        self.assertEqual(ms._derive_terminal_status(False, [], True), "cancelled")


class SnapgentHardeningTests(unittest.TestCase):
    def test_command_hygiene_and_runner_detection(self) -> None:
        self.assertTrue(sb._tools_expose_command_runner([{"name": "run_command"}, {"name": "read_file"}]))
        self.assertFalse(sb._tools_expose_command_runner([{"name": "read_file"}]))
        self.assertFalse(sb._should_attach_kill_job([{"name": "run_command"}], platform="win32"))
        self.assertTrue(sb._should_attach_kill_job([{"name": "read_file"}], platform="win32"))
        self.assertFalse(sb._should_attach_kill_job([{"name": "read_file"}], platform="linux"))

        bad_single = sb._command_hygiene_error(
            "run_command",
            {"command": "python -c 'print([c for c in s if ord(c) > 127])'"},
            platform="win32",
        )
        self.assertIsNotNone(bad_single)
        self.assertIn("Blocked unsafe Windows run_command", bad_single)
        self.assertIsNotNone(
            sb._command_hygiene_error("run_command", {"command": "node -e 'a > b'"}, platform="win32")
        )
        self.assertIsNotNone(
            sb._command_hygiene_error(
                "run_command", {"command": "python", "args": ["-c", "print(1 > 0)"]}, platform="win32"
            )
        )
        self.assertIsNotNone(
            sb._command_hygiene_error("run_command", {"command": "python -m py_compile a.py\npython -m py_compile b.py"}, platform="win32")
        )
        self.assertIsNone(
            sb._command_hygiene_error(
                "run_command", {"command": 'python -c "print(sum([1, 2]))"'}, platform="win32"
            )
        )
        self.assertIsNone(
            sb._command_hygiene_error("run_command", {"command": "python -m py_compile server.py"}, platform="win32")
        )
        self.assertIsNone(sb._command_hygiene_error("read_file", {"command": "x > y"}, platform="win32"))
        self.assertIsNone(
            sb._command_hygiene_error("run_command", {"command": "python -c 'a > b'"}, platform="linux")
        )

    def test_close_preserves_command_runner_children(self) -> None:
        class _FakeStdin:
            def close(self) -> None:
                return None

        class _FakeProc:
            pid = 34567
            stdin = _FakeStdin()

            def poll(self) -> int:
                return 0

        client = sb.McpStdioClient("vscode", "cmd")
        client._preserve_command_children = True
        client._proc = _FakeProc()  # type: ignore[assignment]
        with mock.patch.object(sb.subprocess, "run") as run_mock:
            client.close()
            run_mock.assert_not_called()

    def test_prompt_contracts_include_shell_ui_server_and_cleanup_gates(self) -> None:
        catalog = "- **vscode** (1): run_command"
        for prompt in (
            sb._build_initial_prompt("task", "D:/ws", catalog, ""),
            sb._build_resumed_prompt("task", "D:/ws", catalog, ""),
        ):
            self.assertIn("cmd.exe /c", prompt)
            self.assertIn("1440x900", prompt)
            self.assertIn("390x844", prompt)
            self.assertIn("HTTP 200", prompt)
            self.assertIn("root-caused", prompt)
            self.assertIn("restore any state/data", prompt)
        catalog_txt = sb._format_tool_catalog(
            {"vscode": type("C", (), {"tools": [{"name": "run_command", "description": "Run a command."}]})()}
        )[2]["vscode"]
        self.assertIn("cmd.exe /c", catalog_txt)

        op_prompt = sm.build_orchestrator_prompt("Audit repo", session_key="s", cwd="D:/ws")
        for needle in (
            "Live UI verification",
            "cmd.exe /c",
            "auto-finalized",
            "State & artifact cleanup",
            "Failure RCA",
            "320x700",
            "HTTP 200",
        ):
            self.assertIn(needle, op_prompt)

    def test_run_snapgent_loop_propagates_interactive_prompts_and_stops(self) -> None:
        import agx_cli as ga

        calls: list[str] = []

        def _fake_stream(prompt: str, state: dict, cookie_str: str, **kwargs: object) -> dict:
            calls.append(prompt)
            return {
                "ok": True,
                "summary": {
                    "text": "Confirm command execution",
                    "conversationId": "c_card",
                    "requestId": "r1",
                    "responseId": "rc1",
                    "interactive_prompts": [
                        {
                            "kind": "action_card",
                            "title": "Allow shell command?",
                            "options": [{"label": "Allow", "value": "allow"}],
                        }
                    ],
                },
            }

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(sb, "_load_mcp_configs", return_value={}),
                mock.patch.object(sb, "_load_global_context", return_value=""),
                mock.patch.object(ga, "stream_gemini_turn_pooled", side_effect=_fake_stream),
            ):
                res = sb.run_snapgent_loop(
                    "run checks",
                    cwd=tmp,
                    state={"logged_in": True},
                    cookie_str="cookie=1",
                    max_steps=4,
                )
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(res["steps"], 1)
        self.assertEqual(res["tool_calls"], 0)
        self.assertEqual(len(res["interactive_prompts"]), 1)
        self.assertEqual(res["interactive_prompts"][0]["kind"], "action_card")
        self.assertEqual(res["tool_failures"], [])

    def test_run_snapgent_loop_tracks_failures_and_removes_deleted_from_modified(self) -> None:
        import agx_cli as ga

        class _FakeClient:
            tools = [
                {"name": "write_file", "description": "Write", "inputSchema": {"type": "object", "properties": {}}},
                {"name": "delete_file", "description": "Delete", "inputSchema": {"type": "object", "properties": {}}},
                {"name": "run_command", "description": "Run", "inputSchema": {"type": "object", "properties": {}}},
            ]

            def __init__(self) -> None:
                self.calls: list[str] = []

            def start(self, timeout: float = 15.0) -> None:
                return None

            def close(self) -> None:
                return None

            def call_tool(self, name: str, args: dict, timeout: float = 90.0) -> tuple[bool, str]:
                self.calls.append(name)
                if name == "write_file":
                    return True, f"Saved {args.get('path')}"
                if name == "delete_file":
                    return True, f"Deleted {args.get('path')}"
                if name == "run_command":
                    return False, "Command exited with status 1:\nboom failure"
                return False, "unknown"

        fake = _FakeClient()
        turns = iter(
            [
                (
                    '```json\n{"command": "fake__write_file", "params": {"path": "tmp.txt", "content": "x"}}\n```\n'
                    '```json\n{"command": "fake__delete_file", "params": {"path": "tmp.txt"}}\n```\n'
                    '```json\n{"command": "fake__run_command", "params": {"command": "python -m py_compile x.py"}}\n```'
                ),
                "All done: temp script removed; one command failure was root-caused.",
            ]
        )

        def _fake_stream(prompt: str, state: dict, cookie_str: str, **kwargs: object) -> dict:
            try:
                text = next(turns)
            except StopIteration:
                text = "done"
            return {"ok": True, "summary": {"text": text, "conversationId": "c_tools", "requestId": "r1", "responseId": "rc1"}}

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(sb, "_load_mcp_configs", return_value={}),
                mock.patch.object(sb, "_load_global_context", return_value=""),
                mock.patch.object(ga, "stream_gemini_turn_pooled", side_effect=_fake_stream),
            ):
                res = sb.run_snapgent_loop(
                    "work",
                    cwd=tmp,
                    state={"logged_in": True},
                    cookie_str="cookie=1",
                    max_steps=4,
                    extra_clients={"fake": fake},
                )
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"], 2)
        self.assertEqual(res["tool_calls"], 3)
        self.assertEqual(res["modified_files"], [])
        self.assertEqual(res["deleted_files"], ["tmp.txt"])
        self.assertEqual(len(res["tool_failures"]), 1)
        self.assertEqual(res["tool_failures"][0]["tool"], "fake__run_command")
        self.assertIn("boom failure", res["tool_failures"][0]["error"])
        self.assertIn("fake__run_command:FAIL", res["verification_checks"])
        self.assertFalse(res["verified_after_write"])
        self.assertEqual(fake.calls, ["write_file", "delete_file", "run_command"])


class ReadOnlyToolPathTests(_Base):
    def test_conversations_and_auth_status_with_mocked_io(self) -> None:
        with mock.patch.object(ms, "_load_auth_or_auto_refresh", return_value=(_STATE, "cookie=1")):
            with mock.patch.object(
                ms.isup,
                "fetch_account_conversations",
                return_value={
                    "http_status": 200,
                    "conversations": [
                        {"id": "c_abc", "title": "Hello World"},
                        {"id": "c_def", "title": "Other"},
                    ],
                    "next_page_token": "",
                    "refreshed_from_chrome": False,
                },
            ):
                listed = ms._tool_conversations_list({"limit": 5, "query": "hello"})
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["conversations"][0]["id"], "c_abc")
            with mock.patch.object(
                ms.isup,
                "resolve_conversation_target",
                return_value={
                    "conversation_id": "c_abc",
                    "title": "Hello World",
                    "source": "id",
                    "parent_request_id": "r_1",
                    "parent_response_id": "rc_1",
                    "turns": [
                        {
                            "requestId": "r_1",
                            "responseId": "rc_1",
                            "user_text": "hi",
                            "display_text": "hello",
                            "assistant_text": "hello",
                            "interactive_prompts": [],
                        }
                    ],
                },
            ):
                read = ms._tool_conversation_read({"conversation": "c_abc", "limit": 3})
            self.assertEqual(read["turns_count"], 1)
            self.assertEqual(read["turns"][0]["user_text"], "hi")
            self.assertEqual(read["turns"][0]["assistant_text"], "hello")

        fake_state = {
            "logged_in": True,
            "synced_at": "2026-12-19T00:00:00Z",
            "email": "user@example.com",
            "authuser": "0",
            "available_models": [{"id": "m1", "title": "Neon", "mode_category": "MODE_CATEGORY_PRO"}],
        }
        with (
            mock.patch.object(ga, "load_state", return_value=dict(fake_state)),
            mock.patch.object(ga, "load_cookie", return_value="SID=secret"),
            mock.patch.object(ms.ap, "has_pool_accounts", return_value=False),
            mock.patch.object(ga, "cookie_to_dict", return_value={"SID": "secret"}),
            mock.patch.object(ga, "check_cookie_health", return_value={"total_keys": 1, "core_ok": True, "signing_ok": True}),
            mock.patch.object(ga, "get_effective_defaults", return_value={"model": "auto", "effort": "high"}),
            mock.patch.object(ga, "model_display_name_from_record", return_value="Neon"),
            mock.patch.object(ga, "model_short_aliases", return_value=["neon"]),
            mock.patch.object(ga, "mask_secret", return_value="us***@example.com"),
        ):
            auth = ms._tool_auth_status({"verify": False})
        self.assertTrue(auth["logged_in"])
        self.assertEqual(auth["available_models"][0]["display"], "Neon")
        self.assertEqual(auth["account_pool"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
