#!/usr/bin/env python3
"""agx 多账号池注册表、跨进程持久化冷却状态机与严密模型能力路由引擎。

核心设计不变量：
1. 跨平台并发安全：进程内可重入 RLock + 跨进程 `fcntl.flock(LOCK_EX)`（Windows 走 `agx_fcntl_win`）
   保护所有 `accounts.json` 读-改-写（RMW）事务，配合同目录临时文件 `fsync` + `os.replace` 原子落盘。
2. 零全局状态污染：所有运行时凭证与会话状态封装在不可变 `AccountSlot` 中；请求中途的临时
   Failover 绝不篡改 `active` 指针、根 `cookie.txt` / `session_state.json` 或跨号污染 `last_conversation`。
3. 跨进程共享冷却视图：基于 Unix epoch 秒 (`time.time()`) 将 `cooldown_until` / `fail_count` 持久化至
   `accounts.json`，辅以 `(st_ino, st_mtime_ns, st_size)` 内存热缓存，兼顾跨进程一致性与常态零写放大。
4. 严密模型能力过滤：显式请求 `MODE_CATEGORY_ULTRA` / `MODE_CATEGORY_PRO` 等档位或指定 `mode_id` 时，
   严格核验已同步账号的 `available_models`，彻底杜绝未命中误返 `True` 导致 Plus 账号抢单降级的缺陷。

依赖要求：仅使用 Python 3 标准库，复用 `agx_cli` 与 `agx_fcntl_win`。
"""

from __future__ import annotations

import copy
try:
    import fcntl
except ImportError:  # Windows: POSIX-only module
    import agx_fcntl_win as fcntl  # type: ignore[no-redef]
import json
import os
import re
import shlex
import shutil
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

import agx_cli as ga

# ---------------------------------------------------------------------------
# 并发锁与热缓存状态
# ---------------------------------------------------------------------------

_POOL_RLOCK = threading.RLock()
# lock_path -> (reentrant_depth, open_fd)
_POOL_LOCK_FDS: dict[Path, tuple[int, int]] = {}

_CACHE_LOCK = threading.RLock()
# resolved_base_dir -> ((st_ino, st_mtime_ns, st_size), parsed_config_dict)
_CONFIG_CACHE: dict[Path, tuple[tuple[int, int, int], dict[str, Any]]] = {}

# CWE-22 账号槽位名称白名单：首字符必须为字母或数字，总长 1..64
_ACCOUNT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._@-]{0,63}$")
_WIN32_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

_TRANSIENT_STATE_KEYS = frozenset({
    "_account_name",
    "_account_dir",
    "_cookie_file",
    "_state_file",
    "_refreshed_cookie",
})

# ---------------------------------------------------------------------------
# 错误分类与冷却退避常量
# ---------------------------------------------------------------------------

_RATE_LIMIT_ERROR_CODES = frozenset({
    "429",
    "8",
    "1030",
    "1037",
    "1087",
    "RESOURCE_EXHAUSTED",
})

_AUTH_ERROR_CODES = frozenset({
    "401",
    "403",
    "1061",
    "7",
    "16",
    "UNAUTHENTICATED",
    "PERMISSION_DENIED",
})

_SERVER_ERROR_CODES = frozenset({
    "500",
    "502",
    "503",
    "504",
    "UNAVAILABLE",
    "INTERNAL",
    "DEADLINE_EXCEEDED",
})

_SCOTTY_FAILOVER_STATUSES = frozenset({401, 403, 429, 500, 502, 503, 504})
_HTTP_FAILOVER_STATUSES = frozenset({"401", "403", "429", "500", "502", "503", "504"})

# ---------------------------------------------------------------------------
# 模型能力与跨生态档位规则
# ---------------------------------------------------------------------------

_MODEL_PREFIXES = (
    "agx/",
    "agx-local/",
    "google/",
    "vertex_ai/",
    "vertex/",
    "openai/",
    "anthropic/",
    "models/",
)

_EFFORT_SUFFIXES = (
    "-deep-think",
    "-xhigh",
    "-max",
    "-extended",
    "-high",
    "-medium",
    "-minimal",
    "-standard",
    "-low",
)

_AUTO_MODEL_NAMES = frozenset({
    "",
    "auto",
    "auto-best",
    "best",
    "gemini-auto",
    "default",
})

# 跨协议自适应外部模型别名 -> 期望最低 tier_rank (3=Ultra, 2=Pro, 1=Fast)
_EXTERNAL_ADAPTIVE_MODEL_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^claude-.*opus", re.IGNORECASE), 3),
    (re.compile(r"^claude-.*sonnet", re.IGNORECASE), 2),
    (re.compile(r"^claude-.*haiku", re.IGNORECASE), 1),
    (re.compile(r"^(?:o1|o3|gpt-5)(?:$|[-_])", re.IGNORECASE), 3),
    (re.compile(r"^gpt-4\.1-(?:mini|nano)", re.IGNORECASE), 1),
    (re.compile(r"^gpt-4o-mini", re.IGNORECASE), 1),
    (re.compile(r"^(?:gpt-4|o4-mini)", re.IGNORECASE), 2),
    (re.compile(r"^deepseek-reasoner", re.IGNORECASE), 3),
    (re.compile(r"^deepseek-chat", re.IGNORECASE), 2),
)

_EXPLICIT_MODEL_TO_CATEGORY: dict[str, str] = {
    # Ultra / Carbon / Deep Think
    "ultra": "MODE_CATEGORY_ULTRA",
    "mode-category-ultra": "MODE_CATEGORY_ULTRA",
    "carbon": "MODE_CATEGORY_ULTRA",
    "4-carbon": "MODE_CATEGORY_ULTRA",
    "gemini-carbon": "MODE_CATEGORY_ULTRA",
    "gemini-4-carbon": "MODE_CATEGORY_ULTRA",
    "gemini-ultra": "MODE_CATEGORY_ULTRA",
    "gemini-2.5-ultra": "MODE_CATEGORY_ULTRA",
    "gemini-3-ultra": "MODE_CATEGORY_ULTRA",
    "gemini-4-ultra": "MODE_CATEGORY_ULTRA",
    "deep-think": "MODE_CATEGORY_ULTRA",
    "gemini-deep-think": "MODE_CATEGORY_ULTRA",
    "gemini-4-deep-think": "MODE_CATEGORY_ULTRA",
    # Pro / Neon
    "pro": "MODE_CATEGORY_PRO",
    "mode-category-pro": "MODE_CATEGORY_PRO",
    "neon": "MODE_CATEGORY_PRO",
    "4-neon": "MODE_CATEGORY_PRO",
    "gemini-neon": "MODE_CATEGORY_PRO",
    "gemini-4-neon": "MODE_CATEGORY_PRO",
    "gemini-pro": "MODE_CATEGORY_PRO",
    "gemini-1.5-pro": "MODE_CATEGORY_PRO",
    "gemini-2.0-pro": "MODE_CATEGORY_PRO",
    "gemini-2.5-pro": "MODE_CATEGORY_PRO",
    "gemini-2.5-pro-preview": "MODE_CATEGORY_PRO",
    "gemini-3-pro": "MODE_CATEGORY_PRO",
    "gemini-3-pro-preview": "MODE_CATEGORY_PRO",
    "gemini-3.1-pro": "MODE_CATEGORY_PRO",
    "gemini-4-pro": "MODE_CATEGORY_PRO",
    # Thinking
    "thinking": "MODE_CATEGORY_THINKING",
    "mode-category-thinking": "MODE_CATEGORY_THINKING",
    "gemini-thinking": "MODE_CATEGORY_THINKING",
    "gemini-2.0-flash-thinking": "MODE_CATEGORY_THINKING",
    "gemini-2.0-flash-thinking-exp": "MODE_CATEGORY_THINKING",
    # Fast Dynamic Thinking
    "fast-dynamic": "MODE_CATEGORY_FAST_DYNAMIC_THINKING",
    "fast-dynamic-thinking": "MODE_CATEGORY_FAST_DYNAMIC_THINKING",
    "mode-category-fast-dynamic-thinking": "MODE_CATEGORY_FAST_DYNAMIC_THINKING",
    # Flash Plus
    "flash-plus": "MODE_CATEGORY_FLASH_PLUS",
    "mode-category-flash-plus": "MODE_CATEGORY_FLASH_PLUS",
    "gemini-flash-plus": "MODE_CATEGORY_FLASH_PLUS",
    # Flash Lite
    "flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "mode-category-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "gemini-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "gemini-2.0-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "gemini-2.5-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "gemini-3-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    "gemini-4-flash-lite": "MODE_CATEGORY_FLASH_LITE",
    # Fast / Hydrogen / Flash
    "fast": "MODE_CATEGORY_FAST",
    "mode-category-fast": "MODE_CATEGORY_FAST",
    "hydrogen": "MODE_CATEGORY_FAST",
    "4-hydrogen": "MODE_CATEGORY_FAST",
    "gemini-hydrogen": "MODE_CATEGORY_FAST",
    "gemini-4-hydrogen": "MODE_CATEGORY_FAST",
    "helium": "MODE_CATEGORY_FAST",
    "4-helium": "MODE_CATEGORY_FAST",
    "gemini-helium": "MODE_CATEGORY_FAST",
    "gemini-4-helium": "MODE_CATEGORY_FAST",
    "flash": "MODE_CATEGORY_FAST",
    "gemini-flash": "MODE_CATEGORY_FAST",
    "gemini-1.5-flash": "MODE_CATEGORY_FAST",
    "gemini-2.0-flash": "MODE_CATEGORY_FAST",
    "gemini-2.5-flash": "MODE_CATEGORY_FAST",
    "gemini-2.5-flash-preview": "MODE_CATEGORY_FAST",
    "gemini-3-flash": "MODE_CATEGORY_FAST",
    "gemini-3-flash-preview": "MODE_CATEGORY_FAST",
    "gemini-4-flash": "MODE_CATEGORY_FAST",
    # Auto
    "auto": "MODE_CATEGORY_AUTO",
    "mode-category-auto": "MODE_CATEGORY_AUTO",
    "gemini-auto": "MODE_CATEGORY_AUTO",
}

