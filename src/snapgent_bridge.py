#!/usr/bin/env python3
"""agx <-> snapgentV4 stdio MCP bridge and autonomous tool-calling loop.

Connects Gemini Web (via agx) directly to snapgentV4's `vscode_mcp.exe` and
configured MCP servers, global rules (`~/.gemini/config/AGENTS.md`), and
global skills (`~/.gemini/config/skills/`), so Gemini Web can read/write files
and run commands directly while returning only a concise summary to the host.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

_SNAPGENT_DIR_CANDIDATES = (
    "snapgent-connector-main-rebuild-rust",
    "snapgent-connector-rebuild",
    "snapgent",
)
_GLOBAL_MCP_CANDIDATES = (
    Path.home() / ".gemini" / "config" / "mcp_config.json",
    Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
    Path.home() / ".gemini" / "settings.json",
    Path.home() / ".claude.json",
    Path.home() / ".cursor" / "mcp.json",
    Path.home() / ".codeium" / "windsurf" / "mcp_config.json",
)
_PLUGINS_DIR_CANDIDATES = (
    Path.home() / ".gemini" / "config" / "plugins",
    Path.home() / ".gemini" / "antigravity" / "plugins",
)
_GLOBAL_RULES_CANDIDATES = (
    Path.home() / ".gemini" / "config" / "AGENTS.md",
    Path.home() / ".gemini" / "GEMINI.md",
    Path.home() / ".claude" / "CLAUDE.md",
    Path.home() / ".config" / "opencode" / "AGENTS.md",
    Path.home() / ".codex" / "AGENTS.md",
)
_GLOBAL_SKILLS_CANDIDATES = (
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".gemini" / "antigravity" / "skills",
    Path.home() / ".claude" / "skills",
    Path.home() / ".agents" / "skills",
)

_SKIP_SERVERS = frozenset({"agx", "gemini", "agx-relay_gemini", "tavily"})
_SKIP_PLUGINS = frozenset({"agx-relay", "tavily"})
_TOOL_CALL_RE = re.compile(r"<<TOOL_CALL>>\s*(.*?)\s*<</TOOL_CALL>>", re.DOTALL)
_FENCED_JSON_RE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)
_WRITE_TOOL_HINTS = ("write", "edit", "patch", "delete", "create", "apply", "rename", "move")
_VERIFY_TOOL_HINTS = (
    "run_command",
    "run_tests",
    "run_project_script",
    "run_checks",
    "ctx_execute",
    "ctx_batch",
    "browser_fetch",
    "browser_evaluate",
    "browser_extract",
    "browser_screenshot",
    "browser_observe",
    "make_request",
    "session_make_request",
)
_COMMAND_TOOL_NAMES = frozenset({
    "run_command",
    "run_shell",
    "shell",
    "exec",
    "execute_command",
    "run_terminal_cmd",
})


def _tools_expose_command_runner(tools: list[dict[str, Any]] | None) -> bool:
    """Return True when an MCP server exposes arbitrary shell execution (e.g. snapgent `vscode`)."""
    return any(
        isinstance(t, dict)
        and str(t.get("name") or "").strip().lower() in _COMMAND_TOOL_NAMES
        for t in (tools or [])
    )


def _should_attach_kill_job(tools: list[dict[str, Any]] | None, *, platform: str | None = None) -> bool:
    """Command-runner MCP servers must keep deliberately detached children (e.g. hosted servers) alive."""
    plat = sys.platform if platform is None else platform
    return plat == "win32" and not _tools_expose_command_runner(tools)


def _command_hygiene_error(
    tool_name: str,
    args: dict[str, Any],
    *,
    platform: str | None = None,
) -> str | None:
    """Fail closed on Windows shell commands that cmd.exe /c would misparse into stray redirection files."""
    plat = sys.platform if platform is None else platform
    if plat != "win32" or str(tool_name or "").strip().lower() != "run_command":
        return None
    cmd = str(args.get("command") or "")
    extra_raw = args.get("args")
    extra = [str(x) for x in extra_raw] if isinstance(extra_raw, list) else []
    combined = cmd + ((" " + " ".join(extra)) if extra else "")
    if "\n" in combined or "\r" in combined:
        return (
            "Blocked unsafe Windows run_command: multiline commands are parsed by cmd.exe /c and can "
            "create stray redirection files. Write the script to a temporary .py/.ps1 file with "
            "write_file, run it by path, then delete the temp file."
        )
    low = " " + combined.lower() + " "
    is_inline = bool(re.search(r"\s(?:-c|-e|-command|/c)\s", low)) and bool(
        re.search(r"[\s\"'\\/](?:python[\d.]*|py|node|powershell|pwsh)(?:\.exe)?[\s\"']", low)
    )
    if not is_inline:
        return None
    # Only double quotes protect shell metacharacters from cmd.exe; single quotes are literal to cmd.exe.
    unquoted = re.sub(r'"(?:[^"\\]|\\.)*"', "", combined)
    scan = re.sub(r"[012]?>&[012]", "", unquoted)
    scan = re.sub(r"[012]?>\s*nul\b", "", scan, flags=re.IGNORECASE)
    if any(ch in scan for ch in "<>|&"):
        return (
            "Blocked unsafe Windows run_command: inline interpreter code (-c/-e/-Command) contains unquoted "
            "shell metacharacters (<, >, |, &) that cmd.exe /c treats as redirection/pipes and can create "
            "stray files. Write the code to a temporary .py/.ps1 file with write_file, run that file, then "
            "delete it. Double-quote only simple arguments without metacharacters."
        )
    return None


def _is_write_tool(tool_name: str) -> bool:
    low = (tool_name or "").lower()
    return any(h in low for h in _WRITE_TOOL_HINTS)


def _is_verify_tool(tool_name: str) -> bool:
    low = (tool_name or "").lower()
    return any(h in low for h in _VERIFY_TOOL_HINTS)


def _extract_modified_paths(t_args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("path", "file_path", "target", "destination"):
        val = str(t_args.get(key) or "").strip()
        if val and val not in paths:
            paths.append(val)
    edits = t_args.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                val = str(item.get("path") or "").strip()
                if val and val not in paths:
                    paths.append(val)
    return paths


def _path_key(raw: str, cwd: str) -> str:
    """Normalize a tool path for set-like comparisons (case-insensitive on Windows)."""
    p = Path(str(raw or ""))
    if not p.is_absolute():
        p = Path(cwd) / p
    try:
        return os.path.normcase(str(p.resolve()))
    except OSError:
        return os.path.normcase(str(p))


def _attach_win32_kill_on_close_job(proc: subprocess.Popen[Any]) -> int | None:
    """Attach a Windows Job Object with KILL_ON_JOB_CLOSE so child trees (npx/node/pythonw) never orphan."""
    raw_h = getattr(proc, "_handle", None)
    if sys.platform != "win32" or not raw_h:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64),
                        ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64),
                        ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        h_job = k32.CreateJobObjectW(None, None)
        if not h_job:
            return None
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info))
        if k32.AssignProcessToJobObject(h_job, wintypes.HANDLE(int(raw_h))):
            return int(h_job)
        k32.CloseHandle(h_job)
    except Exception:  # noqa: BLE001
        pass
    return None


def _close_win32_job(h_job: int | None) -> None:
    if sys.platform != "win32" or not h_job:
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle(wintypes.HANDLE(int(h_job)))
    except Exception:  # noqa: BLE001
        pass


class McpStdioClient:
    """Minimal stdlib JSON-RPC 2.0 stdio MCP client."""

    def __init__(
        self,
        name: str,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> None:
        self.name = name
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._win_job: int | None = None
        self._preserve_command_children = False
        self._q: queue.Queue[str | None] = queue.Queue()
        self._next_id = 1
        self._lock = threading.Lock()
        self.tools: list[dict[str, Any]] = []

    def start(self, timeout: float = 15.0) -> None:
        proc_env = dict(os.environ)
        proc_env.update(self.env)
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": proc_env,
        }
        if self.cwd and Path(self.cwd).is_dir():
            kwargs["cwd"] = self.cwd
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        self._proc = subprocess.Popen([self.command, *self.args], **kwargs)

        def _reader() -> None:
            assert self._proc and self._proc.stdout
            try:
                for line in self._proc.stdout:
                    self._q.put(line)
            finally:
                self._q.put(None)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agx-snapgent", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        self._notify("notifications/initialized", {})
        res = self._request("tools/list", {}, timeout=timeout)
        self.tools = list((res or {}).get("tools") or [])
        # Do not put shell-command servers in a KILL_ON_JOB_CLOSE job: background servers started by
        # run_command would inherit the job and die when the tool bridge closes at task handover.
        self._preserve_command_children = _tools_expose_command_runner(self.tools)
        if self._proc and _should_attach_kill_job(self.tools):
            self._win_job = _attach_win32_kill_on_close_job(self._proc)

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            return
        msg = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False)
        self._proc.stdin.write(msg + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        with self._lock:
            if not self._proc or not self._proc.stdin:
                raise RuntimeError(f"MCP server {self.name} is not running")
            req_id = self._next_id
            self._next_id += 1
            msg = json.dumps(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
                ensure_ascii=False,
            )
            self._proc.stdin.write(msg + "\n")
            self._proc.stdin.flush()

            deadline = time.monotonic() + timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"MCP {self.name}.{method} timed out after {timeout}s")
                try:
                    line = self._q.get(timeout=min(1.0, rem))
                except queue.Empty:
                    if self._proc.poll() is not None:
                        raise RuntimeError(f"MCP {self.name} exited (code={self._proc.returncode})")
                    continue
                if line is None:
                    raise RuntimeError(f"MCP {self.name} closed stdout")
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if obj.get("id") != req_id:
                    continue
                if "error" in obj and obj["error"]:
                    raise RuntimeError(f"MCP {self.name}.{method} error: {obj['error']}")
                return obj.get("result")

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float = 60.0) -> tuple[bool, str]:
        res = self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            timeout=timeout,
        )
        is_err = bool((res or {}).get("isError"))
        parts: list[str] = []
        for item in (res or {}).get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return (not is_err), "\n".join(parts)

    def close(self) -> None:
        proc = self._proc
        if not proc:
            return
        self._proc = None
        preserve = self._preserve_command_children
        self._preserve_command_children = False
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        if self._win_job is not None:
            _close_win32_job(self._win_job)
            self._win_job = None
        elif sys.platform == "win32" and not preserve and getattr(proc, "pid", None):
            # Kill the wrapper tree only for non-command servers; command runners may own detached services.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    timeout=5,
                    check=False,
                )
            except Exception:  # noqa: BLE001
                pass


class McpHttpClient:
    """Minimal stdlib Streamable HTTP / SSE MCP client for serverUrl MCPs."""

    def __init__(self, name: str, url: str, headers: dict[str, str] | None = None) -> None:
        self.name = name
        self.url = url
        self.headers = dict(headers or {})
        self._session_id = ""
        self._next_id = 1
        self._lock = threading.Lock()
        self.tools: list[dict[str, Any]] = []

    def _parse_rpc_body(self, raw_text: str, req_id: int) -> Any:
        txt = (raw_text or "").strip()
        if not txt:
            return None
        candidates: list[str] = []
        if txt.startswith("{"):
            candidates.append(txt)
        else:
            for line in txt.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    candidates.append(line[5:].strip())
        for cand in candidates:
            if not cand or cand == "[DONE]":
                continue
            try:
                obj = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("id") == req_id:
                if "error" in obj and obj["error"]:
                    raise RuntimeError(f"MCP {self.name} error: {obj['error']}")
                return obj.get("result")
        return None

    def _request(self, method: str, params: dict[str, Any], *, timeout: float = 20.0, notify: bool = False) -> Any:
        with self._lock:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
            req_id = 0
            if not notify:
                req_id = self._next_id
                self._next_id += 1
                payload["id"] = req_id
            hdrs = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **self.headers,
            }
            if self._session_id:
                hdrs["mcp-session-id"] = self._session_id
            req = urllib.request.Request(
                self.url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                if notify:
                    return None
                return self._parse_rpc_body(resp.read().decode("utf-8", errors="replace"), req_id)

    def start(self, timeout: float = 12.0) -> None:
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agx-snapgent", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        try:
            self._request("notifications/initialized", {}, timeout=5.0, notify=True)
        except Exception:
            pass
        res = self._request("tools/list", {}, timeout=timeout)
        self.tools = list((res or {}).get("tools") or [])

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float = 45.0) -> tuple[bool, str]:
        res = self._request("tools/call", {"name": tool_name, "arguments": arguments}, timeout=timeout)
        is_err = bool((res or {}).get("isError"))
        parts: list[str] = []
        for item in (res or {}).get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return (not is_err), "\n".join(parts)

    def close(self) -> None:
        return


class BuiltinLocalClient:
    """Zero-dependency stdlib workspace fallback when snapgent/vscode MCP is absent on the host."""

    tools = [
        {
            "name": "list_dir",
            "description": "List entries in a directory inside workspace or local disk.",
            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
        {
            "name": "read_file",
            "description": "Read a UTF-8 text file from workspace or local disk.",
            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
        {
            "name": "write_file",
            "description": "Write or overwrite a UTF-8 file inside the workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
        {
            "name": "edit_file",
            "description": "Replace an exact unique substring inside a workspace file.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
        {
            "name": "search_files",
            "description": "Search text recursively in files under workspace or path.",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "path": {"type": "string"}},
                "required": ["query"],
            },
        },
        {
            "name": "run_command",
            "description": "Run a shell/executable command inside the workspace directory.",
            "inputSchema": {
                "type": "object",
                "properties": {"command": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}}},
                "required": ["command"],
            },
        },
    ]

    def __init__(self, cwd: str) -> None:
        self.name = "local"
        self.cwd = Path(cwd).resolve()

    def start(self, timeout: float = 5.0) -> None:
        return

    def close(self) -> None:
        return

    def _resolve_read(self, raw: str) -> Path:
        p = Path(raw).expanduser()
        return p.resolve() if p.is_absolute() else (self.cwd / p).resolve()

    def _resolve_write(self, raw: str) -> Path:
        p = self._resolve_read(raw)
        if not p.is_relative_to(self.cwd):
            raise PermissionError(f"Write path '{p}' must stay inside workspace '{self.cwd}'")
        return p

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float = 60.0) -> tuple[bool, str]:
        try:
            if tool_name == "list_dir":
                target = self._resolve_read(str(arguments.get("path") or "."))
                if not target.is_dir():
                    return False, f"Not a directory: {target}"
                items = sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())
                return True, "\n".join(items[:300])
            if tool_name == "read_file":
                target = self._resolve_read(str(arguments.get("path") or ""))
                return True, target.read_text(encoding="utf-8", errors="replace")
            if tool_name == "write_file":
                target = self._resolve_write(str(arguments.get("path") or ""))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(arguments.get("content") or ""), encoding="utf-8")
                return True, f"Saved {target}"
            if tool_name == "edit_file":
                target = self._resolve_write(str(arguments.get("path") or ""))
                old_t = str(arguments.get("old_text") or "")
                new_t = str(arguments.get("new_text") or "")
                cur = target.read_text(encoding="utf-8")
                cnt = cur.count(old_t)
                if cnt != 1:
                    return False, f"old_text matched {cnt} times (expected 1)"
                target.write_text(cur.replace(old_t, new_t, 1), encoding="utf-8")
                return True, f"Edited {target}"
            if tool_name == "search_files":
                query = str(arguments.get("query") or "")
                root = self._resolve_read(str(arguments.get("path") or "."))
                hits: list[str] = []
                for p in root.rglob("*"):
                    if p.is_file() and p.stat().st_size < 512_000:
                        try:
                            for idx, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                                if query in line:
                                    hits.append(f"{p}:{idx}: {line[:200]}")
                                    if len(hits) >= 80:
                                        return True, "\n".join(hits)
                        except OSError:
                            continue
                return True, "\n".join(hits)
            if tool_name == "run_command":
                cmd = str(arguments.get("command") or "").strip()
                extra = [str(a) for a in (arguments.get("args") or [])]
                argv = [cmd, *extra] if extra else cmd
                proc = subprocess.run(
                    argv,
                    shell=not extra,
                    cwd=str(self.cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=min(float(timeout), 60.0),
                )
                out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
                return proc.returncode == 0, f"exit={proc.returncode}\n{out.strip()}"
            return False, f"Unknown local tool: {tool_name}"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)


def _snapgent_roots(cwd: str = "") -> list[Path]:
    """Search roots for snapgent config.json, including packaged zipapp locations."""
    ordered: list[Path] = []

    def _add(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            resolved = path.expanduser()
        if resolved not in ordered:
            ordered.append(resolved)

    if cwd:
        c_path = Path(cwd)
        _add(c_path)
        _add(c_path.parent)

    # Source checkout (src/..), zipapp archive (bin/agx) and entrypoint ancestors.
    for anchor in (Path(__file__), Path(sys.argv[0] or "")):
        if not str(anchor):
            continue
        try:
            cur = anchor.expanduser().resolve()
        except OSError:
            cur = anchor.expanduser()
        for _ in range(4):
            cur = cur.parent
            _add(cur)
            if cur == cur.parent:
                break

    _add(Path.home())
    return ordered


def _resolve_snapgent_config(explicit_path: Path | None = None, cwd: str = "") -> Path | None:
    if explicit_path is not None:
        return explicit_path.expanduser()
    env_cfg = os.environ.get("AGX_SNAPGENT_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()

    seen: set[Path] = set()
    for r in _snapgent_roots(cwd=cwd):
        cands = [r / "config.json"] + [r / name / "config.json" for name in _SNAPGENT_DIR_CANDIDATES]
        for cand in cands:
            if cand in seen or not cand.is_file():
                continue
            seen.add(cand)
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
                    return cand
            except (OSError, json.JSONDecodeError):
                continue
    return None


def _unwrap_command_spec(spec: dict[str, Any], plugin_root: Path | None = None) -> tuple[str, list[str]] | None:
    cmd = str(spec.get("command") or "").strip()
    if not cmd:
        return None
    raw_args = [str(a) for a in (spec.get("args") or [])]
    if plugin_root is not None:
        pr = str(plugin_root)
        cmd = cmd.replace("${PLUGIN_ROOT}", pr)
        raw_args = [a.replace("${PLUGIN_ROOT}", pr) for a in raw_args]

    if raw_args and Path(raw_args[0]).name.lower() == "mcp_hidden.py" and len(raw_args) >= 2:
        cmd = raw_args[1]
        raw_args = raw_args[2:]
    return cmd, raw_args


def _load_mcp_configs(
    *,
    snapgent_config: Path | None = None,
    include_global_mcps: bool = False,
    all_mcps: bool = False,
    include_mcps: list[str] | None = None,
    cwd: str = "",
) -> dict[str, dict[str, Any]]:
    cfg_path = _resolve_snapgent_config(snapgent_config, cwd=cwd)
    servers: dict[str, dict[str, Any]] = {}
    global_names: set[str] = set()
    snapgent_names: set[str] = set()

    def _merge(path: Path, *, plugin_root: Path | None = None, tag_global: bool = False) -> None:
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for name, spec in (raw.get("mcpServers") or {}).items():
            if not isinstance(spec, dict):
                continue
            low = name.lower()
            if low in _SKIP_SERVERS:
                continue
            url = str(spec.get("serverUrl") or spec.get("url") or "").strip()
            unwrapped = _unwrap_command_spec(spec, plugin_root=plugin_root)
            if not unwrapped and not url:
                continue
            entry = dict(spec)
            if unwrapped:
                cmd, u_args = unwrapped
                entry["command"] = cmd
                entry["args"] = u_args
            else:
                entry["serverUrl"] = url
            if name not in servers:
                servers[name] = entry
                if tag_global:
                    global_names.add(name)
                elif plugin_root is None:
                    snapgent_names.add(name)

    if cfg_path is not None:
        _merge(cfg_path)
    if include_global_mcps or all_mcps:
        seen_cfgs: set[Path] = set()
        for gcfg in _GLOBAL_MCP_CANDIDATES:
            try:
                resolved_gcfg = gcfg.resolve()
            except OSError:
                resolved_gcfg = gcfg
            if resolved_gcfg in seen_cfgs:
                continue
            seen_cfgs.add(resolved_gcfg)
            _merge(gcfg, tag_global=True)
        for p_root in _PLUGINS_DIR_CANDIDATES:
            if not p_root.is_dir():
                continue
            for pdir in sorted(p_root.iterdir()):
                if not pdir.is_dir() or pdir.name.lower() in _SKIP_PLUGINS:
                    continue
                _merge(pdir / "mcp_config.json", plugin_root=pdir, tag_global=True)

    wanted = {m.strip() for m in (include_mcps or []) if m.strip()}
    selected: dict[str, dict[str, Any]] = {}
    for name, spec in servers.items():
        pick = (
            all_mcps
            or name == "vscode"
            or name in wanted
            or (include_global_mcps and name in global_names)
        )
        if not pick:
            continue
        entry = dict(spec)
        env = dict(entry.get("env") or {})
        if name == "vscode":
            env.setdefault("ZS_ALLOW_DISK_READS", "1")
            if cwd:
                env.setdefault("ZS_WORKSPACE", cwd)
        entry["env"] = env
        selected[name] = entry
    return selected


def _load_global_context(cwd: str = "") -> str:
    notes: list[str] = []
    seen_rules: set[Path] = set()
    rule_cands = list(_GLOBAL_RULES_CANDIDATES)
    if cwd:
        rule_cands.append(Path(cwd) / "AGENTS.md")
    for rp in rule_cands:
        if not rp.is_file():
            continue
        try:
            rr = rp.resolve()
        except OSError:
            rr = rp
        if rr in seen_rules:
            continue
        seen_rules.add(rr)
        notes.append(f"- Rules: `{rp}` (read via `read_file` only if unsure)")

    seen_skills: set[Path] = set()
    skill_cands = list(_GLOBAL_SKILLS_CANDIDATES)
    if cwd:
        skill_cands.append(Path(cwd) / ".agents" / "skills")
    for sd in skill_cands:
        if not sd.is_dir():
            continue
        try:
            rs = sd.resolve()
        except OSError:
            rs = sd
        if rs in seen_skills:
            continue
        seen_skills.add(rs)
        notes.append(f"- Skills: `{sd / '<name>' / 'SKILL.md'}` (read via `read_file` when triggered)")

    for p_root in _PLUGINS_DIR_CANDIDATES:
        if p_root.is_dir():
            notes.append(f"- Plugin skills: `{p_root / '<plugin>' / 'skills' / '<name>' / 'SKILL.md'}`")
            break
    notes.append("- Standing discipline: zero emojis, respond in Indonesian or technical English, verify syntax/HTTP/DOM before claiming completion.")
    return "\n".join(notes)


def _format_tool_catalog(clients: dict[str, McpStdioClient]) -> tuple[str, dict[str, tuple[str, str]], dict[str, str]]:
    lines: list[str] = []
    lookup: dict[str, tuple[str, str]] = {}
    schemas_by_server: dict[str, str] = {}
    short_counts: dict[str, int] = {}
    for srv_name, cli in clients.items():
        for t in cli.tools:
            tname = str(t.get("name") or "")
            short_counts[tname] = short_counts.get(tname, 0) + 1

    for srv_name, cli in clients.items():
        short_names: list[str] = []
        detail_lines: list[str] = []
        for t in cli.tools:
            tname = str(t.get("name") or "")
            fq = f"{srv_name}__{tname}"
            lookup[fq] = (srv_name, tname)
            if short_counts.get(tname, 0) == 1 and tname not in lookup:
                lookup[tname] = (srv_name, tname)
            short_names.append(tname if short_counts.get(tname, 0) == 1 else fq)
            schema = t.get("inputSchema") or {}
            props = list((schema.get("properties") or {}).keys())
            req = set(schema.get("required") or [])
            sig = ", ".join(f"{k}*" if k in req else k for k in props)
            desc = str(t.get("description") or "").replace("\n", " ")[:120]
            if tname == "run_command":
                desc += (
                    " Windows note: executes via cmd.exe /c; keep commands single-line and never put unquoted "
                    "shell metacharacters (< > | &) in inline -c/-e code — write a temp .py/.ps1 with write_file, run it, then delete it."
                )
            detail_lines.append(f"- `{fq}({sig})`: {desc}")
        schemas_by_server[srv_name] = "\n".join(detail_lines)
        lines.append(f"- **{srv_name}** ({len(cli.tools)}): " + ", ".join(short_names))

    return "\n".join(lines), lookup, schemas_by_server


def _extract_command_obj(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    cmd = obj.get("command") or obj.get("tool")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    params = obj.get("params") if isinstance(obj.get("params"), dict) else obj.get("args")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None
    return {"tool": cmd.strip(), "args": params}


def _parse_tool_calls(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    calls: list[dict[str, Any]] = []
    errors: list[str] = []
    s = text or ""
    matched_spans: list[tuple[int, int]] = []

    for m in _TOOL_CALL_RE.finditer(s):
        matched_spans.append(m.span())
        raw = m.group(1).strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON command block: {exc}")
            continue
        cmd = _extract_command_obj(obj)
        if cmd:
            calls.append(cmd)
        else:
            errors.append("Command JSON must have 'command' (or 'tool') and object 'params'.")

    if not matched_spans:
        fenced_spans: list[tuple[int, int]] = []
        for m in _FENCED_JSON_RE.finditer(s):
            fenced_spans.append(m.span())
            raw = m.group(1).strip()
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                if '"command"' in raw or '"tool"' in raw:
                    errors.append(f"Invalid JSON command block: {exc}")
                continue
            cmd = _extract_command_obj(obj)
            if cmd:
                calls.append(cmd)

        last_fence = s.rfind("```json")
        if last_fence != -1 and not any(st <= last_fence < en for st, en in fenced_spans):
            tail = s[last_fence:]
            if '"command"' in tail or '"tool"' in tail:
                errors.append("Unclosed/truncated ```json command block missing closing ```.")

    last_open = s.rfind("<<TOOL_CALL>>")
    if last_open != -1 and not any(st <= last_open < en for st, en in matched_spans):
        errors.append("Unclosed/truncated <<TOOL_CALL>> block missing <</TOOL_CALL>>.")
    return calls, errors


def _describe_fs_roots() -> str:
    """Return available host filesystem root summary portably across Windows drives and POSIX."""
    if sys.platform == "win32":
        import string

        drives = [f"{d}:/" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
        if drives:
            return ", ".join(f"`{d}`" for d in drives) + " disk reads enabled via `read_file`/`list_dir`"
    return "`/` filesystem reads enabled via `read_file`/`list_dir`"


def _build_initial_prompt(
    user_prompt: str,
    cwd: str,
    tool_catalog: str,
    global_ctx: str,
) -> str:
    return (
        f"Local workspace (`cwd`): `{cwd}` ({_describe_fs_roots()}).\n"
        "You are connected to this host through the agx snapgent tool bridge. "
        "Use ONLY the local tools listed under `Connected MCP servers` for host filesystem, shell, and MCP work; "
        "built-in Gemini Web cloud tools cannot see this host and must not be used as an excuse that local access is unavailable.\n"
        "Run local tools using fenced ```json blocks (one or more per turn, **at most ONE large file per turn** so output never truncates):\n"
        "```json\n"
        '{"command": "exact_tool_name", "params": {"key": "value"}}\n'
        "```\n"
        "Use `{\"command\": \"list_commands\", \"params\": {\"server\": \"<name>\"}}` for exact parameter schemas when needed. "
        "Do NOT dump full file contents in prose—edit/write/verify via tools, then return a concise verified summary.\n"
        "Shell contract: Windows `run_command` executes via `cmd.exe /c` (not PowerShell/bash). Keep commands single-line; "
        "for multiline/complex logic write a temporary `.py`/`.ps1` with `write_file`, run it by path, then delete it. "
        "Never put unquoted `< > | &` inside inline `python -c` / `node -e` code — cmd.exe redirects them and leaves stray files.\n"
        "Verification contract before finishing: after your final edit/write, run objective checks via tools and report exact "
        "modified/deleted file paths, commands run, and observed pass/fail output. Web/UI tasks require a live browser check at "
        "desktop (e.g. 1440x900) and mobile (390x844 plus 360x800/320x700): zero console/page errors, "
        "`document.documentElement.scrollWidth <= window.innerWidth`, no overflowing elements, and core interactions. "
        "For long-running servers, start detached (e.g. PowerShell Start-Process), re-check HTTP 200 after startup, and report "
        "URL/port/PID; clean up temporary artifacts and restore any state/data mutated by tests. Every FAIL in checks or "
        "run_command must be root-caused and either fixed/re-run green or explicitly listed with cause.\n\n"
        f"Connected MCP servers:\n{tool_catalog}\n\n"
        + (f"Workspace notes:\n{global_ctx}\n\n" if global_ctx else "")
        + f"Task:\n{user_prompt}"
    )


def _build_resumed_prompt(
    user_prompt: str,
    cwd: str,
    tool_catalog: str,
    global_ctx: str,
) -> str:
    """Re-inject the local tool bridge when resuming a Gemini Web conversation created outside snapgent."""
    return (
        f"Local workspace (`cwd`): `{cwd}` ({_describe_fs_roots()}).\n"
        "This Gemini Web conversation may already contain earlier relay chat without the local tool setup. "
        "The agx snapgent bridge is ACTIVE for this task: use ONLY the local tools listed under `Connected MCP servers` below "
        "for all host filesystem, shell, and MCP work (including simple reads/tests). "
        "Do NOT reply with built-in Gemini Web/cloud tool-class disclaimers and do NOT claim host access is unavailable — "
        "emit a fenced ```json command block instead.\n"
        "Run local tools using fenced ```json blocks (one or more per turn, **at most ONE large file per turn** so output never truncates):\n"
        "```json\n"
        '{"command": "exact_tool_name", "params": {"key": "value"}}\n'
        "```\n"
        "Use `{\"command\": \"list_commands\", \"params\": {\"server\": \"<name>\"}}` for exact parameter schemas when needed. "
        "Do NOT dump full file contents in prose—edit/write/verify via tools, then return a concise verified summary.\n"
        "Shell contract: Windows `run_command` executes via `cmd.exe /c` (not PowerShell/bash). Keep commands single-line; "
        "for multiline/complex logic write a temporary `.py`/`.ps1` with `write_file`, run it by path, then delete it. "
        "Never put unquoted `< > | &` inside inline `python -c` / `node -e` code — cmd.exe redirects them and leaves stray files.\n"
        "Verification contract before finishing: after your final edit/write, run objective checks via tools and report exact "
        "modified/deleted file paths, commands run, and observed pass/fail output. Web/UI tasks require a live browser check at "
        "desktop (e.g. 1440x900) and mobile (390x844 plus 360x800/320x700): zero console/page errors, "
        "`document.documentElement.scrollWidth <= window.innerWidth`, no overflowing elements, and core interactions. "
        "For long-running servers, start detached (e.g. PowerShell Start-Process), re-check HTTP 200 after startup, and report "
        "URL/port/PID; clean up temporary artifacts and restore any state/data mutated by tests. Every FAIL in checks or "
        "run_command must be root-caused and either fixed/re-run green or explicitly listed with cause.\n\n"
        f"Connected MCP servers:\n{tool_catalog}\n\n"
        + (f"Workspace notes:\n{global_ctx}\n\n" if global_ctx else "")
        + f"Task:\n{user_prompt}"
    )


def run_snapgent_loop(
    prompt: str,
    *,
    cwd: str = "",
    state: dict[str, Any] | None = None,
    cookie_str: str = "",
    model: str | None = None,
    effort: str | None = None,
    feature_mode: str | None = None,
    transport: str | None = None,
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    preferred_account: str = "",
    max_steps: int = 15,
    snapgent_config: Path | None = None,
    include_global_mcps: bool = False,
    all_mcps: bool = False,
    include_mcps: list[str] | None = None,
    timeout_per_turn: int = 600,
    on_step: Callable[[int, str], None] | None = None,
    cancel_event: Any = None,
    extra_clients: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Gemini Web in an autonomous MCP tool-calling loop backed by snapgentV4."""
    import agx_cli as ga

    eff_cwd = str(Path(cwd or os.getcwd()).resolve())
    if state is None or not cookie_str:
        state = ga.load_state()
        cookie_str = ga.load_cookie()
        if cookie_str and not state.get("synced_at"):
            state = ga.perform_sync(allow_unauth=False, quiet=True)
    if not state.get("logged_in"):
        raise RuntimeError("agx is not logged in. Run `agx login` first.")

    server_specs = _load_mcp_configs(
        snapgent_config=snapgent_config,
        include_global_mcps=include_global_mcps,
        all_mcps=all_mcps,
        include_mcps=include_mcps,
        cwd=eff_cwd,
    )

    clients: dict[str, McpStdioClient | McpHttpClient | BuiltinLocalClient] = {}
    startup_errors: list[str] = []
    try:
        for srv_name, spec in server_specs.items():
            if spec.get("command"):
                cli: McpStdioClient | McpHttpClient | BuiltinLocalClient = McpStdioClient(
                    srv_name,
                    str(spec.get("command") or ""),
                    list(spec.get("args") or []),
                    dict(spec.get("env") or {}),
                    cwd=eff_cwd,
                )
            else:
                cli = McpHttpClient(
                    srv_name,
                    str(spec.get("serverUrl") or ""),
                    dict(spec.get("headers") or {}),
                )
            try:
                cli.start(timeout=15.0)
                clients[srv_name] = cli
            except Exception as exc:  # noqa: BLE001
                startup_errors.append(f"{srv_name}: {exc}")
                cli.close()

        if "vscode" not in clients:
            local_cli = BuiltinLocalClient(cwd=eff_cwd)
            local_cli.start()
            clients["local"] = local_cli

        for extra_name, extra_cli in (extra_clients or {}).items():
            name = str(extra_name or "").strip()
            if name and name not in clients and extra_cli is not None:
                clients[name] = extra_cli

        tool_catalog, tool_lookup, schemas_by_server = _format_tool_catalog(clients)
        global_ctx = _load_global_context(eff_cwd)

        cur_conv = conversation_id
        cur_req = parent_request_id
        cur_resp = parent_response_id
        cur_acct = preferred_account
        model_actual = ""
        routing_notices: list[str] = []
        total_tool_calls = 0
        modified_files: list[str] = []
        deleted_files: list[str] = []
        tool_failures: list[dict[str, Any]] = []
        verification_checks: list[str] = []
        verified_after_write = False
        verification_reminded = False
        history_log: list[dict[str, Any]] = []
        final_text = ""

        next_prompt = (
            _build_resumed_prompt(prompt, eff_cwd, tool_catalog, global_ctx)
            if cur_conv
            else _build_initial_prompt(prompt, eff_cwd, tool_catalog, global_ctx)
        )

        for step in range(1, max(1, int(max_steps)) + 1):
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "ok": False,
                    "cancelled": True,
                    "conversation_id": cur_conv,
                    "parent_request_id": cur_req,
                    "parent_response_id": cur_resp,
                    "model_actual": model_actual,
                    "routing_notices": list(routing_notices),
                    "steps": step - 1,
                    "tool_calls": total_tool_calls,
                    "modified_files": modified_files,
                    "deleted_files": deleted_files,
                    "tool_failures": tool_failures,
                    "verified_after_write": verified_after_write,
                    "verification_checks": verification_checks,
                    "interactive_prompts": [],
                    "text": final_text,
                    "errors": ["Cancelled"],
                }

            if on_step:
                on_step(step, f"Gemini Web turn {step}...")

            res = ga.stream_gemini_turn_pooled(
                next_prompt,
                state,
                cookie_str,
                preferred_account=cur_acct,
                model=model,
                effort=effort,
                transport=transport,
                feature_mode=feature_mode,
                conversation_id=cur_conv,
                parent_request_id=cur_req,
                parent_response_id=cur_resp,
                timeout=timeout_per_turn,
                allow_unauth=False,
                persist_conversation=False,
                cancel_event=cancel_event,
            )
            summary = res.get("summary") or {}
            for notice in ((res.get("meta") or {}).get("routing_notices") or []):
                notice_txt = str(notice).strip()
                if notice_txt and notice_txt not in routing_notices:
                    routing_notices.append(notice_txt)
            if summary.get("conversationId"):
                cur_conv = str(summary["conversationId"])
            if summary.get("requestId"):
                cur_req = str(summary["requestId"])
            if summary.get("responseId"):
                cur_resp = str(summary["responseId"])
            if res.get("account_name"):
                cur_acct = str(res["account_name"])
            if summary.get("modelAttributionName"):
                model_actual = str(summary["modelAttributionName"])

            raw_text = str(summary.get("text") or summary.get("display_text") or "")
            final_text = raw_text

            if not res.get("ok"):
                errs = [str(e) for e in (summary.get("errors") or [])]
                return {
                    "ok": False,
                    "cancelled": bool(res.get("cancelled")),
                    "conversation_id": cur_conv,
                    "parent_request_id": cur_req,
                    "parent_response_id": cur_resp,
                    "account_name": cur_acct,
                    "model_actual": model_actual,
                    "routing_notices": list(routing_notices),
                    "steps": step,
                    "tool_calls": total_tool_calls,
                    "modified_files": modified_files,
                    "deleted_files": deleted_files,
                    "tool_failures": tool_failures,
                    "verified_after_write": verified_after_write,
                    "verification_checks": verification_checks,
                    "interactive_prompts": [],
                    "text": raw_text,
                    "errors": errs or ["Gemini turn failed"],
                }

            prompts = [
                dict(p) for p in (summary.get("interactive_prompts") or []) if isinstance(p, dict)
            ]
            if prompts:
                return {
                    "ok": True,
                    "cancelled": False,
                    "conversation_id": cur_conv,
                    "parent_request_id": cur_req,
                    "parent_response_id": cur_resp,
                    "account_name": cur_acct,
                    "model_actual": model_actual,
                    "routing_notices": list(routing_notices),
                    "steps": step,
                    "tool_calls": total_tool_calls,
                    "modified_files": modified_files,
                    "deleted_files": deleted_files,
                    "tool_failures": tool_failures,
                    "verified_after_write": verified_after_write,
                    "verification_checks": verification_checks,
                    "interactive_prompts": prompts,
                    "text": raw_text,
                    "errors": [],
                }

            calls, parse_errors = _parse_tool_calls(raw_text)
            if not calls and not parse_errors:
                if modified_files and not verified_after_write and not verification_reminded and step < max(1, int(max_steps)):
                    verification_reminded = True
                    mod_list = ", ".join(modified_files[:10])
                    fail_note = (
                        f" Also root-cause and resolve or explicitly report these failed tool calls: {tool_failures[-5:]}."
                        if tool_failures
                        else ""
                    )
                    next_prompt = (
                        f"You modified files ({mod_list}), but no passing verification check ran after the last edit.\n"
                        "Run objective verification now via fenced ```json `command` blocks "
                        "(syntax/compile check, tests, HTTP check, or live browser desktop+mobile viewport checks), "
                        "then reply with the exact observed command outputs and verified status." + fail_note
                    )
                    continue
                return {
                    "ok": True,
                    "cancelled": False,
                    "conversation_id": cur_conv,
                    "parent_request_id": cur_req,
                    "parent_response_id": cur_resp,
                    "account_name": cur_acct,
                    "model_actual": model_actual,
                    "routing_notices": list(routing_notices),
                    "steps": step,
                    "tool_calls": total_tool_calls,
                    "modified_files": modified_files,
                    "deleted_files": deleted_files,
                    "tool_failures": tool_failures,
                    "verified_after_write": verified_after_write,
                    "verification_checks": verification_checks,
                    "interactive_prompts": [],
                    "history": history_log,
                    "text": raw_text,
                    "errors": [],
                }

            result_blocks: list[str] = []
            for call in calls:
                total_tool_calls += 1
                t_key = call["tool"]
                t_args = call["args"]
                if on_step:
                    on_step(step, f"Running {t_key}...")

                if t_key == "list_commands":
                    srv_req = str(t_args.get("server") or "").strip()
                    if srv_req and srv_req in schemas_by_server:
                        ok_call, out_txt = True, schemas_by_server[srv_req]
                    elif not srv_req:
                        ok_call, out_txt = True, "\n\n".join(f"### {k}\n{v}" for k, v in schemas_by_server.items())
                    else:
                        ok_call, out_txt = False, f"Unknown server '{srv_req}'. Available: {', '.join(schemas_by_server)}"
                    if not ok_call:
                        tool_failures.append({"step": step, "tool": t_key, "error": out_txt[:240]})
                    status_tag = "OK" if ok_call else "ERROR"
                    result_blocks.append(f"Result of `{t_key}` ({status_tag}):\n```text\n{out_txt[:12000]}\n```")
                    history_log.append({"step": step, "tool": t_key, "ok": ok_call})
                    continue

                if t_key not in tool_lookup:
                    err_txt = f"Unknown tool `{t_key}`. Call list_commands to inspect valid names."
                    tool_failures.append({"step": step, "tool": t_key, "error": err_txt})
                    result_blocks.append(f"Result of `{t_key}` (ERROR):\n```text\n{err_txt}\n```")
                    history_log.append({"step": step, "tool": t_key, "ok": False})
                    continue

                srv_name, real_tool = tool_lookup[t_key]
                if isinstance(t_args.get("url"), str) and "://www.google.com/search?q=" in t_args["url"]:
                    try:
                        q_vals = urllib.parse.parse_qs(urllib.parse.urlparse(t_args["url"]).query).get("q") or []
                        if q_vals and re.match(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/|$)", q_vals[0], re.I):
                            t_args = {**t_args, "url": q_vals[0]}
                    except Exception:
                        pass

                call_timeout = 45.0 if srv_name == "scrapling" else 90.0
                hygiene_err = _command_hygiene_error(real_tool, t_args)
                if hygiene_err:
                    ok_call, out_txt = False, hygiene_err
                else:
                    try:
                        ok_call, out_txt = clients[srv_name].call_tool(real_tool, t_args, timeout=call_timeout)
                    except TimeoutError as exc:
                        ok_call, out_txt = False, f"Tool execution error (server restarted after {call_timeout:.0f}s timeout): {exc}"
                        try:
                            clients[srv_name].close()
                            spec = server_specs[srv_name]
                            restarted: McpStdioClient | McpHttpClient = (
                                McpStdioClient(
                                    srv_name,
                                    str(spec.get("command") or ""),
                                    list(spec.get("args") or []),
                                    dict(spec.get("env") or {}),
                                    cwd=eff_cwd,
                                )
                                if spec.get("command")
                                else McpHttpClient(
                                    srv_name,
                                    str(spec.get("serverUrl") or ""),
                                    dict(spec.get("headers") or {}),
                                )
                            )
                            restarted.start(timeout=15.0)
                            clients[srv_name] = restarted
                        except Exception:  # noqa: BLE001
                            pass
                    except Exception as exc:  # noqa: BLE001
                        ok_call, out_txt = False, f"Tool execution error: {exc}"

                if not ok_call:
                    compact = " | ".join(ln.strip() for ln in out_txt.splitlines() if ln.strip())
                    tool_failures.append({"step": step, "tool": t_key, "error": (compact or out_txt.strip())[:240]})

                if ok_call and real_tool == "delete_file":
                    verified_after_write = False
                    for p_arg in _extract_modified_paths(t_args):
                        if p_arg not in deleted_files:
                            deleted_files.append(p_arg)
                        key = _path_key(p_arg, eff_cwd)
                        modified_files = [m for m in modified_files if _path_key(m, eff_cwd) != key]
                elif ok_call and _is_write_tool(real_tool):
                    verified_after_write = False
                    for p_arg in _extract_modified_paths(t_args):
                        if p_arg not in modified_files and p_arg not in deleted_files:
                            modified_files.append(p_arg)
                elif _is_verify_tool(real_tool):
                    verification_checks.append(f"{t_key}:{'OK' if ok_call else 'FAIL'}")
                    verified_after_write = bool(ok_call)

                if len(out_txt) > 12000:
                    out_txt = out_txt[:12000] + "\n... (truncated)"
                status_tag = "OK" if ok_call else "ERROR"
                result_blocks.append(f"Result of `{t_key}` ({status_tag}):\n```text\n{out_txt}\n```")
                history_log.append({"step": step, "tool": t_key, "ok": ok_call})

            for pe in parse_errors:
                tool_failures.append({"step": step, "tool": "parse", "error": pe[:240]})
                result_blocks.append(
                    f"Command parse error: {pe} Re-emit cleanly as a fenced ```json object `{{\"command\": \"...\", \"params\": {{...}}}}` (at most 1 large file per turn)."
                )

            next_prompt = (
                "\n\n".join(result_blocks)
                + "\n\nContinue with the next fenced ```json command (no `<<TOOL_CALL>>` tags; 1 large file per turn), or reply with your concise final summary."
            )

        return {
            "ok": True,
            "cancelled": False,
            "conversation_id": cur_conv,
            "parent_request_id": cur_req,
            "parent_response_id": cur_resp,
            "account_name": cur_acct,
            "model_actual": model_actual,
            "routing_notices": list(routing_notices),
            "steps": max_steps,
            "tool_calls": total_tool_calls,
            "modified_files": modified_files,
            "deleted_files": deleted_files,
            "tool_failures": tool_failures,
            "verified_after_write": verified_after_write,
            "verification_checks": verification_checks,
            "interactive_prompts": [],
            "history": history_log,
            "text": final_text + f"\n\n[agx-snapgent: reached max_steps={max_steps}]",
            "errors": [],
        }
    finally:
        for cli in clients.values():
            cli.close()
