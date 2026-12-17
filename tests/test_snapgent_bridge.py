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


if __name__ == "__main__":
    unittest.main()