_CATEGORY_ORDER_RANK: dict[str, int] = {
    "MODE_CATEGORY_ULTRA": 0,
    "MODE_CATEGORY_PRO": 1,
    "MODE_CATEGORY_THINKING": 2,
    "MODE_CATEGORY_FAST_DYNAMIC_THINKING": 3,
    "MODE_CATEGORY_FLASH_PLUS": 4,
    "MODE_CATEGORY_FAST": 5,
    "MODE_CATEGORY_FLASH_LITE": 6,
    "MODE_CATEGORY_AUTO": 7,
}


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccountSlot:
    """不可变单槽位凭证与运行时元数据快照（无全局副作用）。"""

    name: str
    is_legacy_root: bool
    account_dir: Path
    cookie_file: Path
    state_file: Path
    cdp_profile_dir: Path
    cookie_str: str
    state: dict[str, Any]
    enabled: bool = True
    is_active: bool = False
    cooldown_until: float = 0.0
    fail_count: int = 0
    last_error_code: str = ""

    def is_cooling(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        return self.cooldown_until > ts

    def cooldown_remaining(self, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        return max(0.0, self.cooldown_until - ts)


# ---------------------------------------------------------------------------
# 基础目录、权限收紧、原子写入与排他文件锁
# ---------------------------------------------------------------------------


def _resolve_base_dir(base_dir: Path | None = None) -> Path:
    raw = Path(base_dir).expanduser() if base_dir is not None else Path(ga.BASE_DIR).expanduser()
    return raw.resolve()


def _ensure_private_dir(path: Path) -> None:
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    if not existed:
        ga._tighten_win32_user_acl(path)


def _atomic_write_secret(path: Path, content: str) -> None:
    """同目录临时文件 + fsync + os.replace 原子写入 0600 敏感文件。"""
    _ensure_private_dir(path.parent)
    tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        ga._tighten_win32_user_acl(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@contextmanager
def _pool_flock(base_dir: Path | None = None) -> Iterator[Path]:
    """线程可重入 RLock + 跨进程 `fcntl.flock(LOCK_EX)` 排他锁上下文。"""
    root = _resolve_base_dir(base_dir)
    lock_path = root / ".accounts.lock"
    with _POOL_RLOCK:
        depth, fd = _POOL_LOCK_FDS.get(lock_path, (0, -1))
        if depth == 0:
            _ensure_private_dir(root)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            ga._tighten_win32_user_acl(lock_path)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except Exception:
                os.close(fd)
                raise
        _POOL_LOCK_FDS[lock_path] = (depth + 1, fd)
        try:
            yield root
        finally:
            cur_depth, cur_fd = _POOL_LOCK_FDS.get(lock_path, (1, fd))
            next_depth = cur_depth - 1
            if next_depth <= 0:
                _POOL_LOCK_FDS.pop(lock_path, None)
                if cur_fd >= 0:
                    try:
                        fcntl.flock(cur_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(cur_fd)
            else:
                _POOL_LOCK_FDS[lock_path] = (next_depth, cur_fd)


def validate_account_name(name: str) -> str:
    """校验并规范化账号槽位名（防御 CWE-22 路径穿越与非法字符）。"""
    if not isinstance(name, str):
        raise ValueError(f"Invalid account name {name!r}: expected str.")
    clean = name.strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or ".." in clean
        or not _ACCOUNT_NAME_RE.fullmatch(clean)
    ):
        raise ValueError(
            f"Invalid account name {name!r}: must match ^[a-zA-Z0-9][a-zA-Z0-9._@-]{{0,63}}$."
        )
    stem_low = clean.split(".", 1)[0].lower()
    if stem_low in _WIN32_RESERVED_NAMES:
        raise ValueError(f"Invalid account name {name!r}: reserved device name.")
    return clean


def get_pool_config_path(base_dir: Path | None = None) -> Path:
    return _resolve_base_dir(base_dir) / "accounts.json"


def get_account_dir(name: str, base_dir: Path | None = None) -> Path:
    """获取槽位目录并执行 CWE-22 路径包含边界核验。"""
    clean = validate_account_name(name)
    root = _resolve_base_dir(base_dir)
    accounts_root = (root / "accounts").resolve()
    candidate = root / "accounts" / clean
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlinked account directory: {candidate}")
    resolved = candidate.resolve()
    try:
        rel = resolved.relative_to(accounts_root)
    except ValueError as exc:
        raise ValueError(f"Account path escapes pool directory: {name!r}") from exc
    if len(rel.parts) != 1 or rel.parts[0] != clean:
        raise ValueError(f"Account path canonicalization mismatch: {name!r}")
    return candidate


def _sanitize_name_seed(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._@-]+", "-", (raw or "").strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned.lstrip("._@-").rstrip("-")
    if len(cleaned) > 56:
        cleaned = cleaned[:56].rstrip("-")
    if not cleaned or cleaned.split(".", 1)[0].lower() in _WIN32_RESERVED_NAMES:
        fb = re.sub(r"[^a-zA-Z0-9._@-]+", "-", (fallback or "account-1").strip()).lstrip("._@-")
        cleaned = (fb[:56] if fb else "account-1") or "account-1"
    try:
        return validate_account_name(cleaned)
    except ValueError:
        return "account-1"


def derive_account_name_from_state(
    state: dict[str, Any],
    fallback: str = "account-1",
    *,
    base_dir: Path | None = None,
    existing_names: Iterable[str] | None = None,
) -> str:
    """从 `state['email']`（或 `gaia_id`）派生安全槽位名，重名时自动递增 `-2`, `-3`。"""
    st = state if isinstance(state, dict) else {}
    email = str(st.get("email") or "").strip()
    gaia_id = str(st.get("gaia_id") or "").strip()
    if email:
        seed = _sanitize_name_seed(email, fallback)
    elif gaia_id:
        seed = _sanitize_name_seed(f"gaia-{gaia_id}", fallback)
    else:
        seed = _sanitize_name_seed(fallback, "account-1")

    taken_lower: set[str] = set()
    if existing_names is not None:
        taken_lower.update(str(n).strip().lower() for n in existing_names if str(n).strip())
    else:
        cfg = load_pool_config(base_dir)
        for item in cfg.get("accounts") or []:
            if isinstance(item, dict) and item.get("name"):
                taken_lower.add(str(item["name"]).strip().lower())

    if seed.lower() not in taken_lower:
        return seed

    idx = 2
    while True:
        suffix = f"-{idx}"
        max_stem = 64 - len(suffix)
        stem = seed[:max_stem].rstrip("-") or "account"
        cand = validate_account_name(f"{stem}{suffix}")
        if cand.lower() not in taken_lower:
            return cand
        idx += 1


# ---------------------------------------------------------------------------
# 注册表读写与 `(st_ino, st_mtime_ns, st_size)` 热缓存
# ---------------------------------------------------------------------------


def invalidate_pool_cache(base_dir: Path | None = None) -> None:
    with _CACHE_LOCK:
        if base_dir is None:
            _CONFIG_CACHE.clear()
        else:
            _CONFIG_CACHE.pop(_resolve_base_dir(base_dir), None)


def _stat_fingerprint(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))


def _normalize_registry_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"active": "", "accounts": []}
    active = str(raw.get("active") or "").strip()
    raw_accounts = raw.get("accounts")
    accounts: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw_accounts, list):
        for item in raw_accounts:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or "").strip()
            if not raw_name:
                continue
            try:
                clean_name = validate_account_name(raw_name)
            except ValueError:
                continue
            if clean_name in seen:
                continue
            seen.add(clean_name)
            accounts.append({
                "name": clean_name,
                "enabled": bool(item.get("enabled", True)),
                "email": str(item.get("email") or ""),
                "gaia_id": str(item.get("gaia_id") or ""),
                "logged_in": bool(item.get("logged_in", False)),
                "tier_badge": str(item.get("tier_badge") or ""),
                "cookie_source_mode": str(item.get("cookie_source_mode") or ""),
                "cooldown_until": max(0.0, float(item.get("cooldown_until") or 0.0)),
                "fail_count": max(0, int(item.get("fail_count") or 0)),
                "last_error_code": str(item.get("last_error_code") or ""),
                "updated_at": str(item.get("updated_at") or ""),
            })
    if active and active not in seen:
        active = accounts[0]["name"] if accounts else ""
    return {"active": active, "accounts": accounts}


