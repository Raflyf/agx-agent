#!/usr/bin/env python3
"""Persistent Gemini Web swarm orchestration with a shared message board.

Reference model: Antigravity's native `/swarm` coordinator semantics (host
orchestrator + independent workers + shared board + @mention wakeups + waiting
workers that cost nothing until named). Workers here are Gemini Web snapgent
agents, each with its own remote conversation and local workspace tools.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Windows: POSIX-only module
    import agx_fcntl_win as fcntl  # type: ignore[no-redef]

import agx_cli as ga

SWARM_ID_RE = re.compile(r"^sw_[a-z0-9_]{8,64}$")
AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MENTION_RE = re.compile(r"(?<![a-z0-9_-])@([a-z0-9][a-z0-9_-]*)", re.IGNORECASE)
_SAFE_SESSION_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")

RESERVED_MEMBER_NAMES = frozenset({"coordinator", "all"})
MAX_MEMBERS_PER_SWARM = 24
MAX_MEMBERS_PER_ADD = 16
MAX_BOARD_POST_CHARS = 8000
MAX_BOARD_POSTS = 2000
MAX_TEXT_CHARS = 16000
DEFAULT_MAX_ROUNDS = 8
MAX_ROUNDS_LIMIT = 30
DEFAULT_MAX_CONCURRENCY = 3
MAX_CONCURRENCY_LIMIT = 8
MAX_STEPS_LIMIT = 40
DEFAULT_MAX_STEPS = 15
WORKER_POLL_SECONDS = 0.15
WAIT_POLL_SECONDS = 0.2
MAX_WAIT_SECONDS = 55.0
TERMINAL_SWARM_STATUSES = ("completed", "failed", "cancelled")

_SWARM_LOCKS_GUARD = threading.Lock()
_SWARM_LOCKS: dict[str, threading.RLock] = {}


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _swarms_dir() -> Path:
    d = ga.BASE_DIR / "mcp_swarms"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _validate_swarm_id(raw: str) -> str:
    sid = str(raw or "").strip()
    if not SWARM_ID_RE.fullmatch(sid):
        raise ValueError(f"Invalid swarm_id: {raw!r}")
    return sid


def _swarm_json_path(swarm_id: str) -> Path:
    sid = _validate_swarm_id(swarm_id)
    return _swarms_dir() / f"{sid}.json"


def _swarm_lock_path(swarm_id: str) -> Path:
    sid = _validate_swarm_id(swarm_id)
    return _swarms_dir() / f"{sid}.lock"


def _swarm_log_path(swarm_id: str) -> Path:
    sid = _validate_swarm_id(swarm_id)
    return _swarms_dir() / f"{sid}.worker.log"


def _thread_lock(swarm_id: str) -> threading.RLock:
    with _SWARM_LOCKS_GUARD:
        lock = _SWARM_LOCKS.get(swarm_id)
        if lock is None:
            lock = threading.RLock()
            _SWARM_LOCKS[swarm_id] = lock
        return lock


@contextmanager
def _swarm_flock(swarm_id: str) -> Iterator[None]:
    sid = _validate_swarm_id(swarm_id)
    tlock = _thread_lock(sid)
    with tlock:
        lp = _swarm_lock_path(sid)
        fd = os.open(str(lp), os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.chmod(lp, 0o600)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _read_swarm_file(swarm_id: str) -> dict[str, Any] | None:
    p = _swarm_json_path(swarm_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_swarm_unlocked(swarm: dict[str, Any]) -> None:
    sid = _validate_swarm_id(str(swarm.get("swarm_id") or ""))
    swarm["updated_at"] = _utc_now_iso()
    p = _swarm_json_path(sid)
    tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    payload = json.dumps(swarm, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def _normalize_session_key(raw: Any) -> str:
    import mcp_server as ms

    return ms.normalize_relay_session_key(str(raw or "").strip() or "default")


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = default
    return max(lo, min(val, hi))


def _normalize_cwd(raw: Any, fallback: str) -> str:
    text = str(raw or "").strip() or str(fallback or "").strip() or os.getcwd()
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return str(Path(text).expanduser())


def _parse_mentions(text: str) -> set[str]:
    return {m.group(1).lower() for m in _MENTION_RE.finditer(text or "")}


def _append_board_unlocked(
    swarm: dict[str, Any],
    sender: str,
    text: str,
    *,
    wake_mentions: bool,
) -> dict[str, Any]:
    body = str(text or "").strip()
    if not body:
        raise ValueError("Board message text is required.")
    if len(body) > MAX_BOARD_POST_CHARS:
        raise ValueError(f"Board message too long (max {MAX_BOARD_POST_CHARS} chars).")
    seq = int(swarm.get("board_head") or 0) + 1
    swarm["board_head"] = seq
    msg = {"seq": seq, "from": sender, "text": body, "ts": _utc_now_iso()}
    board = swarm.setdefault("board", [])
    board.append(msg)
    if len(board) > MAX_BOARD_POSTS:
        del board[: len(board) - MAX_BOARD_POSTS]
    info: dict[str, Any] = {"msg": msg, "scheduled": [], "pending": [], "blocked": [], "unknown": []}
    if wake_mentions:
        info.update(_schedule_mentions_for_post_unlocked(swarm, sender, msg))
    return info


def _agent_mentioned(name: str, member: dict[str, Any], tokens: set[str]) -> bool:
    group = str(member.get("group") or "").strip().lower()
    return name in tokens or bool(group and group in tokens)


def _schedule_mentions_for_post_unlocked(
    swarm: dict[str, Any],
    sender: str,
    msg: dict[str, Any],
) -> dict[str, Any]:
    tokens = _parse_mentions(msg.get("text") or "")
    scheduled: list[str] = []
    pending: list[str] = []
    blocked: list[dict[str, str]] = []
    known: set[str] = {"all", "coordinator"}
    members = swarm.get("members") or {}
    for name, member in members.items():
        known.add(name)
        group = str(member.get("group") or "").strip().lower()
        if group:
            known.add(group)
    unknown = sorted(tok for tok in tokens if tok not in known)
    if not tokens:
        return {"scheduled": scheduled, "pending": pending, "blocked": blocked, "unknown": unknown}
    target_all = "all" in tokens
    for name, member in members.items():
        if name == sender:
            continue
        if str(member.get("status") or "") == "killed":
            continue
        if not target_all and not _agent_mentioned(name, member, tokens):
            continue
        status = str(member.get("status") or "")
        if status in ("waiting", "stopped"):
            max_rounds = int(member.get("max_rounds") or DEFAULT_MAX_ROUNDS)
            if int(member.get("rounds") or 0) >= max_rounds:
                blocked.append({"name": name, "reason": f"max_rounds reached ({max_rounds})"})
                continue
            member["status"] = "working"
            member["updated_at"] = _utc_now_iso()
            queue = swarm.setdefault("queue", [])
            if name not in queue:
                queue.append(name)
            scheduled.append(name)
        elif status == "working":
            pending.append(name)
    return {"scheduled": scheduled, "pending": pending, "blocked": blocked, "unknown": unknown}


def _mentions_in_board_for_agent(swarm: dict[str, Any], member: dict[str, Any]) -> list[dict[str, Any]]:
    name = str(member.get("name") or "")
    last_read = int(member.get("last_read_seq") or 0)
    out: list[dict[str, Any]] = []
    for msg in swarm.get("board") or []:
        seq = int(msg.get("seq") or 0)
        if seq <= last_read:
            continue
        if str(msg.get("from") or "") == name:
            continue
        tokens = _parse_mentions(str(msg.get("text") or ""))
        if "all" in tokens or _agent_mentioned(name, member, tokens):
            out.append(msg)
    return out


def _has_unread_directive(swarm: dict[str, Any], member: dict[str, Any]) -> bool:
    name = str(member.get("name") or "")
    last_read = int(member.get("last_read_seq") or 0)
    for msg in swarm.get("board") or []:
        seq = int(msg.get("seq") or 0)
        if seq <= last_read:
            continue
        if str(msg.get("from") or "") == name:
            continue
        tokens = _parse_mentions(str(msg.get("text") or ""))
        if "all" in tokens or _agent_mentioned(name, member, tokens):
            return True
    return False


def _process_create_time(pid: int) -> int:
    try:
        import mcp_server as ms

        return int(ms._get_win32_process_create_time(int(pid)))
    except Exception:  # noqa: BLE001
        return 0


def _worker_alive(swarm: dict[str, Any]) -> bool:
    worker = swarm.get("worker") or {}
    token = str(worker.get("token") or "").strip()
    pid = int(worker.get("pid") or 0)
    if not token or pid <= 1:
        return False
    try:
        import mcp_server as ms

        return bool(
            ms._is_expected_worker_alive(
                pid,
                str(swarm.get("swarm_id") or ""),
                int(worker.get("create_time") or 0),
                marker="_swarm-worker",
            )
        )
    except Exception:  # noqa: BLE001
        return False


def _reconcile_worker_unlocked(swarm: dict[str, Any]) -> bool:
    worker = swarm.get("worker") or {}
    if not str(worker.get("token") or "").strip():
        return False
    if _worker_alive(swarm):
        return False
    worker["token"] = ""
    worker["pid"] = 0
    worker["create_time"] = 0
    worker["started_at"] = ""
    swarm["worker"] = worker
    swarm["queue"] = []
    for member in (swarm.get("members") or {}).values():
        if str(member.get("status") or "") == "working":
            member["status"] = "stopped"
            errs = list(member.get("errors") or [])
            note = "Swarm worker exited unexpectedly; mention this worker to revive it."
            if note not in errs:
                errs.append(note)
            member["errors"] = errs[-8:]
            member["updated_at"] = _utc_now_iso()
    return True


def _public_member_view(member: dict[str, Any], text_budget: int) -> dict[str, Any]:
    last_text = str(member.get("last_text") or "")
    if len(last_text) > text_budget:
        last_text = last_text[: max(0, text_budget - 20)] + "\n... [truncated]"
    out: dict[str, Any] = {
        "name": member.get("name") or "",
        "status": member.get("status") or "waiting",
        "model": member.get("model") or "",
        "effort": member.get("effort") or "",
        "cwd": member.get("cwd") or "",
        "rounds": int(member.get("rounds") or 0),
        "max_rounds": int(member.get("max_rounds") or DEFAULT_MAX_ROUNDS),
        "conversation_id": member.get("conversation_id") or "",
        "steps": int(member.get("steps") or 0),
        "tool_calls": int(member.get("tool_calls") or 0),
        "modified_files": list(member.get("modified_files") or []),
        "deleted_files": list(member.get("deleted_files") or []),
        "tool_failures": list(member.get("tool_failures") or [])[-6:],
        "interactive_prompts": list(member.get("interactive_prompts") or []),
        "verified_after_write": bool(member.get("verified_after_write", False)),
        "verification_checks": list(member.get("verification_checks") or []),
        "errors": list(member.get("errors") or [])[-6:],
        "last_text": last_text,
        "live_statuses": list(member.get("live_statuses") or [])[-4:],
        "updated_at": member.get("updated_at") or "",
    }
    if member.get("group"):
        out["group"] = member.get("group")
    if member.get("killed_at"):
        out["killed_at"] = member.get("killed_at")
    return out


def public_swarm_view(
    swarm: dict[str, Any],
    *,
    max_text_chars: int = MAX_TEXT_CHARS,
) -> dict[str, Any]:
    members = list((swarm.get("members") or {}).values())
    budget_total = max(500, min(int(max_text_chars or MAX_TEXT_CHARS), 60000))
    per_agent = max(300, min(4000, budget_total // max(1, len(members))))
    worker = swarm.get("worker") or {}
    view: dict[str, Any] = {
        "swarm_id": swarm.get("swarm_id") or "",
        "session_key": swarm.get("session_key") or "",
        "title": swarm.get("title") or "",
        "status": swarm.get("status") or "active",
        "created_at": swarm.get("created_at") or "",
        "updated_at": swarm.get("updated_at") or "",
        "board_head": int(swarm.get("board_head") or 0),
        "worker_alive": _worker_alive(swarm),
        "worker_pid": int(worker.get("pid") or 0),
        "max_concurrency": int((swarm.get("defaults") or {}).get("max_concurrency") or DEFAULT_MAX_CONCURRENCY),
        "queue": list(swarm.get("queue") or []),
        "routing_notices": list(swarm.get("routing_notices") or []),
        "members": [_public_member_view(m, per_agent) for m in members],
    }
    if swarm.get("finished_at"):
        view["finished_at"] = swarm.get("finished_at") or ""
    if swarm.get("finish_reason"):
        view["finish_reason"] = swarm.get("finish_reason") or ""
    return view


def _latest_swarm_id_for_session(session_key: str) -> str:
    best_id = ""
    best_key = ""
    d = _swarms_dir()
    for p in sorted(d.glob("sw_*.json")):
        sid = p.stem
        if not SWARM_ID_RE.fullmatch(sid):
            continue
        doc = _read_swarm_file(sid)
        if not doc or str(doc.get("session_key") or "") != session_key:
            continue
        if str(doc.get("status") or "active") in TERMINAL_SWARM_STATUSES:
            continue
        sort_key = f"{doc.get('created_at') or ''}|{doc.get('updated_at') or ''}"
        if sort_key >= best_key:
            best_key = sort_key
            best_id = sid
    return best_id


def _resolve_existing_swarm_id(args: dict[str, Any]) -> tuple[str, str]:
    raw_sid = str(args.get("swarm_id") or "").strip()
    sk = _normalize_session_key(args.get("session_key"))
    if raw_sid:
        sid = _validate_swarm_id(raw_sid)
        if _read_swarm_file(sid) is None:
            raise ValueError(f"Swarm not found: {sid}")
        return sid, sk
    sid = _latest_swarm_id_for_session(sk)
    if not sid:
        raise ValueError(
            f"No active swarm for session_key={sk!r}. Create one with agx_swarm{{action:'add', ...}}."
        )
    return sid, sk


def _swarm_for_session_or_none(session_key: str) -> str:
    return _latest_swarm_id_for_session(session_key)


def _models_view(state: dict[str, Any]) -> dict[str, Any]:
    import mcp_server as ms

    catalog = ms._build_mcp_selectable_catalog(state)
    return {
        "models": catalog,
        "efforts": ["auto", "low", "medium", "high"],
    }


def _resolve_member_model_effort(
    raw_model: Any,
    raw_effort: Any,
    state: dict[str, Any],
    notices: list[str],
) -> tuple[str, str]:
    if not state:
        raise ValueError("Authentication state is required to validate worker model/effort.")
    import mcp_server as ms

    m_val, e_val = ms._parse_mcp_model_and_effort(
        None if raw_model is None else str(raw_model),
        None if raw_effort is None else str(raw_effort),
        state,
        notices=notices,
    )
    if not m_val:
        raise ValueError("Worker model is required.")
    if not e_val:
        raise ValueError("Worker effort is required.")
    return str(m_val), str(e_val)


def _new_swarm_doc(
    sid: str,
    session_key: str,
    args: dict[str, Any],
    *,
    default_model: str,
    default_effort: str,
) -> dict[str, Any]:
    cwd = _normalize_cwd(args.get("cwd") or args.get("_workspace_cwd"), os.getcwd())
    max_steps = _clamp_int(args.get("max_steps"), DEFAULT_MAX_STEPS, 1, MAX_STEPS_LIMIT)
    max_rounds = _clamp_int(args.get("max_rounds"), DEFAULT_MAX_ROUNDS, 1, MAX_ROUNDS_LIMIT)
    max_conc = _clamp_int(args.get("max_concurrency"), DEFAULT_MAX_CONCURRENCY, 1, MAX_CONCURRENCY_LIMIT)
    return {
        "swarm_id": sid,
        "session_key": session_key,
        "title": str(args.get("title") or "").strip()[:160],
        "status": "active",
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
        "defaults": {
            "cwd": cwd,
            "model": default_model,
            "effort": default_effort,
            "max_steps": max_steps,
            "max_rounds": max_rounds,
            "max_concurrency": max_conc,
            "include_global_mcps": bool(args.get("include_global_mcps", False)),
            "all_mcps": bool(args.get("all_mcps", False)),
            "include_mcps": [str(x).strip() for x in (args.get("include_mcps") or []) if str(x).strip()],
        },
        "board": [],
        "board_head": 0,
        "queue": [],
        "members": {},
        "worker": {"token": "", "pid": 0, "create_time": 0, "started_at": ""},
        "routing_notices": [],
    }


def _spawn_detached_swarm_worker(swarm_id: str, worker_token: str) -> int:
    import subprocess

    try:
        import mcp_server as ms

        py_exe, env = ms._resolve_real_python_and_env()
    except Exception:  # noqa: BLE001
        py_exe = sys.executable
        env = dict(os.environ)
        env["AGX_HOME"] = str(ga.BASE_DIR)
    script_path = ga.get_self_entrypoint_path()
    log_p = _swarm_log_path(swarm_id)
    log_fd = os.open(str(log_p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.chmod(log_p, 0o600)
    except OSError:
        pass
    try:
        cmd = [py_exe, str(script_path), "_swarm-worker", swarm_id, worker_token]
        if sys.platform == "win32":
            with os.fdopen(log_fd, "wb") as log_fh:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    close_fds=True,
                    env=env,
                )
                return int(proc.pid)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                start_new_session=True,
                close_fds=True,
                env=env,
            )
            return int(proc.pid)
        finally:
            os.close(log_fd)
    except Exception:
        if sys.platform == "win32":
            try:
                os.close(log_fd)
            except OSError:
                pass
        raise


def _ensure_worker_unlocked(swarm: dict[str, Any]) -> None:
    if str(swarm.get("status") or "") != "active":
        return
    if not (swarm.get("queue") or []):
        return
    if _worker_alive(swarm):
        return
    sid = _validate_swarm_id(str(swarm.get("swarm_id") or ""))
    token = uuid.uuid4().hex
    swarm["worker"] = {
        "token": token,
        "pid": 0,
        "create_time": 0,
        "started_at": _utc_now_iso(),
    }
    _write_swarm_unlocked(swarm)
    try:
        pid = _spawn_detached_swarm_worker(sid, token)
    except Exception as exc:  # noqa: BLE001
        swarm["worker"] = {"token": "", "pid": 0, "create_time": 0, "started_at": ""}
        queued = list(swarm.get("queue") or [])
        swarm["queue"] = []
        for name in queued:
            member = (swarm.get("members") or {}).get(name)
            if isinstance(member, dict) and str(member.get("status") or "") == "working":
                member["status"] = "stopped"
                errs = list(member.get("errors") or [])
                errs.append(f"Failed to start swarm worker: {exc}")
                member["errors"] = errs[-6:]
                member["updated_at"] = _utc_now_iso()
        _write_swarm_unlocked(swarm)
        raise RuntimeError(f"Failed to start swarm worker: {exc}") from exc
    swarm["worker"]["pid"] = int(pid)
    swarm["worker"]["create_time"] = _process_create_time(int(pid))
    _write_swarm_unlocked(swarm)


def _terminate_worker_pid(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    killed = False
    try:
        if hasattr(os, "getpgid"):
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = 0
            if pgid == pid and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
        killed = True
    except OSError:
        pass
    return killed


def _add_members_to_swarm_unlocked(
    swarm: dict[str, Any],
    args: dict[str, Any],
    state: dict[str, Any],
) -> list[str]:
    defaults = swarm.get("defaults") or {}
    base_name = str(args.get("name") or "").strip().lower()
    brief = str(args.get("brief") or "").strip()
    tasks_raw = args.get("tasks")
    n_raw = args.get("n")

    if tasks_raw is not None:
        if not isinstance(tasks_raw, list) or not tasks_raw:
            raise ValueError("tasks must be a non-empty string array.")
        if len(tasks_raw) > MAX_MEMBERS_PER_ADD:
            raise ValueError(f"Too many tasks in one add (max {MAX_MEMBERS_PER_ADD}).")
        if not base_name or not AGENT_NAME_RE.fullmatch(base_name) or base_name in RESERVED_MEMBER_NAMES:
            raise ValueError("A valid base name is required when using tasks (lowercase [a-z][a-z0-9_-]{0,31}).")
        if not brief:
            raise ValueError("brief is required when using tasks.")
        names = [f"{base_name}-{i + 1}" for i in range(len(tasks_raw))]
        briefs = [f"{brief}\n\nTask slice:\n{str(t).strip()}" for t in tasks_raw]
        group = base_name
    elif n_raw is not None:
        try:
            n = int(n_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("n must be an integer.") from exc
        if not (1 <= n <= MAX_MEMBERS_PER_ADD):
            raise ValueError(f"n must be between 1 and {MAX_MEMBERS_PER_ADD}.")
        if not base_name or not AGENT_NAME_RE.fullmatch(base_name) or base_name in RESERVED_MEMBER_NAMES:
            raise ValueError("A valid base name is required when using n.")
        if not brief:
            raise ValueError("brief is required when using n.")
        names = [f"{base_name}-{i + 1}" for i in range(n)]
        briefs = [brief] * n
        group = base_name
    else:
        if not base_name or not AGENT_NAME_RE.fullmatch(base_name) or base_name in RESERVED_MEMBER_NAMES:
            raise ValueError(
                "name is required and must match ^[a-z][a-z0-9_-]{0,31}$ (reserved: coordinator, all)."
            )
        if not brief:
            raise ValueError("brief is required.")
        names = [base_name]
        briefs = [brief]
        group = ""

    members = swarm.setdefault("members", {})
    if len(members) + len(names) > MAX_MEMBERS_PER_SWARM:
        raise ValueError(f"Swarm member cap reached (max {MAX_MEMBERS_PER_SWARM}).")
    for nm in names:
        if nm in RESERVED_MEMBER_NAMES:
            raise ValueError(f"Reserved worker name: {nm}")
        if not AGENT_NAME_RE.fullmatch(nm):
            raise ValueError(f"Invalid generated worker name: {nm}")
        if nm in members:
            raise ValueError(f"Worker name already exists (killed names cannot be reused): {nm}")

    raw_model = args.get("model") if args.get("model") is not None else defaults.get("model")
    raw_effort = args.get("effort") if args.get("effort") is not None else defaults.get("effort")
    notices: list[str] = []
    model_val, effort_val = _resolve_member_model_effort(raw_model, raw_effort, state, notices)
    resolved_cwd = _normalize_cwd(
        args.get("cwd") if args.get("cwd") is not None else defaults.get("cwd"),
        os.getcwd(),
    )
    max_steps = _clamp_int(
        args.get("max_steps") if args.get("max_steps") is not None else defaults.get("max_steps"),
        DEFAULT_MAX_STEPS,
        1,
        MAX_STEPS_LIMIT,
    )
    max_rounds = _clamp_int(
        args.get("max_rounds") if args.get("max_rounds") is not None else defaults.get("max_rounds"),
        DEFAULT_MAX_ROUNDS,
        1,
        MAX_ROUNDS_LIMIT,
    )
    include_global = bool(
        args.get("include_global_mcps")
        if args.get("include_global_mcps") is not None
        else defaults.get("include_global_mcps", False)
    )
    all_mcps = bool(args.get("all_mcps") if args.get("all_mcps") is not None else defaults.get("all_mcps", False))
    include_mcps = [
        str(x).strip()
        for x in (
            args.get("include_mcps")
            if args.get("include_mcps") is not None
            else defaults.get("include_mcps", [])
        )
        if str(x).strip()
    ]

    created: list[str] = []
    for nm, br in zip(names, briefs):
        member = {
            "name": nm,
            "group": group,
            "brief": br,
            "cwd": resolved_cwd,
            "model": model_val,
            "effort": effort_val,
            "max_steps": max_steps,
            "max_rounds": max_rounds,
            "include_global_mcps": include_global,
            "all_mcps": all_mcps,
            "include_mcps": include_mcps,
            "status": "working",
            "conversation_id": "",
            "parent_request_id": "",
            "parent_response_id": "",
            "account_name": "",
            "rounds": 0,
            "last_read_seq": 0,
            "steps": 0,
            "tool_calls": 0,
            "modified_files": [],
            "verified_after_write": False,
            "verification_checks": [],
            "last_text": "",
            "errors": [],
            "live_statuses": [],
            "added_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
        }
        members[nm] = member
        queue = swarm.setdefault("queue", [])
        if nm not in queue:
            queue.append(nm)
        _append_board_unlocked(swarm, "coordinator", f"@{nm} {br}", wake_mentions=False)
        created.append(nm)
    # New workers start at the current board head so startup briefs do not re-wake them.
    head = int(swarm.get("board_head") or 0)
    for nm in created:
        members[nm]["last_read_seq"] = head
    if notices:
        existing = list(swarm.get("routing_notices") or [])
        for n in notices:
            if n not in existing:
                existing.append(n)
        swarm["routing_notices"] = existing
    return created


def _models_action(args: dict[str, Any], state: dict[str, Any] | None) -> dict[str, Any]:
    if not state:
        raise ValueError("Authentication state is required for action='models'.")
    return _models_view(state)


def swarm_action(args: dict[str, Any], *, state: dict[str, Any] | None = None) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action not in ("status", "models", "add", "model", "kill", "title", "cancel"):
        raise ValueError("action must be one of: status, models, add, model, kill, title, cancel.")

    if action == "models":
        return _models_action(args, state)

    if action == "add":
        if not state:
            raise ValueError("Authentication state is required for action='add'.")
        raw_sk = str(args.get("session_key") or "default").strip() or "default"
        sk = _normalize_session_key(raw_sk)
        explicit_sid = str(args.get("swarm_id") or "").strip()
        new_flag = bool(args.get("new_swarm", False))
        default_model = str(args.get("_default_model") or "auto").strip() or "auto"
        default_effort = str(args.get("_default_effort") or "high").strip() or "high"
        created_new = False

        if explicit_sid:
            sid = _validate_swarm_id(explicit_sid)
            if new_flag:
                raise ValueError("new_swarm cannot be combined with an explicit swarm_id.")
            if _read_swarm_file(sid) is None:
                raise ValueError(f"Swarm not found: {sid}")
        elif new_flag:
            sid = ""
        else:
            sid = _swarm_for_session_or_none(sk)

        if not sid:
            sid = f"sw_{int(time.time())}_{uuid.uuid4().hex[:8]}"
            created_new = True

        if created_new:
            swarm = _new_swarm_doc(sid, sk, args, default_model=default_model, default_effort=default_effort)
            with _swarm_flock(sid):
                created = _add_members_to_swarm_unlocked(swarm, args, state)
                _ensure_worker_unlocked(swarm)
                _write_swarm_unlocked(swarm)
                view = public_swarm_view(
                    swarm,
                    max_text_chars=_clamp_int(args.get("max_text_chars"), MAX_TEXT_CHARS, 500, 60000),
                )
        else:
            with _swarm_flock(sid):
                swarm = _read_swarm_file(sid)
                if swarm is None:
                    raise ValueError(f"Swarm not found: {sid}")
                _reconcile_worker_unlocked(swarm)
                if str(swarm.get("status") or "") != "active":
                    raise ValueError(
                        f"Swarm {sid} is {swarm.get('status')}; create a fresh one with new_swarm=true."
                    )
                if args.get("title"):
                    swarm["title"] = str(args.get("title") or "").strip()[:160]
                created = _add_members_to_swarm_unlocked(swarm, args, state)
                _ensure_worker_unlocked(swarm)
                _write_swarm_unlocked(swarm)
                view = public_swarm_view(
                    swarm,
                    max_text_chars=_clamp_int(args.get("max_text_chars"), MAX_TEXT_CHARS, 500, 60000),
                )
        view["added"] = created
        view["created_swarm"] = created_new
        return view

    if action == "status":
        raw_sid = str(args.get("swarm_id") or "").strip()
        if raw_sid:
            sid, _ = _resolve_existing_swarm_id(args)
        else:
            sk = _normalize_session_key(args.get("session_key"))
            sid = _swarm_for_session_or_none(sk)
            if not sid:
                return {
                    "swarm_id": "",
                    "session_key": sk,
                    "status": "none",
                    "board_head": 0,
                    "members": [],
                    "queue": [],
                    "routing_notices": [],
                }
        with _swarm_flock(sid):
            swarm = _read_swarm_file(sid)
            if swarm is None:
                raise ValueError(f"Swarm not found: {sid}")
            if _reconcile_worker_unlocked(swarm):
                _write_swarm_unlocked(swarm)
            return public_swarm_view(
                swarm,
                max_text_chars=_clamp_int(args.get("max_text_chars"), MAX_TEXT_CHARS, 500, 60000),
            )

    if action == "title":
        sid, _ = _resolve_existing_swarm_id(args)
        title = str(args.get("title") or "").strip()
        if not title:
            raise ValueError("title is required for action='title'.")
        with _swarm_flock(sid):
            swarm = _read_swarm_file(sid)
            if swarm is None:
                raise ValueError(f"Swarm not found: {sid}")
            if str(swarm.get("status") or "active") in TERMINAL_SWARM_STATUSES:
                raise ValueError(f"Swarm {sid} is {swarm.get('status')} (finalized); title cannot change.")
            swarm["title"] = title[:160]
            _write_swarm_unlocked(swarm)
            return public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)

    if action == "model":
        sid, _ = _resolve_existing_swarm_id(args)
        if not state:
            raise ValueError("Authentication state is required for action='model'.")
        target_name = str(args.get("name") or "").strip().lower()
        raw_m = args.get("model")
        raw_e = args.get("effort")
        if raw_m is None and raw_e is None:
            raise ValueError("Provide model and/or effort for action='model'.")
        with _swarm_flock(sid):
            swarm = _read_swarm_file(sid)
            if swarm is None:
                raise ValueError(f"Swarm not found: {sid}")
            if str(swarm.get("status") or "active") in TERMINAL_SWARM_STATUSES:
                raise ValueError(f"Swarm {sid} is {swarm.get('status')} (finalized); model/effort cannot change.")
            notices: list[str] = []
            if target_name and target_name != "coordinator":
                member = (swarm.get("members") or {}).get(target_name)
                if not isinstance(member, dict):
                    raise ValueError(f"Worker not found: {target_name}")
                if str(member.get("status") or "") == "killed":
                    raise ValueError(f"Worker {target_name} is killed.")
                if str(member.get("status") or "") == "working":
                    raise ValueError(
                        f"Worker {target_name} is working; wait until it is waiting/stopped before switching model."
                    )
                new_m, new_e = _resolve_member_model_effort(
                    raw_m if raw_m is not None else member.get("model"),
                    raw_e if raw_e is not None else member.get("effort"),
                    state,
                    notices,
                )
                member["model"] = new_m
                member["effort"] = new_e
                member["updated_at"] = _utc_now_iso()
            else:
                defaults = swarm.setdefault("defaults", {})
                new_m, new_e = _resolve_member_model_effort(
                    raw_m if raw_m is not None else defaults.get("model"),
                    raw_e if raw_e is not None else defaults.get("effort"),
                    state,
                    notices,
                )
                defaults["model"] = new_m
                defaults["effort"] = new_e
            if notices:
                existing = list(swarm.get("routing_notices") or [])
                for n in notices:
                    if n not in existing:
                        existing.append(n)
                swarm["routing_notices"] = existing
            _write_swarm_unlocked(swarm)
            view = public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)
            view["updated"] = target_name or "coordinator"
            return view

    if action == "kill":
        sid, _ = _resolve_existing_swarm_id(args)
        name = str(args.get("name") or "").strip().lower()
        if not name:
            raise ValueError("name is required for action='kill'.")
        with _swarm_flock(sid):
            swarm = _read_swarm_file(sid)
            if swarm is None:
                raise ValueError(f"Swarm not found: {sid}")
            if str(swarm.get("status") or "active") in TERMINAL_SWARM_STATUSES:
                raise ValueError(f"Swarm {sid} is {swarm.get('status')} (finalized); cannot kill workers.")
            member = (swarm.get("members") or {}).get(name)
            if not isinstance(member, dict):
                raise ValueError(f"Worker not found: {name}")
            if str(member.get("status") or "") == "killed":
                raise ValueError(f"Worker {name} is already killed.")
            member["status"] = "killed"
            member["killed_at"] = _utc_now_iso()
            member["updated_at"] = _utc_now_iso()
            swarm["queue"] = [x for x in (swarm.get("queue") or []) if x != name]
            _write_swarm_unlocked(swarm)
            view = public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)
            view["killed"] = name
            return view

    # action == "cancel"
    sid, _ = _resolve_existing_swarm_id(args)
    old_pid = 0
    with _swarm_flock(sid):
        swarm = _read_swarm_file(sid)
        if swarm is None:
            raise ValueError(f"Swarm not found: {sid}")
        current_status = str(swarm.get("status") or "active")
        if current_status == "cancelled":
            view = public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)
            view["signal_sent"] = False
            return view
        if current_status in TERMINAL_SWARM_STATUSES:
            raise ValueError(f"Swarm {sid} is already {current_status}; cannot cancel a finalized swarm.")
        worker = swarm.get("worker") or {}
        old_pid = int(worker.get("pid") or 0)
        swarm["status"] = "cancelled"
        swarm["cancelled_at"] = _utc_now_iso()
        swarm["queue"] = []
        swarm["worker"] = {"token": "", "pid": 0, "create_time": 0, "started_at": ""}
        for member in (swarm.get("members") or {}).values():
            if str(member.get("status") or "") != "killed":
                member["status"] = "killed"
                member["killed_at"] = _utc_now_iso()
            member["updated_at"] = _utc_now_iso()
        _write_swarm_unlocked(swarm)
        view = public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)
    signal_sent = _terminate_worker_pid(old_pid)
    view["signal_sent"] = signal_sent
    return view


def post_message(args: dict[str, Any]) -> dict[str, Any]:
    sid, _ = _resolve_existing_swarm_id(args)
    text = str(args.get("text") or "").strip()
    if not text:
        raise ValueError("text is required.")
    with _swarm_flock(sid):
        swarm = _read_swarm_file(sid)
        if swarm is None:
            raise ValueError(f"Swarm not found: {sid}")
        _reconcile_worker_unlocked(swarm)
        if str(swarm.get("status") or "") != "active":
            raise ValueError(f"Swarm {sid} is {swarm.get('status')}; cannot post messages.")
        info = _append_board_unlocked(swarm, "coordinator", text, wake_mentions=True)
        if info["scheduled"]:
            _ensure_worker_unlocked(swarm)
        _write_swarm_unlocked(swarm)
        return {
            "swarm_id": sid,
            "seq": int(info["msg"]["seq"]),
            "board_head": int(swarm.get("board_head") or 0),
            "from": "coordinator",
            "woke": list(info["scheduled"]),
            "pending": list(info["pending"]),
            "blocked": list(info["blocked"]),
            "unknown_mentions": list(info["unknown"]),
            "members": [
                {"name": m.get("name"), "status": m.get("status")}
                for m in (swarm.get("members") or {}).values()
            ],
        }


def _bounded_messages(
    swarm: dict[str, Any],
    *,
    since: int | None,
    limit: int,
    max_chars: int,
) -> dict[str, Any]:
    board = list(swarm.get("board") or [])
    if since is None:
        selected = board[-limit:]
    else:
        selected = [m for m in board if int(m.get("seq") or 0) > since][:limit]
    out: list[dict[str, Any]] = []
    used = 0
    truncated = False
    next_since = int(since or 0)
    for msg in selected:
        txt = str(msg.get("text") or "")
        entry = {
            "seq": int(msg.get("seq") or 0),
            "from": str(msg.get("from") or ""),
            "text": txt,
            "ts": str(msg.get("ts") or ""),
        }
        approx = len(txt) + 60
        if used + approx > max_chars:
            if out:
                truncated = True
                break
            remaining = max(200, max_chars - 80)
            entry["text"] = txt[:remaining] + "\n... [truncated]"
            truncated = True
        out.append(entry)
        next_since = entry["seq"]
        used += len(entry["text"]) + 60
        if truncated:
            break
    if since is not None and selected:
        all_matching = [m for m in board if int(m.get("seq") or 0) > since]
        if len(out) < len(all_matching):
            truncated = True
    return {
        "messages": out,
        "truncated": truncated,
        "next_since": next_since,
    }


def read_board(args: dict[str, Any]) -> dict[str, Any]:
    sid, _ = _resolve_existing_swarm_id(args)
    limit = _clamp_int(args.get("limit"), 50, 1, 100)
    max_chars = _clamp_int(args.get("max_chars"), MAX_TEXT_CHARS, 1000, 60000)
    since_raw = args.get("since")
    since: int | None
    if since_raw is None:
        since = None
    else:
        try:
            since = max(0, int(since_raw))
        except (TypeError, ValueError):
            since = None
    with _swarm_flock(sid):
        swarm = _read_swarm_file(sid)
        if swarm is None:
            raise ValueError(f"Swarm not found: {sid}")
        result = _bounded_messages(swarm, since=since, limit=limit, max_chars=max_chars)
        return {
            "swarm_id": sid,
            "title": swarm.get("title") or "",
            "status": swarm.get("status") or "active",
            "board_head": int(swarm.get("board_head") or 0),
            **result,
            "members": [
                {"name": m.get("name"), "status": m.get("status")}
                for m in (swarm.get("members") or {}).values()
            ],
        }


def wait_for_board(args: dict[str, Any]) -> dict[str, Any]:
    sid, _ = _resolve_existing_swarm_id(args)
    since_raw = args.get("since", 0)
    try:
        since = max(0, int(since_raw))
    except (TypeError, ValueError):
        since = 0
    wait_s = max(0.0, min(float(args.get("wait_seconds", 25.0) if args.get("wait_seconds") is not None else 25.0), MAX_WAIT_SECONDS))
    limit = _clamp_int(args.get("limit"), 50, 1, 100)
    max_chars = _clamp_int(args.get("max_chars"), MAX_TEXT_CHARS, 1000, 60000)
    deadline = time.monotonic() + wait_s
    while True:
        with _swarm_flock(sid):
            swarm = _read_swarm_file(sid)
            if swarm is None:
                raise ValueError(f"Swarm not found: {sid}")
            head = int(swarm.get("board_head") or 0)
            status = str(swarm.get("status") or "active")
            members = [
                {"name": m.get("name"), "status": m.get("status")}
                for m in (swarm.get("members") or {}).values()
            ]
            if head > since:
                result = _bounded_messages(swarm, since=since, limit=limit, max_chars=max_chars)
                return {
                    "swarm_id": sid,
                    "status": "new_post",
                    "swarm_status": status,
                    "board_head": head,
                    **result,
                    "members": members,
                }
            if status in TERMINAL_SWARM_STATUSES:
                return {
                    "swarm_id": sid,
                    "status": "cancelled" if status == "cancelled" else status,
                    "swarm_status": status,
                    "board_head": head,
                    "messages": [],
                    "truncated": False,
                    "next_since": since,
                    "members": members,
                }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            with _swarm_flock(sid):
                swarm = _read_swarm_file(sid)
                if swarm is None:
                    raise ValueError(f"Swarm not found: {sid}")
                head = int(swarm.get("board_head") or 0)
                status = str(swarm.get("status") or "active")
                members = [
                    {"name": m.get("name"), "status": m.get("status")}
                    for m in (swarm.get("members") or {}).values()
                ]
                if head > since:
                    continue
                return {
                    "swarm_id": sid,
                    "status": status if status in TERMINAL_SWARM_STATUSES else "timeout",
                    "swarm_status": status,
                    "board_head": head,
                    "messages": [],
                    "truncated": False,
                    "next_since": since,
                    "members": members,
                }
        time.sleep(min(WAIT_POLL_SECONDS, max(0.01, remaining)))


#[contextmanager]
def _noop_ctx() -> Iterator[None]:
    yield


# ---------------------------------------------------------------------------
# Worker-side virtual MCP server ("swarm") for agent-to-agent board access
# ---------------------------------------------------------------------------


class SwarmToolClient:
    """Virtual per-worker MCP client exposing shared board tools to a Gemini Web worker."""

    tools: list[dict[str, Any]] = [
        {
            "name": "post_message",
            "description": (
                "Post a message to the shared swarm board. Include @name of the peer or @coordinator "
                "you need to wake; use @all only for rules/decisions that genuinely concern everyone."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "Message text"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_board",
            "description": (
                "Read shared swarm board messages. Omit since to read new posts after your cursor; "
                "pass since=<seq> to read from a sequence number; returns recent messages up to a cap."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "since": {"type": "integer", "minimum": 0, "description": "Optional sequence cursor"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max messages"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_agents",
            "description": "List swarm workers with their current status (working / waiting / stopped / killed), model and round count.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    ]

    def __init__(self, swarm_id: str, agent_name: str) -> None:
        self.swarm_id = _validate_swarm_id(swarm_id)
        self.agent_name = str(agent_name)
        self.tools = copy.deepcopy(self.__class__.tools)

    def start(self, timeout: float = 15.0) -> None:
        return None

    def close(self) -> None:
        return None

    def call_tool(self, tool_name: str, args: dict[str, Any] | None = None, timeout: float = 90.0) -> tuple[bool, str]:
        try:
            params = dict(args or {})
            if tool_name == "post_message":
                return _agent_post_message(self.swarm_id, self.agent_name, str(params.get("text") or ""))
            if tool_name == "read_board":
                since_raw = params.get("since")
                since = int(since_raw) if since_raw is not None else None
                limit = _clamp_int(params.get("limit"), 40, 1, 100)
                return _agent_read_board(self.swarm_id, self.agent_name, since=since, limit=limit)
            if tool_name == "list_agents":
                return _agent_list_agents(self.swarm_id, self.agent_name)
            return False, f"Unknown swarm tool: {tool_name}"
        except Exception as exc:  # noqa: BLE001
            return False, f"Swarm tool error: {exc}"


def _agent_post_message(swarm_id: str, agent_name: str, text: str) -> tuple[bool, str]:
    body = str(text or "").strip()
    if not body:
        return False, "post_message requires non-empty text."
    with _swarm_flock(swarm_id):
        swarm = _read_swarm_file(swarm_id)
        if swarm is None:
            return False, "Swarm not found."
        if str(swarm.get("status") or "") != "active":
            return False, f"Swarm is not active (status={swarm.get('status') or 'active'})."
        member = (swarm.get("members") or {}).get(agent_name)
        if not isinstance(member, dict):
            return False, f"Unknown worker: {agent_name}"
        if str(member.get("status") or "") == "killed":
            return False, "Worker is killed and cannot post."
        info = _append_board_unlocked(swarm, agent_name, body, wake_mentions=True)
        _write_swarm_unlocked(swarm)
        seq = int(info["msg"]["seq"])
        woke = list(info["scheduled"])
        extra = f" Woke: {', '.join('@' + w for w in woke)}." if woke else ""
        return True, f"Posted as #{seq} from @{agent_name}.{extra}"


def _agent_read_board(
    swarm_id: str,
    agent_name: str,
    *,
    since: int | None,
    limit: int,
) -> tuple[bool, str]:
    with _swarm_flock(swarm_id):
        swarm = _read_swarm_file(swarm_id)
        if swarm is None:
            return False, "Swarm not found."
        member = (swarm.get("members") or {}).get(agent_name)
        if not isinstance(member, dict):
            return False, f"Unknown worker: {agent_name}"
        if str(swarm.get("status") or "") != "active":
            return False, f"Swarm is not active (status={swarm.get('status') or 'active'})."
        head = int(swarm.get("board_head") or 0)
        cursor = int(member.get("last_read_seq") or 0) if since is None else max(0, int(since))
        board = list(swarm.get("board") or [])
        matches = [m for m in board if int(m.get("seq") or 0) > cursor]
        if not matches:
            member["last_read_seq"] = max(cursor, head)
            _write_swarm_unlocked(swarm)
            return True, f"No new board messages since #{cursor} (head #{head})."
        matches = matches[:limit]
        lines: list[str] = []
        used = 0
        for msg in matches:
            txt = str(msg.get("text") or "")
            line = f"#{msg.get('seq')} @{msg.get('from')}: {txt}"
            if len(line) > 2400:
                line = line[:2380] + " ... [truncated]"
            if used + len(line) + 1 > 9000:
                lines.append("... [board output capped; call read_board with since=<last seq> to continue]")
                break
            lines.append(line)
            used += len(line) + 1
        member["last_read_seq"] = max(cursor, head)
        _write_swarm_unlocked(swarm)
        return True, "\n".join(lines) if lines else "No new board messages."


def _agent_list_agents(swarm_id: str, agent_name: str) -> tuple[bool, str]:
    with _swarm_flock(swarm_id):
        swarm = _read_swarm_file(swarm_id)
        if swarm is None:
            return False, "Swarm not found."
        if agent_name not in (swarm.get("members") or {}):
            return False, f"Unknown worker: {agent_name}"
        lines = [f"Board head #{int(swarm.get('board_head') or 0)}; swarm status: {swarm.get('status')}"]
        for nm, member in (swarm.get("members") or {}).items():
            group = f" (group {member.get('group')})" if member.get("group") else ""
            lines.append(
                f"- {nm}{group}: {member.get('status')} | model={member.get('model')} effort={member.get('effort')} "
                f"rounds={int(member.get('rounds') or 0)}/{int(member.get('max_rounds') or DEFAULT_MAX_ROUNDS)}"
            )
        return True, "\n".join(lines)


def latest_swarm_id_for_session(session_key: str) -> str:
    """Return the most recent active swarm id for a session key ('' when none)."""
    return _latest_swarm_id_for_session(_normalize_session_key(session_key))


def finalize_swarm_for_session(
    session_key: str,
    *,
    status: str = "completed",
    reason: str = "",
) -> dict[str, Any] | None:
    """Auto-finalize the active swarm for a session when its orchestration task reaches a terminal state."""
    sk = _normalize_session_key(session_key)
    term = str(status or "completed").strip().lower()
    if term not in TERMINAL_SWARM_STATUSES:
        term = "completed"
    sid = _latest_swarm_id_for_session(sk)
    if not sid:
        return None
    old_pid = 0
    with _swarm_flock(sid):
        swarm = _read_swarm_file(sid)
        if swarm is None or str(swarm.get("status") or "") != "active":
            return None
        if str(swarm.get("session_key") or "") != sk:
            return None
        old_pid = int((swarm.get("worker") or {}).get("pid") or 0)
        now = _utc_now_iso()
        swarm["status"] = term
        swarm["finished_at"] = now
        swarm["finish_reason"] = str(reason or f"orchestrator task {term}")[:240]
        swarm["updated_at"] = now
        swarm["queue"] = []
        swarm["worker"] = {"token": "", "pid": 0, "create_time": 0, "started_at": ""}
        note = f"Swarm auto-finalized ({term})."
        for member in (swarm.get("members") or {}).values():
            if str(member.get("status") or "") == "killed":
                continue
            if term == "cancelled":
                member["status"] = "killed"
                member["killed_at"] = now
            else:
                member["status"] = "stopped"
                errs = list(member.get("errors") or [])
                if note not in errs and term == "failed":
                    errs.append(note)
                    member["errors"] = errs[-8:]
            member["updated_at"] = now
        _write_swarm_unlocked(swarm)
        view = public_swarm_view(swarm, max_text_chars=MAX_TEXT_CHARS)
    view["finalized"] = True
    view["worker_signal_sent"] = _terminate_worker_pid(old_pid)
    return view


def build_orchestrator_prompt(
    user_prompt: str,
    *,
    session_key: str,
    cwd: str = "",
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    max_steps: int = 30,
) -> str:
    """Wrap a host-forwarded task with the Gemini Web swarm orchestrator protocol."""
    task = str(user_prompt or "").strip()
    workspace = str(cwd or "").strip() or "<current workspace>"
    return (
        "[agx Swarm Orchestrator Mode]\n"
        "The host forwarded this task to you (Gemini Web) as the swarm orchestrator. You own planning, worker summoning, "
        "coordination, monitoring, verification, and the final report. The host model will NOT plan or call swarm tools; "
        "it only forwards the task and verifies your final result on disk/runtime.\n\n"
        f"Session key: `{session_key}` | workspace: `{workspace}` | worker defaults: max_rounds={max_rounds}, "
        f"max_concurrency={max_concurrency} | orchestrator max_steps={max_steps}.\n\n"
        "Coordinator tools (MCP server `swarm_coord`; call them through the fenced json command contract):\n"
        "- `swarm_coord__add(name, brief, tasks=[...] or n=..., model?, effort?, cwd?, max_rounds?, max_steps?, max_concurrency?, new_swarm?)` "
        "summon Gemini Web workers. Single worker: name+brief. Group: name+brief+tasks array or n; creates `<name>-1..N` (group mention `@<name>`). "
        "Pass `new_swarm=true` ONLY on the first add for this task. Use optional model/effort only to override defaults "
        "(effort: auto|low|medium|high).\n"
        "- `swarm_coord__post(text)` post to the shared board; `@worker`, group name, or `@all` wakes waiting workers; `@coordinator` reaches you.\n"
        "- `swarm_coord__read_board(since?, limit?)` read board messages + member statuses (working/waiting/stopped/killed).\n"
        "- `swarm_coord__wait(since, wait_seconds<=55)` long-poll the board until a new post arrives or timeout; returns messages, next cursor, and member statuses.\n"
        "- `swarm_coord__model(name, model?, effort?)` switch a waiting/stopped worker's model/effort.\n"
        "- `swarm_coord__kill(name)` permanently kill one worker (name cannot be reused).\n"
        "- `swarm_coord__cancel()` cancel the whole swarm and stop its detached worker process.\n\n"
        "Required workflow:\n"
        "1. Plan the split; keep the host thin. Summon the roster early with `swarm_coord__add` (first call `new_swarm=true`). "
        "Give every worker a self-contained brief: goal, owned files/scope, coordination expectations, and instruct it to post "
        "`[done] @coordinator` with evidence when finished.\n"
        "2. Post any shared context or sequencing constraints with `swarm_coord__post` (mention only workers that must act).\n"
        "3. Monitor with repeated `swarm_coord__wait(since=<last board seq>, wait_seconds=55)`; capture `next_since`/`board_head`. "
        "When a worker posts `[done] @coordinator`, inspect results; reply with `@name` follow-up if incomplete, or let it wait. "
        "Do not busy-poll; each wait blocks up to 55s server-side (the tool call timeout allows it). Workers can @mention peers directly; only wake peers when needed.\n"
        "4. If a worker hits `max_rounds` (`stopped`) or fails, kill it if dead/blocked and summon a fresh named worker for the gap, or handle the gap explicitly. "
        "Wait until every worker is `waiting`/`stopped`/`killed` and all expected `[done]` reports arrived before concluding.\n"
        "5. Verify worker output yourself with your own workspace/MCP tools (read/grep, git diff/status, compile/syntax, tests or HTTP checks). "
        "If verification fails, post targeted `@worker` follow-ups and wait again, or fix small gaps yourself and re-verify.\n"
        "- **Windows command hygiene:** `vscode__run_command` runs through `cmd.exe /c` (not PowerShell/bash). Keep commands single-line; "
        "for complex checks write a temporary `.py`/`.ps1` with `write_file`, run it by path, then delete it. Never put unquoted "
        "`< > | &` in inline `python -c` / `node -e` code — cmd.exe treats them as redirection/pipes and leaves stray files. "
        "Prefer simple commands or script files, and confirm workspace file list is clean before finishing.\n"
        "- **Live UI verification:** for web/UI tasks, after the final edit verify in a real headless browser at desktop "
        "(e.g. 1440x900) and mobile (390x844 plus 360x800 and 320x700): zero console/page errors, "
        "`document.documentElement.scrollWidth <= window.innerWidth`, no overflowing elements beyond the viewport, and real "
        "interactions (forms, dialogs, theme toggle, navigation). Capture screenshots/DOM metrics at each viewport; never claim "
        "responsive success from static CSS alone. For backend/API tasks, run syntax checks, HTTP status checks, CRUD round-trips, "
        "and malformed-input 400/404 checks.\n"
        "- **Long-running servers:** start services detached (e.g. PowerShell `Start-Process`) so they survive tool-session "
        "teardown, then verify with a fresh HTTP request returning HTTP 200. Report URL, port, PID/launch evidence. Never claim a server "
        "is live based only on spawn success; re-check HTTP at the end.\n"
        "- **State & artifact cleanup:** restore any app state/data files mutated during testing to their baseline seed values, "
        "delete temporary scripts/screenshots/redirection artifacts, and confirm the final file list. Leave only requested "
        "deliverables (plus intentional runtime data) in the workspace.\n"
        "- **Failure RCA:** every `FAIL` in `checks`/`run_command` must be root-caused and either fixed/re-run green or explicitly "
        "listed with cause in the final report; never omit failed checks.\n"
        "6. End with one concise orchestrator report: swarm_id (from add result), worker names+final statuses, key findings, "
        "exact modified/deleted files, checks actually run with observed pass/fail, failure RCA, cleanup confirmation, and any "
        "unresolved issues. Mention any worker errors/blocked limits. The swarm is auto-finalized when this task reaches a "
        "terminal status (completed/failed/cancelled), so do not leave active workers behind; call `swarm_coord__cancel()` if you "
        "abort early.\n\n"
        f"User task:\n{task}"
    )


class SwarmCoordinatorClient:
    """Virtual MCP client exposing swarm coordinator tools to the Gemini Web orchestrator."""

    tools: list[dict[str, Any]] = [
        {
            "name": "add",
            "description": (
                "Summon Gemini Web workers into the shared swarm: single worker (name+brief) or a group "
                "(name+brief+tasks[] or n => <name>-1..N). Set new_swarm=true only for the first add of a task. "
                "Workers start immediately with a board brief and can coordinate via @name/@all mentions."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Base worker name (lowercase [a-z][a-z0-9_-]{0,31})"},
                    "brief": {"type": "string", "description": "Worker task brief"},
                    "tasks": {"type": "array", "items": {"type": "string"}, "description": "Optional task slices creating <name>-1..N"},
                    "n": {"type": "integer", "minimum": 1, "maximum": 16, "description": "Optional count sharing one brief => <name>-1..N"},
                    "model": {"type": "string", "description": "Optional worker model override"},
                    "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"], "description": "Optional thinking effort"},
                    "cwd": {"type": "string", "description": "Optional worker workspace directory"},
                    "max_rounds": {"type": "integer", "minimum": 1, "maximum": 30, "description": "Wakeup round cap per worker (default 8)"},
                    "max_steps": {"type": "integer", "minimum": 1, "maximum": 40, "description": "Tool-call steps per worker round (default 15)"},
                    "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Concurrent running workers cap (default 3)"},
                    "new_swarm": {"type": "boolean", "description": "Create a fresh swarm for this session (first add only)"},
                    "title": {"type": "string", "description": "Optional swarm title"},
                    "include_global_mcps": {"type": "boolean", "description": "Also load global MCP servers for workers"},
                    "all_mcps": {"type": "boolean", "description": "Enable all snapgent MCP servers for workers"},
                    "include_mcps": {"type": "array", "items": {"type": "string"}, "description": "Extra snapgent MCP servers for workers"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "post",
            "description": "Post a message to the shared swarm board. @worker / group / @all wakes waiting workers; @coordinator reaches the orchestrator.",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "Message text"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        {
            "name": "read_board",
            "description": "Read shared board messages after a sequence cursor (or latest) plus member statuses.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "since": {"type": "integer", "minimum": 0, "description": "Read messages with seq > since"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max messages"},
                    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000, "description": "Text budget"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "wait",
            "description": "Long-poll the shared board until a new post arrives after since or timeout; returns messages, board cursor, and member statuses.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "since": {"type": "integer", "minimum": 0, "description": "Wait for messages with seq > since"},
                    "wait_seconds": {"type": "number", "minimum": 0, "maximum": 55, "description": "Max wait seconds (default 25)"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max messages"},
                    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000, "description": "Text budget"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "model",
            "description": "Switch model/effort of one waiting/stopped worker by name.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Worker name"},
                    "model": {"type": "string", "description": "Optional new model"},
                    "effort": {"type": "string", "enum": ["auto", "low", "medium", "high"], "description": "Optional new effort"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        {
            "name": "kill",
            "description": "Permanently kill one worker by name; its name cannot be reused.",
            "inputSchema": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Worker name"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        {
            "name": "cancel",
            "description": "Cancel the whole active swarm, kill all members, and stop its detached worker process.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    ]

    def __init__(
        self,
        *,
        session_key: str,
        state: dict[str, Any],
        default_model: str = "auto",
        default_effort: str = "high",
        default_cwd: str = "",
        default_max_rounds: int = DEFAULT_MAX_ROUNDS,
        default_max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        default_include_global_mcps: bool = False,
        default_all_mcps: bool = False,
        default_include_mcps: list[str] | None = None,
    ) -> None:
        import mcp_server as ms

        self.session_key = ms.normalize_relay_session_key(str(session_key or "default").strip() or "default")
        self.state = state if isinstance(state, dict) else {}
        self.default_model = str(default_model or "auto").strip() or "auto"
        self.default_effort = str(default_effort or "high").strip() or "high"
        self.default_cwd = str(default_cwd or "").strip()
        self.default_max_rounds = _clamp_int(default_max_rounds, DEFAULT_MAX_ROUNDS, 1, MAX_ROUNDS_LIMIT)
        self.default_max_concurrency = _clamp_int(default_max_concurrency, DEFAULT_MAX_CONCURRENCY, 1, MAX_CONCURRENCY_LIMIT)
        self.default_include_global_mcps = bool(default_include_global_mcps)
        self.default_all_mcps = bool(default_all_mcps)
        self.default_include_mcps = [str(x).strip() for x in (default_include_mcps or []) if str(x).strip()]
        self.tools = copy.deepcopy(self.__class__.tools)

    def start(self, timeout: float = 15.0) -> None:
        return None

    def close(self) -> None:
        return None

    def _json(self, res: dict[str, Any]) -> tuple[bool, str]:
        return True, json.dumps(res, ensure_ascii=False, separators=(",", ":"))

    def call_tool(self, tool_name: str, args: dict[str, Any] | None = None, timeout: float = 90.0) -> tuple[bool, str]:
        try:
            name = str(tool_name or "").strip()
            params = dict(args or {})
            params["session_key"] = self.session_key
            if name == "add":
                params["action"] = "add"
                if self.default_cwd:
                    params.setdefault("cwd", self.default_cwd)
                params.setdefault("max_rounds", self.default_max_rounds)
                params.setdefault("max_concurrency", self.default_max_concurrency)
                params.setdefault("include_global_mcps", self.default_include_global_mcps)
                params.setdefault("all_mcps", self.default_all_mcps)
                if self.default_include_mcps:
                    params.setdefault("include_mcps", list(self.default_include_mcps))
                params.setdefault("max_text_chars", 6000)
                params["_default_model"] = self.default_model
                params["_default_effort"] = self.default_effort
                return self._json(swarm_action(params, state=self.state))
            if name == "post":
                return self._json(post_message(params))
            if name == "read_board":
                params.setdefault("limit", 50)
                params.setdefault("max_chars", 6000)
                return self._json(read_board(params))
            if name == "wait":
                params.setdefault("wait_seconds", 25.0)
                params.setdefault("limit", 50)
                params.setdefault("max_chars", 6000)
                return self._json(wait_for_board(params))
            if name == "model":
                params["action"] = "model"
                return self._json(swarm_action(params, state=self.state))
            if name == "kill":
                params["action"] = "kill"
                return self._json(swarm_action(params, state=self.state))
            if name == "cancel":
                params["action"] = "cancel"
                return self._json(swarm_action(params, state=self.state))
            return False, f"Unknown swarm coordinator tool: {tool_name}"
        except Exception as exc:  # noqa: BLE001
            return False, f"Swarm coordinator error: {exc}"


# ---------------------------------------------------------------------------
# Detached swarm worker process: schedules agents, delivers board wakeups
# ---------------------------------------------------------------------------


def _live_worker_check(swarm_id: str, worker_token: str) -> dict[str, Any] | None:
    swarm = _read_swarm_file(swarm_id)
    if not swarm:
        return None
    if str((swarm.get("worker") or {}).get("token") or "") != worker_token:
        return None
    if str(swarm.get("status") or "") != "active":
        return None
    return swarm


def _build_worker_prompt(
    swarm: dict[str, Any],
    member: dict[str, Any],
    pending: list[dict[str, Any]],
) -> str:
    name = member["name"]
    title = swarm.get("title") or swarm.get("swarm_id")
    peers = [
        f"{nm} ({m.get('status')})"
        for nm, m in (swarm.get("members") or {}).items()
        if nm != name
    ]
    lines = [
        f"You are worker `{name}` in the agx Gemini Web swarm `{title}` (swarm_id={swarm['swarm_id']}).",
        f"The host model is the coordinator; reach it by posting `@coordinator` on the shared board. Peers: {', '.join(peers) if peers else 'none yet'}.",
        "",
        "Your brief:",
        str(member.get("brief") or ""),
        "",
        "Shared board collaboration rules:",
        "- Use the `swarm` MCP tools listed under Connected MCP servers: `swarm__read_board`, `swarm__post_message`, `swarm__list_agents`.",
        "- Post concise updates via `swarm__post_message`. Mention `@peer` (or `@all` for a genuine swarm-wide rule/decision) when you need a waiting peer woken, and `@coordinator` when you are blocked, need a decision, or have your final result.",
        "- Waiting workers sleep at zero cost until a board post names them. Do not busy-poll; finish your turn when blocked on a peer and you will be woken by the mention.",
        "- Use your workspace/MCP tools to do the work. Do not edit files outside your ownership without agreeing on the board first; include exact verification output for any edits.",
        "- When your assignment is complete, post a concise final summary starting with `[done]` that mentions `@coordinator`, then end with a concise final summary.",
    ]
    if pending:
        lines.append("")
        lines.append("Board updates since your last cursor:")
        for msg in pending[-40:]:
            txt = str(msg.get("text") or "")
            if len(txt) > 2000:
                txt = txt[:1980] + " ... [truncated]"
            lines.append(f"#{msg.get('seq')} @{msg.get('from')}: {txt}")
    return "\n".join(lines)


def _run_agent_round(
    swarm_id: str,
    agent_name: str,
    worker_token: str,
    run_token: str,
    cancel_event: threading.Event,
    *,
    offline_auth_error: str = "",
) -> dict[str, Any]:
    import snapgent_bridge as sb

    with _swarm_flock(swarm_id):
        swarm = _live_worker_check(swarm_id, worker_token)
        if not swarm:
            return {"ok": False, "cancelled": True, "errors": ["Swarm worker token invalidated."], "text": ""}
        member = (swarm.get("members") or {}).get(agent_name)
        if not isinstance(member, dict) or str(member.get("status") or "") == "killed":
            return {"ok": False, "cancelled": True, "errors": ["Worker killed."], "text": ""}
        head = int(swarm.get("board_head") or 0)
        last_read = int(member.get("last_read_seq") or 0)
        pending = [m for m in (swarm.get("board") or []) if int(m.get("seq") or 0) > last_read]
        member["last_read_seq"] = head
        member["updated_at"] = _utc_now_iso()
        _write_swarm_unlocked(swarm)
        snapshot = copy.deepcopy(member)
        swarm_for_prompt = {
            "swarm_id": swarm.get("swarm_id"),
            "title": swarm.get("title"),
            "members": {k: {"status": v.get("status")} for k, v in (swarm.get("members") or {}).items()},
        }
        if offline_auth_error:
            return {"ok": False, "errors": [offline_auth_error], "text": ""}

    prompt = _build_worker_prompt(swarm_for_prompt, snapshot, pending)
    if cancel_event.is_set():
        return {"ok": False, "cancelled": True, "errors": ["Cancelled"], "text": ""}

    last_live_ts = 0.0

    def _on_step(step: int, msg: str) -> None:
        nonlocal last_live_ts
        now = time.monotonic()
        if now - last_live_ts < 0.8 and step > 1:
            return
        last_live_ts = now
        try:
            with _swarm_flock(swarm_id):
                sw = _live_worker_check(swarm_id, worker_token)
                if not sw:
                    return
                mem = (sw.get("members") or {}).get(agent_name)
                if not isinstance(mem, dict) or str(mem.get("status") or "") == "killed":
                    return
                live = list(mem.get("live_statuses") or [])
                entry = f"[step {step}] {msg}"
                if entry not in live:
                    live.append(entry)
                mem["live_statuses"] = live[-6:]
                mem["updated_at"] = _utc_now_iso()
                _write_swarm_unlocked(sw)
        except Exception:  # noqa: BLE001
            return

    try:
        import mcp_server as ms

        state, cookie_str = ms._load_auth_or_auto_refresh(sync_if_missing=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "errors": [f"Auth load failed: {exc}"], "text": ""}
    if not state.get("logged_in") or not cookie_str:
        try:
            import mcp_server as ms

            state, cookie_str = ms._load_auth_or_auto_refresh(sync_if_missing=True)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "errors": [f"Auth refresh failed: {exc}"], "text": ""}
    if not state.get("logged_in") or not cookie_str:
        return {"ok": False, "errors": ["Not logged in to Gemini Web."], "text": ""}

    client = SwarmToolClient(swarm_id, agent_name)
    try:
        res = sb.run_snapgent_loop(
            prompt,
            cwd=str(snapshot.get("cwd") or os.getcwd()),
            state=state,
            cookie_str=cookie_str,
            model=str(snapshot.get("model") or "auto"),
            effort=str(snapshot.get("effort") or "high"),
            conversation_id=str(snapshot.get("conversation_id") or ""),
            parent_request_id=str(snapshot.get("parent_request_id") or ""),
            parent_response_id=str(snapshot.get("parent_response_id") or ""),
            preferred_account=str(snapshot.get("account_name") or ""),
            max_steps=int(snapshot.get("max_steps") or DEFAULT_MAX_STEPS),
            include_global_mcps=bool(snapshot.get("include_global_mcps", False)),
            all_mcps=bool(snapshot.get("all_mcps", False)),
            include_mcps=list(snapshot.get("include_mcps") or []),
            timeout_per_turn=int(ga._get_effective_stream_timeout()),
            on_step=_on_step,
            cancel_event=cancel_event,
            extra_clients={"swarm": client},
        )
        return res if isinstance(res, dict) else {"ok": False, "errors": ["Invalid snapgent result"], "text": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "errors": [f"{type(exc).__name__}: {exc}"], "text": ""}


def _apply_round_result_unlocked(
    swarm: dict[str, Any],
    member: dict[str, Any],
    res: dict[str, Any],
) -> None:
    if str(member.get("status") or "") == "killed":
        return
    was_ok = bool(res.get("ok"))
    member["status"] = "waiting"
    member["updated_at"] = _utc_now_iso()
    if res.get("conversation_id"):
        member["conversation_id"] = str(res["conversation_id"])
    if res.get("parent_request_id"):
        member["parent_request_id"] = str(res["parent_request_id"])
    if res.get("parent_response_id"):
        member["parent_response_id"] = str(res["parent_response_id"])
    if res.get("account_name"):
        member["account_name"] = str(res["account_name"])
    member["steps"] = int(member.get("steps") or 0) + int(res.get("steps") or 0)
    member["tool_calls"] = int(member.get("tool_calls") or 0) + int(res.get("tool_calls") or 0)
    mods = list(member.get("modified_files") or [])
    for p in res.get("modified_files") or []:
        if str(p) not in mods:
            mods.append(str(p))
    deleted = list(member.get("deleted_files") or [])
    for p in res.get("deleted_files") or []:
        sp = str(p)
        if sp:
            if sp not in deleted:
                deleted.append(sp)
            mods = [m for m in mods if m != sp]
    member["modified_files"] = mods
    member["deleted_files"] = deleted
    failures = list(member.get("tool_failures") or [])
    for f in res.get("tool_failures") or []:
        if isinstance(f, dict) and f not in failures:
            failures.append(dict(f))
    member["tool_failures"] = failures[-12:]
    prompts = [dict(p) for p in (res.get("interactive_prompts") or []) if isinstance(p, dict)]
    member["interactive_prompts"] = prompts
    member["verified_after_write"] = bool(res.get("verified_after_write", False))
    checks = list(member.get("verification_checks") or [])
    for c in res.get("verification_checks") or []:
        if str(c) not in checks:
            checks.append(str(c))
    member["verification_checks"] = checks[-20:]
    text = str(res.get("text") or "")
    if text:
        member["last_text"] = text
    if was_ok:
        member["errors"] = []
    else:
        errs = [str(e) for e in (res.get("errors") or []) if str(e).strip()]
        if errs:
            member["errors"] = (list(member.get("errors") or []) + errs)[-8:]
    member["live_statuses"] = []
    if was_ok and prompts:
        member["status"] = "stopped"
        warning = f"Worker paused with {len(prompts)} interactive prompt(s); inspect interactive_prompts."
        errs = list(member.get("errors") or [])
        if warning not in errs:
            errs.append(warning)
        member["errors"] = errs[-8:]
        return
    if not was_ok:
        return
    if _has_unread_directive(swarm, member):
        max_rounds = int(member.get("max_rounds") or DEFAULT_MAX_ROUNDS)
        if int(member.get("rounds") or 0) < max_rounds:
            member["status"] = "working"
            queue = swarm.setdefault("queue", [])
            if member["name"] not in queue:
                queue.append(member["name"])
        else:
            member["status"] = "stopped"
            errs = list(member.get("errors") or [])
            note = f"max_rounds reached ({max_rounds}); mention blocked."
            if note not in errs:
                errs.append(note)
            member["errors"] = errs[-8:]


def run_detached_swarm_worker(swarm_id: str, worker_token: str) -> int:
    """Detached swarm worker entrypoint (`agx _swarm-worker <swarm_id> <token>`)."""
    sid = _validate_swarm_id(swarm_id)
    token = str(worker_token or "").strip()
    if not token:
        return 1
    shutdown_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        shutdown_event.set()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except Exception:  # noqa: BLE001
                pass

    with _swarm_flock(sid):
        swarm = _live_worker_check(sid, token)
        if not swarm:
            return 0
        cur_pid = os.getpid()
        swarm.setdefault("worker", {})["pid"] = cur_pid
        swarm["worker"]["create_time"] = _process_create_time(cur_pid)
        swarm["worker"]["token"] = token
        swarm["updated_at"] = _utc_now_iso()
        max_conc = _clamp_int(
            (swarm.get("defaults") or {}).get("max_concurrency"),
            DEFAULT_MAX_CONCURRENCY,
            1,
            MAX_CONCURRENCY_LIMIT,
        )
        _write_swarm_unlocked(swarm)

    executor = ThreadPoolExecutor(max_workers=max_conc, thread_name_prefix="agx-swarm")
    active: dict[str, tuple[Future[Any], threading.Event, str]] = {}
    scheduled_names: list[str] = []

    try:
        while not shutdown_event.is_set():
            scheduled: list[tuple[str, str]] = []
            with _swarm_flock(sid):
                swarm = _live_worker_check(sid, token)
                if not swarm:
                    break
                # Cancel active agents that were killed individually.
                for nm, (_fut, ev, _rtok) in list(active.items()):
                    mem = (swarm.get("members") or {}).get(nm)
                    if not isinstance(mem, dict) or str(mem.get("status") or "") == "killed":
                        ev.set()
                slots = max_conc - len(active)
                queue = list(swarm.get("queue") or [])
                changed = False
                while slots > 0 and queue:
                    nm = str(queue.pop(0) or "").strip().lower()
                    if not nm:
                        changed = True
                        continue
                    mem = (swarm.get("members") or {}).get(nm)
                    if not isinstance(mem, dict) or str(mem.get("status") or "") != "working":
                        changed = True
                        continue
                    if int(mem.get("rounds") or 0) >= int(mem.get("max_rounds") or DEFAULT_MAX_ROUNDS):
                        mem["status"] = "stopped"
                        errs = list(mem.get("errors") or [])
                        note = f"max_rounds reached ({mem.get('max_rounds')}); mention blocked."
                        if note not in errs:
                            errs.append(note)
                        mem["errors"] = errs[-8:]
                        mem["updated_at"] = _utc_now_iso()
                        changed = True
                        continue
                    mem["rounds"] = int(mem.get("rounds") or 0) + 1
                    mem["run_token"] = uuid.uuid4().hex
                    mem["updated_at"] = _utc_now_iso()
                    scheduled.append((nm, str(mem["run_token"])))
                    slots -= 1
                    changed = True
                if changed:
                    swarm["queue"] = queue
                    _write_swarm_unlocked(swarm)
            scheduled_names = []
            for nm, rtok in scheduled:
                ev = threading.Event()
                fut = executor.submit(_run_agent_round, sid, nm, token, rtok, ev)
                active[nm] = (fut, ev, rtok)
                scheduled_names.append(nm)
            done_names = [nm for nm, (fut, _ev, _r) in list(active.items()) if fut.done()]
            for nm in done_names:
                fut, ev, rtok = active.pop(nm)
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "errors": [f"Worker round crashed: {type(exc).__name__}: {exc}"], "text": ""}
                if not isinstance(res, dict):
                    res = {"ok": False, "errors": ["Invalid worker result"], "text": ""}
                with _swarm_flock(sid):
                    swarm = _live_worker_check(sid, token)
                    if not swarm:
                        break
                    member = (swarm.get("members") or {}).get(nm)
                    if isinstance(member, dict) and str(member.get("status") or "") != "killed":
                        _apply_round_result_unlocked(swarm, member, res)
                        _write_swarm_unlocked(swarm)
            if not scheduled and not active:
                stop_now = False
                with _swarm_flock(sid):
                    swarm = _live_worker_check(sid, token)
                    if not swarm:
                        break
                    if swarm.get("queue"):
                        continue
                    # Re-check active names are gone; no pending work remains.
                    swarm["worker"] = {
                        "token": "",
                        "pid": 0,
                        "create_time": 0,
                        "started_at": "",
                    }
                    swarm["updated_at"] = _utc_now_iso()
                    _write_swarm_unlocked(swarm)
                    stop_now = True
                if stop_now:
                    break
            if not scheduled and not done_names:
                time.sleep(WORKER_POLL_SECONDS)
    finally:
        for _nm, (_fut, ev, _r) in list(active.items()):
            ev.set()
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass
        with _swarm_flock(sid):
            swarm = _live_worker_check(sid, token)
            if swarm:
                # Unexpected exit path: mark in-flight workers stopped and clear token.
                for member in (swarm.get("members") or {}).values():
                    if str(member.get("status") or "") == "working":
                        member["status"] = "stopped"
                        errs = list(member.get("errors") or [])
                        note = "Swarm worker exited unexpectedly; mention this worker to revive it."
                        if note not in errs:
                            errs.append(note)
                        member["errors"] = errs[-8:]
                        member["updated_at"] = _utc_now_iso()
                swarm["queue"] = []
                swarm["worker"] = {"token": "", "pid": 0, "create_time": 0, "started_at": ""}
                _write_swarm_unlocked(swarm)
    return 0
