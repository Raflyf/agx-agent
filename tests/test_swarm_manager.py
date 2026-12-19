#!/usr/bin/env python3
"""Unit tests for Gemini Web swarm orchestration: board, mentions, wakeups, caps, kill, cancel."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import agx_cli as ga  # noqa: E402
import mcp_relay_agent as mra  # noqa: E402
import mcp_server as ms  # noqa: E402
import snapgent_bridge as sb  # noqa: E402
import swarm_manager as sm  # noqa: E402


_STATE = {"logged_in": True, "available_models": []}


class _SwarmTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name)
        self._patches = [
            mock.patch.dict("os.environ", {"AGX_HOME": str(self.base_dir)}, clear=False),
            mock.patch.object(ga, "BASE_DIR", self.base_dir),
            mock.patch.object(sm, "_spawn_detached_swarm_worker", return_value=424242),
            mock.patch.object(sm, "_process_create_time", return_value=777),
            mock.patch.object(sm, "_terminate_worker_pid", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _add(self, **args: object) -> dict:
        payload = {
            "action": "add",
            "session_key": "sess-unit",
            "model": "auto",
            "effort": "high",
        }
        payload.update(args)
        state = payload.pop("_state", _STATE)
        return sm.swarm_action(payload, state=state)

    def _set_members_waiting(self, sid: str, names: list[str] | None = None) -> None:
        with sm._swarm_flock(sid):
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            for nm, member in (swarm.get("members") or {}).items():
                if names is None or nm in names:
                    if member.get("status") != "killed":
                        member["status"] = "waiting"
            swarm["queue"] = []
            sm._write_swarm_unlocked(swarm)


class SwarmLifecycleTests(_SwarmTestBase):
    def test_add_creates_swarm_member_and_spawns_worker(self) -> None:
        view = self._add(name="alpha", brief="audit the parser")
        sid = view["swarm_id"]
        self.assertTrue(sm.SWARM_ID_RE.fullmatch(sid))
        self.assertTrue(view["created_swarm"])
        self.assertEqual(view["added"], ["alpha"])
        self.assertEqual([m["name"] for m in view["members"]], ["alpha"])
        member = view["members"][0]
        self.assertEqual(member["status"], "working")
        self.assertEqual(member["model"], "auto")
        self.assertEqual(member["effort"], "high")
        self.assertEqual(member["max_rounds"], sm.DEFAULT_MAX_ROUNDS)
        self.assertEqual(view["queue"], ["alpha"])
        self.assertEqual(sm._spawn_detached_swarm_worker.call_count, 1)

    def test_add_tasks_and_group_mention_wakeup(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="audit", brief="review slice", tasks=["frontend", "backend"])
            sid = view["swarm_id"]
            names = [m["name"] for m in view["members"]]
            self.assertEqual(names, ["audit-1", "audit-2"])
            self._set_members_waiting(sid)
            posted = sm.post_message({"swarm_id": sid, "text": "@audit please report"})
            self.assertEqual(sorted(posted["woke"]), ["audit-1", "audit-2"])

    def test_mentions_wake_only_named_worker_and_at_all_wakes_everyone(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            self._add(name="alpha", brief="part A")
            view = self._add(name="beta", brief="part B")
            sid = view["swarm_id"]
            self._set_members_waiting(sid)
            posted = sm.post_message({"swarm_id": sid, "text": "@alpha status?"})
            self.assertEqual(posted["woke"], ["alpha"])
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            self.assertEqual(swarm["members"]["alpha"]["status"], "working")
            self.assertEqual(swarm["members"]["beta"]["status"], "waiting")
            self.assertEqual(swarm["queue"], ["alpha"])
            self._set_members_waiting(sid)
            posted_all = sm.post_message({"swarm_id": sid, "text": "@all sync up"})
            self.assertEqual(sorted(posted_all["woke"]), ["alpha", "beta"])

    def test_worker_board_post_wakes_peer_and_cannot_post_when_killed(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            self._add(name="alpha", brief="part A")
            view = self._add(name="beta", brief="part B")
            sid = view["swarm_id"]
            self._set_members_waiting(sid)
            client = sm.SwarmToolClient(sid, "alpha")
            self.assertIn("swarm__post_message", sb._format_tool_catalog({"swarm": client})[1])
            ok, msg = client.call_tool("post_message", {"text": "@beta need your number"})
            self.assertTrue(ok, msg)
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            self.assertEqual(swarm["members"]["beta"]["status"], "working")
            self.assertIn("beta", swarm["queue"])
            ok_list, listing = client.call_tool("list_agents", {})
            self.assertTrue(ok_list)
            self.assertIn("alpha", listing)
            ok_read, board_txt = client.call_tool("read_board", {"since": 0, "limit": 5})
            self.assertTrue(ok_read)
            self.assertIn("need your number", board_txt)

            view_kill = sm.swarm_action({"action": "kill", "swarm_id": sid, "name": "alpha"}, state=_STATE)
            self.assertEqual(view_kill["killed"], "alpha")
            ok_dead, msg_dead = client.call_tool("post_message", {"text": "still here"})
            self.assertFalse(ok_dead)
            self.assertIn("killed", msg_dead)

    def test_kill_is_permanent_and_name_cannot_be_reused(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A")
            sid = view["swarm_id"]
            self._set_members_waiting(sid)
            sm.swarm_action({"action": "kill", "swarm_id": sid, "name": "alpha"}, state=_STATE)
            posted = sm.post_message({"swarm_id": sid, "text": "@alpha wake"})
            self.assertEqual(posted["woke"], [])
            with self.assertRaises(ValueError):
                self._add(swarm_id=sid, name="alpha", brief="again")
            with self.assertRaises(ValueError):
                sm.swarm_action({"action": "kill", "swarm_id": sid, "name": "alpha"}, state=_STATE)

    def test_model_switch_resolves_legacy_suffix_and_blocks_working_worker(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A", model="neon-xhigh")
            sid = view["swarm_id"]
            self.assertEqual(view["members"][0]["model"], "neon")
            self.assertEqual(view["members"][0]["effort"], "high")
            with self.assertRaises(ValueError):
                sm.swarm_action(
                    {"action": "model", "swarm_id": sid, "name": "alpha", "model": "helium"},
                    state=_STATE,
                )
            self._set_members_waiting(sid)
            switched = sm.swarm_action(
                {"action": "model", "swarm_id": sid, "name": "alpha", "model": "helium", "effort": "medium"},
                state=_STATE,
            )
            self.assertEqual(switched["updated"], "alpha")
            member = next(m for m in switched["members"] if m["name"] == "alpha")
            self.assertEqual(member["model"], "helium")
            self.assertEqual(member["effort"], "medium")

    def test_models_action_exposes_effort_tiers(self) -> None:
        res = sm.swarm_action({"action": "models"}, state=_STATE)
        self.assertEqual(res["efforts"], ["auto", "low", "medium", "high"])
        self.assertTrue(res["models"])

    def test_cancel_marks_swarm_cancelled_and_stops_posts(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A")
            sid = view["swarm_id"]
            res = sm.swarm_action({"action": "cancel", "swarm_id": sid}, state=_STATE)
            self.assertEqual(res["status"], "cancelled")
            self.assertEqual(res["members"][0]["status"], "killed")
            with self.assertRaises(ValueError):
                sm.post_message({"swarm_id": sid, "text": "anyone?"})
            board = sm.read_board({"swarm_id": sid})
            self.assertEqual(board["status"], "cancelled")
            self.assertEqual(sm._agent_read_board(sid, "alpha", since=0, limit=5)[0], False)


class SwarmRoundAndBoardTests(_SwarmTestBase):
    def test_apply_round_result_requeues_on_unread_mention_and_stops_at_max_rounds(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A", max_rounds=2)
            sid = view["swarm_id"]
            with sm._swarm_flock(sid):
                swarm = sm._read_swarm_file(sid)
                assert swarm is not None
                member = swarm["members"]["alpha"]
                member["status"] = "waiting"
                swarm["queue"] = []
                sm._append_board_unlocked(swarm, "coordinator", "@alpha more detail needed", wake_mentions=False)
                sm._write_swarm_unlocked(swarm)
                res = {"ok": True, "conversation_id": "c_1", "steps": 2, "tool_calls": 3, "text": "done"}
                sm._apply_round_result_unlocked(swarm, member, res)
                self.assertEqual(member["status"], "working")
                self.assertEqual(member["conversation_id"], "c_1")
                self.assertIn("alpha", swarm["queue"])
                member["rounds"] = 2
                member["status"] = "waiting"
                swarm["queue"] = []
                sm._append_board_unlocked(swarm, "coordinator", "@alpha one more", wake_mentions=False)
                sm._apply_round_result_unlocked(swarm, member, res)
                self.assertEqual(member["status"], "stopped")
                self.assertTrue(any("max_rounds" in e for e in member["errors"]))

    def test_mention_of_worker_at_max_rounds_is_blocked(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A", max_rounds=1)
            sid = view["swarm_id"]
            self._set_members_waiting(sid)
            with sm._swarm_flock(sid):
                swarm = sm._read_swarm_file(sid)
                assert swarm is not None
                swarm["members"]["alpha"]["rounds"] = 1
                sm._write_swarm_unlocked(swarm)
            posted = sm.post_message({"swarm_id": sid, "text": "@alpha wake up"})
            self.assertEqual(posted["woke"], [])
            self.assertEqual([b["name"] for b in posted["blocked"]], ["alpha"])
            swarm = sm._read_swarm_file(sid)
            assert swarm is not None
            self.assertEqual(swarm["members"]["alpha"]["status"], "waiting")

    def test_read_board_since_and_limit_are_bounded(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A")
            sid = view["swarm_id"]
            for i in range(4):
                sm.post_message({"swarm_id": sid, "text": f"message {i}"})
            res = sm.read_board({"swarm_id": sid, "since": 2, "limit": 2})
            self.assertEqual([m["seq"] for m in res["messages"]], [3, 4])
            self.assertTrue(res["truncated"])
            self.assertEqual(res["next_since"], 4)

    def test_wait_for_board_returns_on_new_post_and_times_out(self) -> None:
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            view = self._add(name="alpha", brief="part A")
            sid = view["swarm_id"]
            head = view["board_head"]

            def _post_soon() -> None:
                time.sleep(0.15)
                sm.post_message({"swarm_id": sid, "text": "worker finished"})

            thread = threading.Thread(target=_post_soon, daemon=True)
            thread.start()
            res = sm.wait_for_board({"swarm_id": sid, "since": head, "wait_seconds": 5})
            thread.join(timeout=2)
            self.assertEqual(res["status"], "new_post")
            self.assertEqual(res["messages"][0]["text"], "worker finished")

            timed = sm.wait_for_board(
                {"swarm_id": sid, "since": res["board_head"], "wait_seconds": 0.05}
            )
            self.assertEqual(timed["status"], "timeout")
            self.assertEqual(timed["messages"], [])


class SwarmCoordinatorTests(_SwarmTestBase):
    def _client(self, **overrides: object) -> sm.SwarmCoordinatorClient:
        kwargs = {
            "session_key": "sess_coord",
            "state": _STATE,
            "default_model": "auto",
            "default_effort": "high",
            "default_cwd": str(self.base_dir),
            "default_max_rounds": 5,
            "default_max_concurrency": 2,
        }
        kwargs.update(overrides)
        return sm.SwarmCoordinatorClient(**kwargs)  # type: ignore[arg-type]

    def test_coordinator_client_exposes_tools_and_adds_with_defaults(self) -> None:
        client = self._client()
        lookup = sb._format_tool_catalog({"swarm_coord": client})[1]
        for name in ("add", "post", "read_board", "wait", "model", "kill", "cancel"):
            self.assertIn(f"swarm_coord__{name}", lookup)
        with mock.patch.object(sm, "_worker_alive", return_value=True):
            ok, out = client.call_tool(
                "add",
                {
                    "name": "audit",
                    "brief": "Review slice",
                    "tasks": ["frontend", "backend"],
                    "new_swarm": True,
                },
            )
            self.assertTrue(ok, out)
            view = json.loads(out)
            self.assertEqual(view["added"], ["audit-1", "audit-2"])
            self.assertEqual(view["max_concurrency"], 2)
            self.assertEqual(view["queue"], ["audit-1", "audit-2"])
            member = view["members"][0]
            self.assertEqual(member["model"], "auto")
            self.assertEqual(member["effort"], "high")
            self.assertEqual(member["max_rounds"], 5)
            self.assertEqual(member["cwd"], str(self.base_dir.resolve()))
            sid = view["swarm_id"]
            with sm._swarm_flock(sid):
                swarm = sm._read_swarm_file(sid)
                assert swarm is not None
                for m in swarm["members"].values():
                    m["status"] = "waiting"
                swarm["queue"] = []
                sm._write_swarm_unlocked(swarm)

            ok_post, post_out = client.call_tool("post", {"text": "@audit-1 status?"})
            self.assertTrue(ok_post, post_out)
            self.assertEqual(json.loads(post_out)["woke"], ["audit-1"])
            ok_read, read_out = client.call_tool("read_board", {"since": 0, "limit": 5})
            self.assertTrue(ok_read, read_out)
            self.assertIn("status?", read_out)
            head = json.loads(read_out)["board_head"]
            ok_wait, wait_out = client.call_tool("wait", {"since": head, "wait_seconds": 0.05})
            self.assertTrue(ok_wait, wait_out)
            self.assertEqual(json.loads(wait_out)["status"], "timeout")
            with sm._swarm_flock(sid):
                swarm = sm._read_swarm_file(sid)
                assert swarm is not None
                swarm["members"]["audit-1"]["status"] = "waiting"
                sm._write_swarm_unlocked(swarm)
            ok_model, model_out = client.call_tool("model", {"name": "audit-1", "model": "helium", "effort": "medium"})
            self.assertTrue(ok_model, model_out)
            m_view = next(m for m in json.loads(model_out)["members"] if m["name"] == "audit-1")
            self.assertEqual((m_view["model"], m_view["effort"]), ("helium", "medium"))
            ok_kill, kill_out = client.call_tool("kill", {"name": "audit-2"})
            self.assertTrue(ok_kill, kill_out)
            self.assertEqual(json.loads(kill_out)["killed"], "audit-2")
            ok_cancel, cancel_out = client.call_tool("cancel", {})
            self.assertTrue(ok_cancel, cancel_out)
            self.assertEqual(json.loads(cancel_out)["status"], "cancelled")

    def test_coordinator_client_reports_errors_fail_closed(self) -> None:
        client = self._client(session_key="sess_missing")
        ok, msg = client.call_tool("unknown_tool", {})
        self.assertFalse(ok)
        self.assertIn("Unknown swarm coordinator tool", msg)
        ok, msg = client.call_tool("post", {"text": "hello"})
        self.assertFalse(ok)
        self.assertIn("Swarm coordinator error", msg)

    def test_build_orchestrator_prompt_carries_protocol_and_task(self) -> None:
        prompt = sm.build_orchestrator_prompt(
            "Audit repo X",
            session_key="sess_prompt",
            cwd="D:/ws",
            max_rounds=6,
            max_concurrency=2,
            max_steps=35,
        )
        self.assertIn("[agx Swarm Orchestrator Mode]", prompt)
        self.assertIn("swarm_coord__add", prompt)
        self.assertIn("swarm_coord__wait", prompt)
        self.assertIn("max_rounds=6", prompt)
        self.assertIn("max_concurrency=2", prompt)
        self.assertIn("max_steps=35", prompt)
        self.assertIn("Audit repo X", prompt)

    def test_swarm_orchestrate_tool_forwards_thin_host_config(self) -> None:
        captured: dict[str, object] = {}

        def _fake_relay_chat(args: dict) -> dict:
            captured.update(args)
            return {"status": "running", "task_id": "gt_fake"}

        with mock.patch.object(ms, "_tool_relay_chat", side_effect=_fake_relay_chat):
            res = ms._tool_swarm_orchestrate(
                {
                    "prompt": "Fix the failing tests",
                    "session_key": "sess_host",
                    "cwd": str(self.base_dir),
                    "max_steps": 35,
                    "max_rounds": 6,
                    "max_concurrency": 2,
                    "local_context": "pytest -q fails",
                    "wait_seconds": 1,
                }
            )
        self.assertEqual(res["task_id"], "gt_fake")
        cfg = captured["_snapgent_cfg"]
        assert isinstance(cfg, dict)
        self.assertTrue(cfg["swarm_orchestrator"])
        self.assertEqual(cfg["max_steps"], 35)
        self.assertEqual(cfg["max_rounds"], 6)
        self.assertEqual(cfg["max_concurrency"], 2)
        self.assertEqual(cfg["cwd"], str(Path(self.base_dir).resolve()))
        self.assertEqual(captured["session_key"], ms.normalize_relay_session_key("sess_host"))
        prompt = str(captured["prompt"])
        self.assertIn("[agx Swarm Orchestrator Mode]", prompt)
        self.assertIn("Fix the failing tests", prompt)
        self.assertEqual(captured["local_context"], "pytest -q fails")
        with self.assertRaises(ValueError):
            ms._tool_swarm_orchestrate({"prompt": "  "})

    def test_build_snapgent_extra_clients_only_for_orchestrator(self) -> None:
        self.assertIsNone(
            ms._build_snapgent_extra_clients(
                {}, relay_session_key="sess_x", state=_STATE, model="auto", effort="high"
            )
        )
        extras = ms._build_snapgent_extra_clients(
            {"swarm_orchestrator": True, "cwd": str(self.base_dir), "max_rounds": 4, "max_concurrency": 2},
            relay_session_key="sess_x",
            state=_STATE,
            model="auto",
            effort="high",
        )
        assert extras is not None
        self.assertEqual(set(extras), {"swarm_coord"})
        coord = extras["swarm_coord"]
        self.assertIsInstance(coord, sm.SwarmCoordinatorClient)
        self.assertEqual(coord.session_key, ms.normalize_relay_session_key("sess_x"))
        self.assertEqual(coord.default_max_rounds, 4)
        self.assertEqual(coord.default_max_concurrency, 2)
        self.assertEqual(coord.default_cwd, str(self.base_dir))

    def test_swarm_mode_defaults_and_persists_per_session(self) -> None:
        read = ms._tool_swarm_mode({"session_key": "sess_mode"})
        self.assertEqual(read["mode"], "gemini_web")
        self.assertFalse(read["updated"])
        self.assertEqual(read["options"], ["gemini_web", "host"])
        switched = ms._tool_swarm_mode({"session_key": "sess_mode", "mode": "host"})
        self.assertEqual(switched["mode"], "host")
        self.assertTrue(switched["updated"])
        reread = ms._tool_swarm_mode({"session_key": "sess_mode"})
        self.assertEqual(reread["mode"], "host")
        # Other sessions keep the default orchestrator.
        other = ms._tool_swarm_mode({"session_key": "sess_other"})
        self.assertEqual(other["mode"], "gemini_web")
        back = ms._tool_swarm_mode({"session_key": "sess_mode", "mode": "gemini_web"})
        self.assertEqual(back["mode"], "gemini_web")
        with self.assertRaises(ValueError):
            ms._tool_swarm_mode({"session_key": "sess_mode", "mode": "bogus"})

    def test_swarm_orchestrate_rejects_host_mode_orchestrator(self) -> None:
        ms._tool_swarm_mode({"session_key": "sess_hostmode", "mode": "host"})
        with mock.patch.object(ms, "_tool_relay_chat", side_effect=AssertionError("must not forward")):
            with self.assertRaises(RuntimeError):
                ms._tool_swarm_orchestrate({"prompt": "Audit repo", "session_key": "sess_hostmode"})

    def _run_hook(self, payload: dict) -> dict:
        env = os.environ.copy()
        env["AGX_HOME"] = str(self.base_dir)
        proc = subprocess.run(
            [sys.executable, "-c", mra._PRE_INVOCATION_SCRIPT],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip() or "{}")

    def test_natural_language_swarm_injects_guidance_even_when_relay_off(self) -> None:
        relays = self.base_dir / "mcp_relays"
        relays.mkdir(parents=True, exist_ok=True)
        (relays / "convabc.json").write_text(
            json.dumps({"relay_enabled": False, "swarm_orchestrator": "host"}),
            encoding="utf-8",
        )
        out = self._run_hook(
            {
                "conversationId": "convAbc",
                "invocationNum": 0,
                "lastUserInput": "pakai swarm di gemini web dengan orkestrator host: audit repo ini",
            }
        )
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[Gemini Web Swarm Mode]", msg)
        self.assertIn("current_orchestrator=host", msg)
        self.assertIn("NO slash command", msg)
        self.assertIn("agx_swarm_mode", msg)
        self.assertIn("agx_swarm(action='add'", msg)
        self.assertIn("agx_swarm_orchestrate", msg)
        self.assertIn("convabc", msg)

        claude_out = self._run_hook(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "sessNL",
                "prompt": "gunakan swarm, orkestrator gemini web: fix failing tests",
            }
        )
        cmsg = claude_out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[Gemini Web Swarm Mode]", cmsg)
        self.assertIn("current_orchestrator=gemini_web", cmsg)
        self.assertIn("agx_swarm_orchestrate", cmsg)

        # Plain chat with relay off stays untouched.
        self.assertEqual(
            self._run_hook({"conversationId": "convAbc", "invocationNum": 0, "lastUserInput": "halo, apa kabar?"}),
            {},
        )

    def test_opencode_plugin_and_commands_carry_natural_language_swarm_rule(self) -> None:
        plugin = mra._OPENCODE_RELAY_PLUGIN_TS
        self.assertIn("MARKER_SWARM", plugin)
        self.assertIn("wantsSwarm", plugin)
        self.assertIn("NO slash command is needed", plugin)
        cmd_md = mra._build_opencode_one_click_cmd_md(
            {"slug": "neon", "model_arg": "neon", "effort": "high", "menu_label": "Neon", "short_desc": "desc"}
        )
        self.assertIn("natural-language swarm requests need NO slash command", cmd_md)
        self.assertIn("agx_swarm_mode", cmd_md)


class SwarmWiringTests(_SwarmTestBase):
    def test_mcp_tools_registered_and_handlers_present(self) -> None:
        names = {t["name"] for t in ms.TOOL_DEFINITIONS}
        for expected in (
            "agx_swarm_orchestrate",
            "agx_swarm_mode",
            "agx_swarm",
            "agx_swarm_post",
            "agx_swarm_read_board",
            "agx_swarm_wait",
        ):
            self.assertIn(expected, names)
            self.assertIn(expected, ms._TOOL_HANDLERS)
        swarm_def = next(t for t in ms.TOOL_DEFINITIONS if t["name"] == "agx_swarm")
        self.assertEqual(
            swarm_def["inputSchema"]["properties"]["action"]["enum"],
            ["status", "models", "add", "model", "kill", "title", "cancel"],
        )
        effort_enum = swarm_def["inputSchema"]["properties"]["effort"]["enum"]
        self.assertEqual(effort_enum, ["auto", "low", "medium", "high"])

    def test_worker_alive_probe_accepts_swarm_marker(self) -> None:
        self.assertFalse(
            ms._is_expected_worker_alive(0, "sw_test1234", 0, marker="_swarm-worker")
        )

    def test_snapgent_loop_accepts_extra_clients(self) -> None:
        import inspect

        sig = inspect.signature(sb.run_snapgent_loop)
        self.assertIn("extra_clients", sig.parameters)

    def test_swarm_worker_subcommand_registered(self) -> None:
        self.assertIn("_swarm-worker", ga.KNOWN_SUBCOMMANDS)
        parser = ga.build_parser()
        args = parser.parse_args(["_swarm-worker", "sw_test1234", "tok123"])
        self.assertEqual(args.swarm_id, "sw_test1234")
        self.assertEqual(args.worker_token, "tok123")
        self.assertTrue(callable(args.func))

    def test_swarm_slash_commands_generated_for_all_harnesses(self) -> None:
        t = self.base_dir
        host_name = "gemini-web-neon-swarm-host-orchestrator"
        web_name = "gemini-web-neon-swarm-gemini-web-orchestrator"

        mra.install_claude_code_agents(
            claude_home=t / "claude",
            claude_json_path=t / "claude.json",
            claude_settings_path=t / "claude-settings.json",
            merge_mcp=False,
            state=_STATE,
        )
        claude_host = (t / "claude" / "commands" / f"{host_name}.md").read_text(encoding="utf-8")
        claude_web = (t / "claude" / "commands" / f"{web_name}.md").read_text(encoding="utf-8")
        self.assertIn(mra.SWARM_CMD_MARKER, claude_host)
        self.assertIn('agx_swarm_mode(session_key=<session_key>, mode="host")', claude_host)
        self.assertIn("relay_enabled=false", claude_host)
        self.assertIn('agx_swarm_mode(session_key=<session_key>, mode="gemini_web")', claude_web)
        self.assertIn("relay_enabled=true", claude_web)
        self.assertIn("agx_swarm_orchestrate", claude_web)

        mra.install_opencode_relay(opencode_dir=t / "opencode", state=_STATE)
        self.assertTrue((t / "opencode" / "commands" / f"{host_name}.md").is_file())
        self.assertTrue((t / "opencode" / "commands" / "gemini-web-swarm-host-orchestrator.md").is_file())

        mra.install_cursor_relay(cursor_dir=t / "cursor", state=_STATE)
        self.assertTrue((t / "cursor" / "commands" / f"{web_name}.md").is_file())

        mra.install_codex_relay(codex_dir=t / "codex", state=_STATE)
        self.assertTrue((t / "codex" / "prompts" / f"{host_name}.md").is_file())

        mra.install_gemini_cli_relay(gemini_dir=t / "gemini", state=_STATE)
        gm_toml = (t / "gemini" / "commands" / f"{host_name}.toml").read_text(encoding="utf-8")
        self.assertIn(mra.SWARM_CMD_MARKER, gm_toml)
        self.assertIn('mode=\\"host\\"', gm_toml)
        self.assertIn("prompt =", gm_toml)

        mra.install_windsurf_relay(windsurf_dir=t / "windsurf", state=_STATE)
        self.assertTrue((t / "windsurf" / "workflows" / f"{host_name}.md").is_file())

        mra.install_roo_relay(roo_dir=t / "roo", state=_STATE)
        self.assertTrue((t / "roo" / "commands" / f"{web_name}.md").is_file())
        self.assertIn("agx", json.loads((t / "roo" / "mcp_settings.json").read_text(encoding="utf-8"))["mcpServers"])

        plugin = mra.materialize_antigravity_plugin(t / "plugin", state=_STATE)
        agy_host = (plugin / "skills" / host_name / "SKILL.md").read_text(encoding="utf-8")
        agy_web = (plugin / "skills" / web_name / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f"name: {host_name}", agy_host)
        self.assertIn('mode="host"', agy_host)
        self.assertIn('mode="gemini_web"', agy_web)
        self.assertIn("agx_swarm_orchestrate", agy_web)

    def test_swarm_slash_commands_do_not_clobber_user_files_or_leave_stale(self) -> None:
        t = self.base_dir
        claude_cmds = t / "claude" / "commands"
        claude_cmds.mkdir(parents=True, exist_ok=True)
        custom = claude_cmds / "gemini-web-neon-swarm-host-orchestrator.md"
        custom.write_text("---\ndescription: my custom command\n---\nUSER OWN\n", encoding="utf-8")
        mra.install_claude_code_agents(
            claude_home=t / "claude",
            claude_json_path=t / "claude.json",
            claude_settings_path=t / "claude-settings.json",
            merge_mcp=False,
            state=_STATE,
            refresh_assets_only=True,
        )
        self.assertIn("USER OWN", custom.read_text(encoding="utf-8"))

        # OpenCode/Cursor/Codex prune keeps generated swarm commands, deletes stale generated ones, leaves user files.
        oc_cmds = t / "opencode" / "commands"
        oc_cmds.mkdir(parents=True, exist_ok=True)
        (oc_cmds / "gemini-web-neon-swarm-host-orchestrator.md").write_text("---\ndescription: mine\n---\nUSER OWN\n", encoding="utf-8")
        (oc_cmds / "gemini-web-stale-model.md").write_text("Call agx_mcp_model here\n", encoding="utf-8")
        mra.install_opencode_relay(opencode_dir=t / "opencode", state=_STATE)
        self.assertIn("USER OWN", (oc_cmds / "gemini-web-neon-swarm-host-orchestrator.md").read_text(encoding="utf-8"))
        self.assertFalse((oc_cmds / "gemini-web-stale-model.md").exists())
        self.assertTrue((oc_cmds / "gemini-web-neon-swarm-gemini-web-orchestrator.md").is_file())
        self.assertIn(mra.SWARM_CMD_MARKER, (oc_cmds / "gemini-web-neon-swarm-gemini-web-orchestrator.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
