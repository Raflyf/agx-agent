#!/usr/bin/env python3
"""Unit tests for snapgent_bridge portability, tool-call parsing, and fallback local tools."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import snapgent_bridge as sb  # noqa: E402


class TestSnapgentBridge(unittest.TestCase):
    def test_parse_fenced_command_and_ignore_plain_json(self) -> None:
        calls, errs = sb._parse_tool_calls(
            "Inspecting:\n```json\n{\"command\": \"read_file\", \"params\": {\"path\": \"a.txt\"}}\n```"
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tool"], "read_file")
        self.assertEqual(calls[0]["args"], {"path": "a.txt"})
        self.assertEqual(errs, [])

        calls2, errs2 = sb._parse_tool_calls("Summary:\n```json\n{\"status\": \"ok\", \"count\": 3}\n```")
        self.assertEqual(calls2, [])
        self.assertEqual(errs2, [])

    def test_parse_truncated_command_reports_error(self) -> None:
        calls, errs = sb._parse_tool_calls("```json\n{\"command\": \"write_file\", \"params\": {\"content\": \"half")
        self.assertEqual(calls, [])
        self.assertEqual(len(errs), 1)

        calls2, errs2 = sb._parse_tool_calls("<<TOOL_CALL>>\n{\"tool\": \"write_file\"")
        self.assertEqual(calls2, [])
        self.assertEqual(len(errs2), 1)

    def test_builtin_local_client_crud_and_write_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            outside = Path(tmp) / "secret.txt"
            outside.write_text("hello", encoding="utf-8")

            cli = sb.BuiltinLocalClient(cwd=str(ws))
            ok, _ = cli.call_tool("write_file", {"path": "sub/test.txt", "content": "alpha\nbeta"})
            self.assertTrue(ok)

            ok, content = cli.call_tool("read_file", {"path": "sub/test.txt"})
            self.assertTrue(ok)
            self.assertEqual(content, "alpha\nbeta")

            ok, _ = cli.call_tool("edit_file", {"path": "sub/test.txt", "old_text": "beta", "new_text": "gamma"})
            self.assertTrue(ok)
            ok, content2 = cli.call_tool("read_file", {"path": "sub/test.txt"})
            self.assertEqual(content2, "alpha\ngamma")

            ok, hits = cli.call_tool("search_files", {"query": "gamma"})
            self.assertTrue(ok)
            self.assertIn("gamma", hits)

            ok_read_out, out_txt = cli.call_tool("read_file", {"path": str(outside)})
            self.assertTrue(ok_read_out)
            self.assertEqual(out_txt, "hello")

            ok_write_out, err_txt = cli.call_tool("write_file", {"path": str(outside), "content": "nope"})
            self.assertFalse(ok_write_out)
            self.assertIn("must stay inside workspace", err_txt)

    def test_resolve_snapgent_config_and_http_sse_parse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"mcpServers": {"vscode": {"command": "echo"}}}), encoding="utf-8")
            resolved = sb._resolve_snapgent_config(cwd=tmp)
            self.assertEqual(resolved, cfg.resolve())

        http_cli = sb.McpHttpClient("context7", "https://mcp.context7.com/mcp")
        res = http_cli._parse_rpc_body(
            'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"query-docs"}]}}\n',
            1,
        )
        self.assertEqual(res["tools"][0]["name"], "query-docs")

    def test_extract_modified_paths_and_tool_classification(self) -> None:
        self.assertTrue(sb._is_write_tool("apply_edits"))
        self.assertTrue(sb._is_write_tool("write_file"))
        self.assertFalse(sb._is_write_tool("read_file"))
        self.assertTrue(sb._is_verify_tool("run_checks"))
        self.assertTrue(sb._is_verify_tool("browser_fetch"))
        self.assertFalse(sb._is_verify_tool("write_file"))

        paths = sb._extract_modified_paths({
            "path": "a.py",
            "edits": [{"path": "b.py"}, {"path": "a.py"}, {"path": "c.js"}],
        })
        self.assertEqual(paths, ["a.py", "b.py", "c.js"])

    def test_universal_harness_installers_and_mcp_instructions(self) -> None:
        import mcp_relay_agent as mra
        import mcp_server as ms

        init_resp = ms._handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        instr = init_resp["result"]["instructions"]
        self.assertIn("agx_mcp_model", instr)
        self.assertIn("Gemini Web-First Routing", instr)
        self.assertIn("Host Direct Exception", instr)
        self.assertIn("ordinary light casual conversation/chit-chat", instr)
        self.assertIn("when in doubt, forward to Gemini Web", instr)
        self.assertIn("Orchestrator Verification & Triage", instr)
        self.assertNotIn("Smart Complexity Routing", instr)

        fake_state = {
            "logged_in": True,
            "available_models": [
                {"id": "e6fa609c3fa255c0", "title": "Neon", "description": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
                {"id": "56fdd199312815e2", "title": "Hydrogen", "description": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            oc_files = mra.install_opencode_relay(opencode_dir=t / "opencode", state=fake_state)
            oc_plugin = (t / "opencode" / "plugins" / "agx-relay.ts").read_text(encoding="utf-8")
            oc_neon = (t / "opencode" / "commands" / "gemini-web-neon.md").read_text(encoding="utf-8")
            self.assertIn("GEMINI WEB-FIRST ROUTING", oc_plugin)
            self.assertIn("HOST DIRECT EXCEPTION (NARROW)", oc_plugin)
            self.assertIn("ordinary light casual conversation/chit-chat", oc_plugin)
            self.assertIn("Orchestrator Verification & Triage", oc_plugin)
            self.assertNotIn("FAST HOST PATH", oc_plugin)
            self.assertIn("Gemini Web-First Routing", oc_neon)
            self.assertIn("ordinary light casual conversation/chit-chat", oc_neon)
            self.assertIn("agx_relay_chat", oc_neon)
            self.assertIn("agx_snapgent_run", oc_neon)
            self.assertTrue((t / "opencode" / "commands" / "gemini-web-hydrogen.md").is_file())
            self.assertTrue((t / "opencode" / "commands" / "gemini-web-auto.md").is_file())
            self.assertTrue((t / "opencode" / "commands" / "gemini-web-off.md").is_file())
            self.assertIn("mcp", json.loads((t / "opencode" / "opencode.json").read_text(encoding="utf-8")))
            self.assertGreaterEqual(len(oc_files), 6)

            mra.install_cursor_relay(cursor_dir=t / "cursor", state=fake_state)
            cursor_rule = (t / "cursor" / "rules" / "agx-relay.mdc").read_text(encoding="utf-8")
            self.assertIn("Gemini Web Relay Path (Default)", cursor_rule)
            self.assertIn("Host Direct Exception (Narrow)", cursor_rule)
            self.assertIn("ordinary light casual conversation/chit-chat", cursor_rule)
            self.assertIn("Orchestrator Verification & Triage", cursor_rule)
            self.assertNotIn("Fast Host Path", cursor_rule)
            self.assertIn("agx", json.loads((t / "cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"])

            mra.install_codex_relay(codex_dir=t / "codex", state=fake_state)
            codex_neon = (t / "codex" / "prompts" / "gemini-web-neon.md").read_text(encoding="utf-8")
            self.assertIn("Gemini Web-First Routing", codex_neon)
            self.assertIn("Host Direct Exception (Narrow)", codex_neon)
            self.assertIn("ordinary light casual conversation/chit-chat", codex_neon)
            self.assertNotIn("Fast Host Path", codex_neon)
            self.assertIn("[mcp_servers.agx]", (t / "codex" / "config.toml").read_text(encoding="utf-8"))

            gm_files = mra.install_gemini_cli_relay(gemini_dir=t / "gemini")
            self.assertEqual(len(gm_files), 1)
            self.assertIn("agx", json.loads((t / "gemini" / "settings.json").read_text(encoding="utf-8"))["mcpServers"])

            ws_files = mra.install_windsurf_relay(windsurf_dir=t / "windsurf")
            self.assertEqual(len(ws_files), 1)
            self.assertIn("agx", json.loads((t / "windsurf" / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"])



if __name__ == "__main__":
    unittest.main()