def _read_registry_unlocked(root: Path) -> dict[str, Any]:
    """在已持有 `_pool_flock(root)` 时直接从磁盘读取最新注册表并刷新缓存。"""
    cfg_path = root / "accounts.json"
    if not cfg_path.is_file():
        with _CACHE_LOCK:
            _CONFIG_CACHE.pop(root, None)
        return {"active": "", "accounts": []}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"active": "", "accounts": []}
    normalized = _normalize_registry_dict(raw)
    fp = _stat_fingerprint(cfg_path)
    if fp is not None:
        with _CACHE_LOCK:
            _CONFIG_CACHE[root] = (fp, copy.deepcopy(normalized))
    return normalized


def _write_registry_unlocked(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """在已持有 `_pool_flock(root)` 时原子落盘注册表并立即更新热缓存。"""
    cfg_path = root / "accounts.json"
    normalized = _normalize_registry_dict(cfg)
    _atomic_write_secret(cfg_path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    fp = _stat_fingerprint(cfg_path)
    if fp is not None:
        with _CACHE_LOCK:
            _CONFIG_CACHE[root] = (fp, copy.deepcopy(normalized))
    return normalized


def load_pool_config(base_dir: Path | None = None) -> dict[str, Any]:
    """读取 `accounts.json`（命中热缓存时免锁零 I/O，文件变更时排他读取刷新）。"""
    root = _resolve_base_dir(base_dir)
    cfg_path = root / "accounts.json"
    fp = _stat_fingerprint(cfg_path)
    if fp is None:
        with _CACHE_LOCK:
            _CONFIG_CACHE.pop(root, None)
        return {"active": "", "accounts": []}

    with _CACHE_LOCK:
        cached = _CONFIG_CACHE.get(root)
        if cached is not None and cached[0] == fp:
            return copy.deepcopy(cached[1])

    with _pool_flock(root):
        return copy.deepcopy(_read_registry_unlocked(root))


def has_pool_accounts(base_dir: Path | None = None) -> bool:
    """判断 `accounts.json` 中是否已注册至少 1 个池账号。"""
    cfg = load_pool_config(base_dir)
    return bool(cfg.get("accounts"))


# ---------------------------------------------------------------------------
# Cookie / State 规范化与根会话兼容同步
# ---------------------------------------------------------------------------


def _clean_state_for_disk(state: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {}
    return {
        k: copy.deepcopy(v)
        for k, v in state.items()
        if k not in _TRANSIENT_STATE_KEYS
    }


def _normalize_cookie_text(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    parsed = ga.parse_cookie_input(text)
    if parsed:
        return parsed
    if "=" in text:
        return ga.normalize_cookie_pairs(text)
    return ""


def _read_cookie_file(cookie_file: Path) -> str:
    if not cookie_file.is_file():
        return ""
    try:
        return _normalize_cookie_text(cookie_file.read_text(encoding="utf-8"))
    except OSError:
        return ""


def _read_state_file(state_file: Path) -> dict[str, Any]:
    if not state_file.is_file():
        return {}
    try:
        loaded = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return _clean_state_for_disk(loaded) if isinstance(loaded, dict) else {}


def _extract_cookie_source_mode(state: dict[str, Any]) -> str:
    cs = state.get("cookie_source")
    if isinstance(cs, dict):
        return str(cs.get("mode") or "").strip()
    if isinstance(cs, str):
        return cs.strip()
    return ""


def _render_env_file_content(state: dict[str, Any], root_cookie_file: Path) -> str:
    """渲染与 `agx_cli.save_env_file` 完全一致的 `session.env`，绑定指定 `base_dir`。"""
    defaults = ga.get_effective_defaults(state)
    rpc_prefix = ga.normalize_rpc_prefix(str(state.get("rpc_prefix", ga.DEFAULT_RPC_PREFIX)))
    cookie_path_q = shlex.quote(str(root_cookie_file))
    lines = [
        "# 由 agx sync 自动生成；可安全 source",
        f'if [ -f {cookie_path_q} ]; then export GEMINI_COOKIE="$(cat {cookie_path_q})"; fi',
        f"export GEMINI_BL={shlex.quote(str(state.get('bl', ga.DEFAULT_BL)))}",
        f"export GEMINI_FSID={shlex.quote(str(state.get('f_sid', '')))}",
        f"export GEMINI_SNLM0E={shlex.quote(str(state.get('snlm0e', '')))}",
        f"export GEMINI_PI9WOB={shlex.quote(str(state.get('server_token', '')))}",
        f"export GEMINI_API_KEY={shlex.quote(str(state.get('api_key', ga.DEFAULT_API_KEY)))}",
        f"export GEMINI_AUTHUSER={shlex.quote(str(state.get('authuser', '0')))}",
        f"export GEMINI_RPC_PREFIX={shlex.quote(rpc_prefix)}",
        f"export GEMINI_XSRF={shlex.quote(str(state.get('graphql_xsrf', '')))}",
        f"export GEMINI_PA_HOST={shlex.quote(str(state.get('pa_host', ga.DEFAULT_PA_HOST)))}",
        f"export GEMINI_MODEL={shlex.quote(defaults['model'])}",
        f"export GEMINI_MODE_ID={shlex.quote(defaults['mode_id'])}",
        f"export GEMINI_EFFORT={shlex.quote(defaults['effort'])}",
    ]
    return "\n".join(lines) + "\n"


def _write_root_files(
    root: Path,
    *,
    cookie_str: str | None,
    state: dict[str, Any],
    write_env: bool = True,
) -> None:
    """将活跃槽位状态原子镜像至 `<base_dir>/cookie.txt`, `session_state.json` 与 `session.env`。"""
    root_cookie_file = root / "cookie.txt"
    root_state_file = root / "session_state.json"
    root_env_file = root / "session.env"
    clean_state = _clean_state_for_disk(state)

    def _do_write() -> None:
        if cookie_str is not None:
            payload = (cookie_str + "\n") if cookie_str else ""
            _atomic_write_secret(root_cookie_file, payload)
        _atomic_write_secret(
            root_state_file,
            json.dumps(clean_state, ensure_ascii=False, indent=2) + "\n",
        )
        if write_env:
            _atomic_write_secret(
                root_env_file,
                _render_env_file_content(clean_state, root_cookie_file),
            )

    if root == Path(ga.BASE_DIR).expanduser().resolve():
        with ga._state_flock():
            _do_write()
    else:
        _do_write()


def load_legacy_root_slot(base_dir: Path | None = None) -> AccountSlot:
    """加载单账号兼容模式下的根会话槽位 (`name='default', is_legacy_root=True`)。"""
    root = _resolve_base_dir(base_dir)
    cookie_file = root / "cookie.txt"
    state_file = root / "session_state.json"
    cdp_dir = root / "cdp-profile"
    return AccountSlot(
        name="default",
        is_legacy_root=True,
        account_dir=root,
        cookie_file=cookie_file,
        state_file=state_file,
        cdp_profile_dir=cdp_dir,
        cookie_str=_read_cookie_file(cookie_file),
        state=_read_state_file(state_file),
        enabled=True,
        is_active=True,
        cooldown_until=0.0,
        fail_count=0,
        last_error_code="",
    )


def _build_slot_from_entry(
    root: Path,
    entry: dict[str, Any],
    *,
    active_name: str,
) -> AccountSlot:
    name = validate_account_name(str(entry["name"]))
    acct_dir = get_account_dir(name, root)
    cookie_file = acct_dir / "cookie.txt"
    state_file = acct_dir / "session_state.json"
    cdp_dir = acct_dir / "cdp-profile"
    return AccountSlot(
        name=name,
        is_legacy_root=False,
        account_dir=acct_dir,
        cookie_file=cookie_file,
        state_file=state_file,
        cdp_profile_dir=cdp_dir,
        cookie_str=_read_cookie_file(cookie_file),
        state=_read_state_file(state_file),
        enabled=bool(entry.get("enabled", True)),
        is_active=(name == active_name),
        cooldown_until=max(0.0, float(entry.get("cooldown_until") or 0.0)),
        fail_count=max(0, int(entry.get("fail_count") or 0)),
        last_error_code=str(entry.get("last_error_code") or ""),
    )


def get_account_slot(name: str, *, base_dir: Path | None = None) -> AccountSlot:
    """按槽位名读取池中已注册的 `AccountSlot`。"""
    clean_name = validate_account_name(name)
    root = _resolve_base_dir(base_dir)
    cfg = load_pool_config(root)
    active_name = str(cfg.get("active") or "")
    for entry in cfg.get("accounts") or []:
        if entry["name"] == clean_name:
            return _build_slot_from_entry(root, entry, active_name=active_name)
    raise KeyError(f"Account {clean_name!r} is not registered in account pool.")


def sync_active_slot_to_root(name: str, base_dir: Path | None = None) -> None:
    """显式将指定 `active` 槽位的 `cookie.txt`、`session_state.json` 与 `session.env` 原子镜像至根目录。

    注意：仅在显式切换活跃账号、添加首个活跃账号、刷新当前活跃账号或移除活跃账号后自动晋升时调用；
    请求中途的临时 Failover 绝不调用本函数。
    """
    clean_name = validate_account_name(name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        if not any(a["name"] == clean_name for a in cfg["accounts"]):
            raise KeyError(f"Account {clean_name!r} is not registered in account pool.")
        acct_dir = get_account_dir(clean_name, root)
        cookie_str = _read_cookie_file(acct_dir / "cookie.txt")
        state = _read_state_file(acct_dir / "session_state.json")
        _write_root_files(root, cookie_str=cookie_str, state=state, write_env=True)


def adopt_root_account_if_needed(base_dir: Path | None = None) -> str | None:
    """当池尚为空且根 `cookie.txt` + `session_state.json` 已有 `logged_in=True` 会话时，自动无损纳管为首个槽位。"""
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        if cfg["accounts"]:
            return None

        root_cookie_file = root / "cookie.txt"
        root_state_file = root / "session_state.json"
        if not root_state_file.is_file() or not root_cookie_file.is_file():
            return None

        root_state = _read_state_file(root_state_file)
        if not bool(root_state.get("logged_in")):
            return None

        root_cookie = _read_cookie_file(root_cookie_file)
        if not root_cookie:
            try:
                raw_cookie = root_cookie_file.read_text(encoding="utf-8").strip()
            except OSError:
                raw_cookie = ""
            if not raw_cookie:
                return None
            root_cookie = raw_cookie

        slot_name = derive_account_name_from_state(
            root_state,
            fallback="primary",
            existing_names=(),
            base_dir=root,
        )
        _upsert_slot_unlocked(
            root,
            cfg,
            name=slot_name,
            cookie_str=root_cookie,
            state=root_state,
            make_active=True,
            enabled=True,
            sync_root=False,
        )
        return slot_name


def _is_same_identity_as_root(
    root: Path,
    incoming_name: str,
    incoming_cookie: str,
    incoming_state: dict[str, Any],
) -> bool:
    root_state = _read_state_file(root / "session_state.json")
    if not bool(root_state.get("logged_in")):
        return False
    root_gaia = str(root_state.get("gaia_id") or "").strip()
    inc_gaia = str(incoming_state.get("gaia_id") or "").strip()
    if root_gaia and inc_gaia and root_gaia == inc_gaia:
        return True
    root_email = str(root_state.get("email") or "").strip().lower()
    inc_email = str(incoming_state.get("email") or "").strip().lower()
    if root_email and inc_email and root_email == inc_email:
        return True
    root_cookie = _read_cookie_file(root / "cookie.txt")
    if root_cookie and incoming_cookie and root_cookie == incoming_cookie:
        return True
    derived_root = derive_account_name_from_state(
        root_state,
        fallback="primary",
        existing_names=(),
        base_dir=root,
    )
    return derived_root.lower() == incoming_name.lower()


# ---------------------------------------------------------------------------
# 账号 CRUD 与单轮运行时状态写回
# ---------------------------------------------------------------------------


def _upsert_slot_unlocked(
    root: Path,
    cfg: dict[str, Any],
    *,
    name: str,
    cookie_str: str,
    state: dict[str, Any],
    make_active: bool,
    enabled: bool,
    sync_root: bool = True,
) -> AccountSlot:
    clean_name = validate_account_name(name)
    acct_dir = get_account_dir(clean_name, root)
    cdp_dir = acct_dir / "cdp-profile"
    _ensure_private_dir(acct_dir)
    _ensure_private_dir(cdp_dir)

    cookie_file = acct_dir / "cookie.txt"
    state_file = acct_dir / "session_state.json"

    norm_cookie = _normalize_cookie_text(cookie_str)
    if not norm_cookie and cookie_str.strip():
        norm_cookie = cookie_str.strip()
    if norm_cookie or not cookie_file.is_file():
        _atomic_write_secret(cookie_file, (norm_cookie + "\n") if norm_cookie else "")
    else:
        norm_cookie = _read_cookie_file(cookie_file)

    clean_state = _clean_state_for_disk(state)
    _atomic_write_secret(
        state_file,
        json.dumps(clean_state, ensure_ascii=False, indent=2) + "\n",
    )

    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    logged_in = bool(clean_state.get("logged_in"))
    badge = account_tier_badge(clean_state)
    source_mode = _extract_cookie_source_mode(clean_state)

    existing_entry: dict[str, Any] | None = None
    for item in cfg["accounts"]:
        if item["name"] == clean_name:
            existing_entry = item
            break

    reset_health = bool(logged_in and cookie_str.strip())
    if existing_entry is None:
        entry = {
            "name": clean_name,
            "enabled": bool(enabled),
            "email": str(clean_state.get("email") or ""),
            "gaia_id": str(clean_state.get("gaia_id") or ""),
            "logged_in": logged_in,
            "tier_badge": badge,
            "cookie_source_mode": source_mode,
            "cooldown_until": 0.0,
            "fail_count": 0,
            "last_error_code": "",
            "updated_at": now_str,
        }
        cfg["accounts"].append(entry)
    else:
        existing_entry["enabled"] = bool(enabled)
        existing_entry["email"] = str(clean_state.get("email") or "")
        existing_entry["gaia_id"] = str(clean_state.get("gaia_id") or "")
        existing_entry["logged_in"] = logged_in
        existing_entry["tier_badge"] = badge
        existing_entry["cookie_source_mode"] = source_mode
        existing_entry["updated_at"] = now_str
        if reset_health:
            existing_entry["cooldown_until"] = 0.0
            existing_entry["fail_count"] = 0
            existing_entry["last_error_code"] = ""
        entry = existing_entry

    has_valid_active = bool(
        cfg["active"] and any(a["name"] == cfg["active"] for a in cfg["accounts"])
    )
    if make_active or (not has_valid_active and enabled) or len(cfg["accounts"]) == 1:
        cfg["active"] = clean_name

    saved_cfg = _write_registry_unlocked(root, cfg)
    is_now_active = saved_cfg["active"] == clean_name
    if sync_root and is_now_active:
        _write_root_files(root, cookie_str=norm_cookie, state=clean_state, write_env=True)

    return AccountSlot(
        name=clean_name,
        is_legacy_root=False,
        account_dir=acct_dir,
        cookie_file=cookie_file,
        state_file=state_file,
        cdp_profile_dir=cdp_dir,
        cookie_str=norm_cookie,
        state=clean_state,
        enabled=bool(entry["enabled"]),
        is_active=is_now_active,
        cooldown_until=float(entry["cooldown_until"]),
        fail_count=int(entry["fail_count"]),
        last_error_code=str(entry["last_error_code"]),
    )


def upsert_account_slot(
    name: str,
    cookie_str: str,
    state: dict[str, Any],
    *,
    make_active: bool = False,
    enabled: bool = True,
    base_dir: Path | None = None,
) -> AccountSlot:
    """创建或更新账号槽位；当池尚为空且根已有不同身份的已登录会话时，自动先无损纳管原根账号。"""
    clean_name = validate_account_name(name)
    norm_cookie = _normalize_cookie_text(cookie_str)
    clean_state = _clean_state_for_disk(state)

    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        if not cfg["accounts"] and not _is_same_identity_as_root(
            root, clean_name, norm_cookie, clean_state
        ):
            adopt_root_account_if_needed(root)
            cfg = _read_registry_unlocked(root)
            if any(a["name"].lower() == clean_name.lower() and a["name"] != clean_name for a in cfg["accounts"]):
                clean_name = derive_account_name_from_state(
                    clean_state,
                    fallback=clean_name,
                    existing_names=[a["name"] for a in cfg["accounts"]],
                    base_dir=root,
                )

        return _upsert_slot_unlocked(
            root,
            cfg,
            name=clean_name,
            cookie_str=cookie_str,
            state=clean_state,
            make_active=make_active,
            enabled=enabled,
            sync_root=True,
        )


def set_active_account(name: str, *, base_dir: Path | None = None) -> AccountSlot:
    """显式切换当前活跃账号并将该槽位镜像同步至根文件。"""
    clean_name = validate_account_name(name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        target = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if target is None:
            raise KeyError(f"Account {clean_name!r} is not registered in account pool.")
        cfg["active"] = clean_name
        saved_cfg = _write_registry_unlocked(root, cfg)
        slot = _build_slot_from_entry(root, target, active_name=saved_cfg["active"])
        _write_root_files(root, cookie_str=slot.cookie_str, state=slot.state, write_env=True)
        return slot


def set_account_enabled(
    name: str,
    enabled: bool,
    *,
    base_dir: Path | None = None,
) -> None:
    """启用或停用指定槽位。"""
    clean_name = validate_account_name(name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        target = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if target is None:
            raise KeyError(f"Account {clean_name!r} is not registered in account pool.")
        target["enabled"] = bool(enabled)
        target["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_registry_unlocked(root, cfg)


def remove_account(name: str, *, base_dir: Path | None = None) -> dict[str, Any]:
    """安全移除槽位目录与注册表项；若移除当前 `active`，自动晋升剩余首个可用槽位并同步根文件。"""
    clean_name = validate_account_name(name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        idx = next((i for i, a in enumerate(cfg["accounts"]) if a["name"] == clean_name), -1)
        if idx < 0:
            raise KeyError(f"Account {clean_name!r} is not registered in account pool.")

        was_active = cfg["active"] == clean_name
        cfg["accounts"].pop(idx)

        acct_dir = get_account_dir(clean_name, root)
        if acct_dir.exists():
            shutil.rmtree(acct_dir)

        new_active = cfg["active"]
        if was_active:
            promoted = next((a["name"] for a in cfg["accounts"] if a.get("enabled", True)), "")
            if not promoted and cfg["accounts"]:
                promoted = cfg["accounts"][0]["name"]
            cfg["active"] = promoted
            new_active = promoted

        _write_registry_unlocked(root, cfg)

        if was_active and new_active:
            sync_active_slot_to_root(new_active, base_dir=root)

        return {
            "removed": clean_name,
            "was_active": was_active,
            "active": new_active,
            "remaining": len(cfg["accounts"]),
        }


def list_accounts(base_dir: Path | None = None) -> list[dict[str, Any]]:
    """列出池中所有已注册槽位及其健康、模型列表与冷却状态。"""
    root = _resolve_base_dir(base_dir)
    cfg = load_pool_config(root)
    active_name = str(cfg.get("active") or "")
    now = time.time()
    out: list[dict[str, Any]] = []

    for entry in cfg.get("accounts") or []:
        slot = _build_slot_from_entry(root, entry, active_name=active_name)
        st = slot.state
        avail = st.get("available_models")
        titles: list[str] = []
        if isinstance(avail, list):
            for rec in avail:
                if not isinstance(rec, dict):
                    continue
                disp = ga.model_display_name_from_record(rec)
                if disp and disp not in titles:
                    titles.append(disp)
        badge = account_tier_badge(st) or str(entry.get("tier_badge") or "")
        source_mode = _extract_cookie_source_mode(st) or str(entry.get("cookie_source_mode") or "")
        rem = max(0.0, slot.cooldown_until - now)
        out.append({
            "name": slot.name,
            "active": slot.is_active,
            "enabled": slot.enabled,
            "logged_in": bool(st.get("logged_in", entry.get("logged_in", False))),
            "email": str(st.get("email") or entry.get("email") or ""),
            "gaia_id": str(st.get("gaia_id") or entry.get("gaia_id") or ""),
            "models_count": len(titles),
            "model_titles": titles,
            "tier_badge": badge,
            "cooldown_remaining_sec": round(rem, 3) if rem > 0 else 0.0,
            "fail_count": slot.fail_count,
            "last_error_code": slot.last_error_code,
            "cookie_source_mode": source_mode,
        })
    return out


def save_slot_runtime_state(
    slot: AccountSlot,
    state: dict[str, Any],
    *,
    cookie_str: str | None = None,
    persist_conversation: bool = False,
    base_dir: Path | None = None,
) -> None:
    """将单轮请求后的运行时状态（如刷新的 `graphql_xsrf` 或未 Failover 时的 `last_conversation`）安全写回槽位。"""
    root = _resolve_base_dir(base_dir) if base_dir is not None else (
        slot.account_dir.resolve() if slot.is_legacy_root else slot.account_dir.parent.parent.resolve()
    )
    incoming = _clean_state_for_disk(state)
    norm_cookie = _normalize_cookie_text(cookie_str) if cookie_str is not None else None

    if slot.is_legacy_root:
        disk_prev = _read_state_file(slot.state_file)
        merged = dict(disk_prev)
        merged.update(incoming)
        if not persist_conversation:
            if "last_conversation" in disk_prev:
                merged["last_conversation"] = disk_prev["last_conversation"]
            else:
                merged.pop("last_conversation", None)
        elif "last_conversation" not in incoming:
            merged.pop("last_conversation", None)
        _write_root_files(
            root,
            cookie_str=norm_cookie if norm_cookie else None,
            state=merged,
            write_env=False,
        )
        return

    clean_name = validate_account_name(slot.name)
    with _pool_flock(root):
        cfg = _read_registry_unlocked(root)
        entry = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if entry is None:
            return

        acct_dir = get_account_dir(clean_name, root)
        state_file = acct_dir / "session_state.json"
        cookie_file = acct_dir / "cookie.txt"

        disk_prev = _read_state_file(state_file)
        merged = dict(disk_prev)
        merged.update(incoming)
        if not persist_conversation:
            if "last_conversation" in disk_prev:
                merged["last_conversation"] = disk_prev["last_conversation"]
            else:
                merged.pop("last_conversation", None)
        elif "last_conversation" not in incoming:
            merged.pop("last_conversation", None)

        _atomic_write_secret(
            state_file,
            json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
        )
        if norm_cookie:
            _atomic_write_secret(cookie_file, norm_cookie + "\n")

        new_email = str(merged.get("email") or "")
        new_gaia = str(merged.get("gaia_id") or "")
        new_logged_in = bool(merged.get("logged_in"))
        new_badge = account_tier_badge(merged)
        new_source = _extract_cookie_source_mode(merged)
        meta_changed = (
            entry.get("email") != new_email
            or entry.get("gaia_id") != new_gaia
            or bool(entry.get("logged_in")) != new_logged_in
            or entry.get("tier_badge") != new_badge
            or entry.get("cookie_source_mode") != new_source
        )
        if meta_changed:
            entry["email"] = new_email
            entry["gaia_id"] = new_gaia
            entry["logged_in"] = new_logged_in
            entry["tier_badge"] = new_badge
            entry["cookie_source_mode"] = new_source
            entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _write_registry_unlocked(root, cfg)

        if cfg["active"] == clean_name:
            _write_root_files(
                root,
                cookie_str=norm_cookie if norm_cookie else None,
                state=merged,
                write_env=False,
            )


# ---------------------------------------------------------------------------
# 跨进程持久化冷却状态机与 Failover 错误分类器
# ---------------------------------------------------------------------------


def _compute_failure_cooldown_seconds(reason_code: str, prev_fail_count: int) -> float:
    code = str(reason_code or "").strip().upper()
    if code in _RATE_LIMIT_ERROR_CODES:
        exp = min(max(0, int(prev_fail_count)), 4)
        return min(900.0, 60.0 * (2 ** exp))
    if code in _AUTH_ERROR_CODES:
        return 300.0
    if code in _SERVER_ERROR_CODES:
        return 25.0
    return 25.0


def record_account_failure(
    name: str,
    reason_code: str,
    *,
    cooldown_seconds: float | None = None,
    base_dir: Path | None = None,
) -> float:
    """记录账号请求失败并计算指数退避/分类冷却时间，持久化写入 `accounts.json`。

    对单账号无池模式 (`is_legacy_root`) 安全 no-op 并返回 `0.0`。
    """
    raw_name = str(name or "").strip()
    if not raw_name:
        return 0.0
    if not has_pool_accounts(base_dir):
        return 0.0
    try:
        clean_name = validate_account_name(raw_name)
    except ValueError:
        return 0.0

    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        entry = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if entry is None:
            return 0.0

        prev_fails = max(0, int(entry.get("fail_count") or 0))
        if cooldown_seconds is not None:
            dur = max(0.0, float(cooldown_seconds))
            next_until = time.time() + dur
        else:
            dur = _compute_failure_cooldown_seconds(reason_code, prev_fails)
            next_until = max(float(entry.get("cooldown_until") or 0.0), time.time() + dur)

        entry["fail_count"] = prev_fails + 1
        entry["cooldown_until"] = next_until
        entry["last_error_code"] = str(reason_code or "").strip()
        entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_registry_unlocked(root, cfg)
        return dur


def record_account_success(name: str, *, base_dir: Path | None = None) -> None:
    """请求成功时清零历史失败计数与冷却；常态健康请求走热缓存短路，零磁盘写放大。"""
    raw_name = str(name or "").strip()
    if not raw_name:
        return
    cfg_fast = load_pool_config(base_dir)
    if not cfg_fast.get("accounts"):
        return
    fast_entry = next((a for a in cfg_fast["accounts"] if a["name"] == raw_name), None)
    if fast_entry is None:
        return
    if (
        int(fast_entry.get("fail_count") or 0) == 0
        and float(fast_entry.get("cooldown_until") or 0.0) <= 0.0
        and not str(fast_entry.get("last_error_code") or "")
    ):
        return

    clean_name = validate_account_name(raw_name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        entry = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if entry is None:
            return
        if (
            int(entry.get("fail_count") or 0) > 0
            or float(entry.get("cooldown_until") or 0.0) > 0.0
            or bool(entry.get("last_error_code"))
        ):
            entry["fail_count"] = 0
            entry["cooldown_until"] = 0.0
            entry["last_error_code"] = ""
            entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _write_registry_unlocked(root, cfg)


def clear_account_cooldown(name: str, *, base_dir: Path | None = None) -> None:
    """手动清除指定账号的冷却状态与错误计数。"""
    clean_name = validate_account_name(name)
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        entry = next((a for a in cfg["accounts"] if a["name"] == clean_name), None)
        if entry is None:
            raise KeyError(f"Account {clean_name!r} is not registered in account pool.")
        entry["fail_count"] = 0
        entry["cooldown_until"] = 0.0
        entry["last_error_code"] = ""
        entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_registry_unlocked(root, cfg)


def clear_all_account_cooldowns(base_dir: Path | None = None) -> int:
    """清除池中全部账号的冷却状态，返回本次被重置的账号数。"""
    if not has_pool_accounts(base_dir):
        return 0
    with _pool_flock(base_dir) as root:
        cfg = _read_registry_unlocked(root)
        cleared = 0
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        for entry in cfg["accounts"]:
            if (
                int(entry.get("fail_count") or 0) > 0
                or float(entry.get("cooldown_until") or 0.0) > 0.0
                or bool(entry.get("last_error_code"))
            ):
                entry["fail_count"] = 0
                entry["cooldown_until"] = 0.0
                entry["last_error_code"] = ""
                entry["updated_at"] = now_str
                cleared += 1
        if cleared > 0:
            _write_registry_unlocked(root, cfg)
        return cleared


def classify_failover_error(
    *,
    result: dict[str, Any] | None = None,
    scotty_status: int | None = None,
) -> tuple[bool, str]:
    """精确判定上游响应或媒体上传状态是否应触发跨账号 Failover。"""
    if scotty_status is not None:
        code_int = int(scotty_status)
        if code_int in _SCOTTY_FAILOVER_STATUSES:
            return True, str(code_int)

    if not isinstance(result, dict):
        return False, ""

    if bool(result.get("cancelled")):
        return False, ""

    summary = result.get("summary")
    errors = summary.get("errors") if isinstance(summary, dict) else None
    if isinstance(errors, list):
        for err in errors:
            err_dict = err if isinstance(err, dict) else {"code": str(err)}
            code_raw = ga.format_error_code(err_dict).strip()
            code_upper = code_raw.upper()
            if (
                code_upper in _RATE_LIMIT_ERROR_CODES
                or code_upper in _AUTH_ERROR_CODES
                or code_upper in _SERVER_ERROR_CODES
            ):
                return True, code_upper

    http_status = str(result.get("http_status") or "").strip()
    if http_status in _HTTP_FAILOVER_STATUSES:
        return True, http_status

    if bool(result.get("timed_out")):
        return True, "504"

    return False, ""


# ---------------------------------------------------------------------------
# 模型能力过滤、档位评分、池模型聚合与智能候选槽位选择
# ---------------------------------------------------------------------------


def _strip_all_model_prefixes(raw_model: str) -> str:
    m = urllib.parse.unquote((raw_model or "").strip()).strip("/")
    if "/models/" in m:
        m = m.rsplit("/models/", 1)[1]
    for pfx in _MODEL_PREFIXES:
        if m.lower().startswith(pfx):
            m = m[len(pfx) :]
            break
    return m.strip()


def _strip_effort_suffix(low_model: str) -> str:
    if low_model in ("deep-think", "gemini-deep-think", "gemini-4-deep-think"):
        return low_model
    for suf in _EFFORT_SUFFIXES:
        if low_model.endswith(suf) and len(low_model) > len(suf):
            stem = low_model[: len(low_model) - len(suf)].strip("-")
            if stem and stem != "gemini":
                return stem
    return low_model


def _infer_record_category(rec: dict[str, Any]) -> str:
    cat = str(rec.get("mode_category") or "").strip()
    if cat and cat != "MODE_CATEGORY_UNSPECIFIED":
        return cat
    text = f"{rec.get('title', '')} {rec.get('description', '')}".lower()
    tokens = set(re.split(r"[^a-z0-9]+", text))
    if "carbon" in tokens or "ultra" in tokens:
        return "MODE_CATEGORY_ULTRA"
    if "neon" in tokens or "pro" in tokens:
        return "MODE_CATEGORY_PRO"
    if "thinking" in tokens:
        return "MODE_CATEGORY_THINKING"
    if "hydrogen" in tokens or "helium" in tokens or "fast" in tokens or "flash" in tokens:
        return "MODE_CATEGORY_FAST"
    if "auto" in tokens:
        return "MODE_CATEGORY_AUTO"
    return ""


def _collect_owned_model_capabilities(
    avail: list[dict[str, Any]],
) -> tuple[set[str], set[str], set[str]]:
    owned_ids: set[str] = set()
    owned_cats: set[str] = set()
    owned_slugs: set[str] = set()

    for rec in avail:
        mid = str(rec.get("id") or "").strip().lower()
        if mid:
            owned_ids.add(mid)
        cat = _infer_record_category(rec)
        if cat:
            owned_cats.add(cat)
        for field in (rec.get("title"), rec.get("description"), ga.model_display_name_from_record(rec)):
            raw_s = str(field or "").strip().lower()
            if not raw_s:
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", raw_s).strip("-")
            if slug:
                owned_slugs.add(slug)
                if not slug.startswith("gemini-"):
                    owned_slugs.add(f"gemini-{slug}")
        for alias in ga.model_short_aliases(rec):
            al = alias.strip().lower()
            if al:
                owned_slugs.add(al)
                if not al.startswith("gemini-"):
                    owned_slugs.add(f"gemini-{al}")
    return owned_ids, owned_cats, owned_slugs


def account_model_tier_rank(state: dict[str, Any]) -> int:
    """评估账号实时订阅模型档位：含 Ultra/Carbon 记 3，含 Pro/Neon 记 2，含 Fast/Hydrogen 记 1，其它记 0。"""
    if not isinstance(state, dict):
        return 0
    avail = [m for m in (state.get("available_models") or []) if isinstance(m, dict)]
    if not avail:
        return 0
    _, owned_cats, _ = _collect_owned_model_capabilities(avail)
    if "MODE_CATEGORY_ULTRA" in owned_cats:
        return 3
    if "MODE_CATEGORY_PRO" in owned_cats:
        return 2
    if owned_cats & {
        "MODE_CATEGORY_THINKING",
        "MODE_CATEGORY_FAST_DYNAMIC_THINKING",
        "MODE_CATEGORY_FLASH_PLUS",
        "MODE_CATEGORY_FAST",
        "MODE_CATEGORY_FLASH_LITE",
    }:
        return 1
    return 0


def account_tier_badge(state: dict[str, Any]) -> str:
    """生成用于列表展示的账号模型档位徽标 (`Ultra` / `Pro` / `Plus` / `Unknown`)。"""
    rank = account_model_tier_rank(state)
    if rank >= 3:
        return "Ultra"
    if rank == 2:
        return "Pro"
    if rank == 1:
        return "Plus"
    avail = state.get("available_models") if isinstance(state, dict) else None
    if isinstance(avail, list) and avail:
        return "Basic"
    return "Unknown"


def _match_external_adaptive_tier_rank(cleaned_model: str) -> int | None:
    for pat, desired_rank in _EXTERNAL_ADAPTIVE_MODEL_PATTERNS:
        if pat.search(cleaned_model):
            return desired_rank
    return None


def _resolve_requested_target_category(base_low: str) -> str | None:
    """将显式请求的模型基名解析为所需 `MODE_CATEGORY_*`；无法识别时返回 `None`。"""
    direct = _EXPLICIT_MODEL_TO_CATEGORY.get(base_low)
    if direct:
        return direct
    if base_low.startswith("gemini-"):
        without_pfx = base_low[len("gemini-") :]
        direct = _EXPLICIT_MODEL_TO_CATEGORY.get(without_pfx)
        if direct:
            return direct

    tokens = [t for t in base_low.split("-") if t]
    token_set = set(tokens)
    if "carbon" in token_set or "ultra" in token_set or "deep-think" in base_low:
        return "MODE_CATEGORY_ULTRA"
    if "neon" in token_set or re.match(r"^(?:gemini-)?(?:\d+(?:\.\d+)?-)?pro(?:$|-)", base_low):
        return "MODE_CATEGORY_PRO"
    if "flash-lite" in base_low:
        return "MODE_CATEGORY_FLASH_LITE"
    if "flash-plus" in base_low:
        return "MODE_CATEGORY_FLASH_PLUS"
    if "fast-dynamic" in base_low:
        return "MODE_CATEGORY_FAST_DYNAMIC_THINKING"
    if "thinking" in token_set:
        return "MODE_CATEGORY_THINKING"
    if "hydrogen" in token_set or "helium" in token_set or "flash" in token_set or "fast" in token_set:
        return "MODE_CATEGORY_FAST"

    # 调用 agx_cli.resolve_model_spec 并传入空字典 `{}`（阻断单账号静默降级逻辑）
    try:
        cat_enum, _, _ = ga.resolve_model_spec(base_low, "", {})
        if cat_enum:
            return cat_enum
    except ValueError:
        pass
    return None


def account_supports_model(
    state: dict[str, Any],
    requested_model: str | None,
    mode_id: str | None = None,
) -> bool:
    """严格判定账号 `state` 是否支持 `requested_model` / `mode_id`。

    - 当 `available_models` 为空（冷启动尚未同步）时返回 `True`；
    - 当显式指定 `mode_id` 时，严格要求 `available_models` 存在匹配的 `id`；
    - 当显式指定 `gemini-4-neon*` / `pro` / `gemini-4-carbon*` / `ultra` 等具体模型时，
      严格核验该账号真实拥有对应 `mode_category` 或模型记录，未命中一律返回 `False`；
    - 对 `auto` 及 `claude-*` / `gpt-*` 等跨协议自适应别名返回 `True`（由候选排序器优先高档位账号）。
    """
    st = state if isinstance(state, dict) else {}
    avail = [m for m in (st.get("available_models") or []) if isinstance(m, dict)]
    if not avail:
        return True

    owned_ids, owned_cats, owned_slugs = _collect_owned_model_capabilities(avail)

    clean_mode_id = str(mode_id or "").strip().lower()
    if clean_mode_id and clean_mode_id not in ("auto", "none", "clear"):
        return clean_mode_id in owned_ids

    cleaned = _strip_all_model_prefixes(str(requested_model or ""))
    low = re.sub(r"[\s_]+", "-", cleaned.lower()).strip("-")
    if low in _AUTO_MODEL_NAMES:
        return True

    if _match_external_adaptive_tier_rank(cleaned) is not None:
        return True

    base_low = _strip_effort_suffix(low)
    if base_low in _AUTO_MODEL_NAMES:
        return True

    # 显式 16 位十六进制 modeId
    if re.fullmatch(r"[0-9a-f]{16}", base_low):
        return base_low in owned_ids

    # 精确匹配账号已同步的 id 或模型标题/别名 slug
    if low in owned_ids or base_low in owned_ids:
        return True
    if low in owned_slugs or base_low in owned_slugs:
        return True

    target_cat = _resolve_requested_target_category(base_low)
    if target_cat == "MODE_CATEGORY_AUTO":
        return True
    if target_cat and target_cat != "MODE_CATEGORY_UNSPECIFIED":
        return target_cat in owned_cats

    return False


def merge_pool_available_models(base_dir: Path | None = None) -> list[dict[str, str]]:
    """聚合池内所有启用且已登录账号的 `available_models`，按高档位顺序去重输出。"""
    root = _resolve_base_dir(base_dir)
    cfg = load_pool_config(root)
    accounts = cfg.get("accounts") or []

    states_to_merge: list[dict[str, Any]] = []
    if not accounts:
        legacy = load_legacy_root_slot(root)
        if legacy.state.get("logged_in") or legacy.state.get("available_models"):
            states_to_merge.append(legacy.state)
    else:
        active_name = str(cfg.get("active") or "")
        enabled_slots = [
            _build_slot_from_entry(root, entry, active_name=active_name)
            for entry in accounts
            if entry.get("enabled", True)
        ]
        enabled_slots.sort(
            key=lambda s: (
                0 if s.is_active else 1,
                -account_model_tier_rank(s.state),
            )
        )
        for slot in enabled_slots:
            if slot.state.get("logged_in") or (
                slot.state.get("logged_in") is not False and slot.state.get("available_models")
            ):
                states_to_merge.append(slot.state)

    seen_ids: set[str] = set()
    seen_cat_titles: set[tuple[str, str]] = set()
    collected: list[tuple[int, int, dict[str, str]]] = []
    seq = 0

    for st in states_to_merge:
        avail = st.get("available_models")
        if not isinstance(avail, list):
            continue
        for rec in avail:
            if not isinstance(rec, dict):
                continue
            mid = str(rec.get("id") or "").strip()
            title = str(rec.get("title") or "").strip()
            desc = str(rec.get("description") or "").strip()
            cat = _infer_record_category(rec)
            if not mid and not title:
                continue
            if mid and mid.lower() in seen_ids:
                continue
            cat_title_key = (cat, title.lower())
            if (cat or title) and cat_title_key in seen_cat_titles:
                continue
            if mid:
                seen_ids.add(mid.lower())
            if cat or title:
                seen_cat_titles.add(cat_title_key)
            order_rank = _CATEGORY_ORDER_RANK.get(cat, 99)
            collected.append((
                order_rank,
                seq,
                {
                    "id": mid,
                    "title": title,
                    "description": desc,
                    "mode_category": cat,
                },
            ))
            seq += 1

    collected.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in collected]


def build_merged_pool_state(
    base_state: dict[str, Any] | None = None,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """在 `base_state` 基础上注入全池聚合后的 `available_models`，供网关 `/v1/models` 使用。"""
    st = _clean_state_for_disk(base_state) if isinstance(base_state, dict) else {}
    merged_models = merge_pool_available_models(base_dir)
    if merged_models:
        st["available_models"] = merged_models
        st["logged_in"] = True
    return st


def describe_unsatisfied_model_accounts(
    requested_model: str = "",
    mode_id: str = "",
    *,
    base_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """返回池中因缺少目标模型而被过滤的已启用账号诊断明细。"""
    root = _resolve_base_dir(base_dir)
    cfg = load_pool_config(root)
    active_name = str(cfg.get("active") or "")
    unsatisfied: list[dict[str, Any]] = []
    for entry in cfg.get("accounts") or []:
        if not entry.get("enabled", True):
            continue
        slot = _build_slot_from_entry(root, entry, active_name=active_name)
        if not account_supports_model(slot.state, requested_model, mode_id):
            models = [
                ga.model_display_name_from_record(m)
                for m in (slot.state.get("available_models") or [])
                if isinstance(m, dict) and ga.model_display_name_from_record(m)
            ]
            unsatisfied.append({
                "name": slot.name,
                "tier_badge": account_tier_badge(slot.state),
                "available_models": models,
            })
    return unsatisfied


def select_candidate_slots(
    *,
    requested_model: str = "",
    mode_id: str = "",
    preferred_account: str = "",
    include_cooling_fallback: bool = True,
    base_dir: Path | None = None,
) -> list[AccountSlot]:
    """按模型能力、活跃度、冷却状态与健康评分筛选并排序候选 `AccountSlot` 列表。

    排序规则：
    0. 若池为空：无 `preferred_account`（或为 `'default'`）时透明返回单个 `is_legacy_root=True` 根槽位；
    1. 当前未冷却的 `active` 账号（当其支持目标模型时）；
    2. 其它未冷却且支持目标模型的账号（按 `fail_count` 升序、`tier_rank` 降序、注册顺序）；
       对于 `claude-opus*` 等跨协议高阶自适应别名，若池内有更高档位的未冷却账号则优先高档位；
    3. 若支持目标模型的账号全部处于冷却中且 `include_cooling_fallback=True`，返回 `cooldown_until`
       最早到期的 1 个账号作为兜底。
    """
    root = _resolve_base_dir(base_dir)
    cfg = load_pool_config(root)
    accounts = cfg.get("accounts") or []
    pref = str(preferred_account or "").strip()

    if not accounts:
        if pref and pref != "default":
            return []
        return [load_legacy_root_slot(root)]

    active_name = str(cfg.get("active") or "")
    now = time.time()

    if pref:
        try:
            clean_pref = validate_account_name(pref)
        except ValueError:
            return []
        entry = next(
            (a for a in accounts if a["name"] == clean_pref and a.get("enabled", True)),
            None,
        )
        if entry is None:
            return []
        slot = _build_slot_from_entry(root, entry, active_name=active_name)
        if (requested_model or mode_id) and not account_supports_model(
            slot.state, requested_model, mode_id
        ):
            return []
        if slot.is_cooling(now) and not include_cooling_fallback:
            return []
        return [slot]

    enabled_indexed: list[tuple[int, AccountSlot]] = []
    for idx, entry in enumerate(accounts):
        if not entry.get("enabled", True):
            continue
        enabled_indexed.append((idx, _build_slot_from_entry(root, entry, active_name=active_name)))

    if not enabled_indexed:
        return []

    all_unsynced = all(
        not (slot.state.get("available_models"))
        for _, slot in enabled_indexed
    )
    if all_unsynced or (not requested_model.strip() and not mode_id.strip()):
        capable = enabled_indexed
    else:
        capable = [
            (idx, slot)
            for idx, slot in enabled_indexed
            if account_supports_model(slot.state, requested_model, mode_id)
        ]

    if not capable:
        return []

    cleaned_model = _strip_all_model_prefixes(requested_model)
    adaptive_desired_rank = _match_external_adaptive_tier_rank(cleaned_model)
    explicit_non_auto = bool(
        (mode_id and mode_id.strip().lower() not in ("auto", "none", "clear"))
        or (
            cleaned_model
            and re.sub(r"[\s_]+", "-", cleaned_model.lower()).strip("-") not in _AUTO_MODEL_NAMES
            and adaptive_desired_rank is None
        )
    )

    healthy: list[tuple[int, AccountSlot]] = []
    cooling: list[tuple[int, AccountSlot]] = []
    for idx, slot in capable:
        if slot.is_cooling(now):
            cooling.append((idx, slot))
        else:
            healthy.append((idx, slot))

    if healthy:
        max_healthy_rank = max(account_model_tier_rank(s.state) for _, s in healthy)
        eff_target_rank = (
            min(adaptive_desired_rank, max_healthy_rank)
            if adaptive_desired_rank is not None
            else 0
        )
        any_synced_healthy = any(bool(s.state.get("available_models")) for _, s in healthy)

        def _healthy_sort_key(item: tuple[int, AccountSlot]) -> tuple[int, int, int, int, int, int]:
            reg_idx, s = item
            rank = account_model_tier_rank(s.state)
            not_logged = 1 if s.state.get("logged_in") is False else 0
            # 当请求显式非 auto 模型且存在已同步验证过的健康账号时，已同步账号优先于冷启动未同步账号
            unsynced_penalty = (
                1
                if (explicit_non_auto and any_synced_healthy and not s.state.get("available_models"))
                else 0
            )
            under_adaptive_tier = 1 if (eff_target_rank > 0 and rank < eff_target_rank) else 0
            not_active = 0 if s.is_active else 1
            return (
                not_logged,
                unsynced_penalty,
                under_adaptive_tier,
                not_active,
                s.fail_count,
                -rank,
                reg_idx,
            )

        healthy.sort(key=_healthy_sort_key)
        return [slot for _, slot in healthy]

    if not include_cooling_fallback or not cooling:
        return []

    cooling.sort(
        key=lambda item: (
            item[1].cooldown_until,
            item[1].fail_count,
            0 if item[1].is_active else 1,
            -account_model_tier_rank(item[1].state),
            item[0],
        )
    )
    return [cooling[0][1]]
