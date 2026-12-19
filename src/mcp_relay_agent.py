#!/usr/bin/env python3
"""agx 轻量 Subagent 极省配额转发插件、下拉直选模型菜单 (`/gemini-web*`) 与 `/agents` 安装器。

核心设计：
1. **极省主会话配额的 Subagent 隔离转发架构**：
   - 宿主主会话不再自己在几十万 Token 的大上下文里加载 MCP Schema 或多轮轮询 `agx_task_status`。
   - 转发与长轮询全部下沉到 `model: flash_lite`（Claude Code 为 `haiku`）的独立轻量 Subagent（`gemini-web`）~2K 极小上下文中执行；
   - 首轮调用 `invoke_subagent(TypeName="gemini-web", Model="flash_lite", ...)`，子代理将自身 `subagent_id` 写入 `mcp_relays/<session_key>.json`；
   - 后续轮次 `PreInvocation` 钩子自动把已绑定的 `subagent_id` 注入提示，主会话仅需 1 次 `send_message` 唤醒同一 `idle` 子代理即可接续同一条 Gemini 网页版 `c_xxx` 会话上下文。
2. **账号自适应下拉模型直选**：
   - 自动根据当前登录账号 `otAQ7b` 实时拥有的 `available_models` 生成 `/` 下拉菜单项（如 `/gemini-web` 交互单选框、`/gemini-web-carbon`、`/gemini-web-neon`、`/gemini-web-hydrogen`、`/gemini-web-helium` 或账号实际拥有的 `2.5 Pro` 等模型，以及 `/gemini-web-off`），非 Ultra 账号绝不展示无法访问的冗余档位。

依赖要求：仅使用 Python 3 标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import agx_cli as ga
import i18n
import model_bridge as mb

PLUGIN_NAME = "agx-relay"
PLUGIN_VERSION = "1.3.0"

_PLUGIN_LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <defs>
    <linearGradient id="agxG" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#4F8CFF"/>
      <stop offset="100%" stop-color="#8B5CF6"/>
    </linearGradient>
  </defs>
  <rect x="4" y="4" width="56" height="56" rx="14" fill="#0F172A"/>
  <path d="M32 12 L37.5 26.5 L52 32 L37.5 37.5 L32 52 L26.5 37.5 L12 32 L26.5 26.5 Z" fill="url(#agxG)"/>
  <circle cx="32" cy="32" r="4.5" fill="#F8FAFC"/>
</svg>
"""

_MCP_ENTRY_SCRIPT = """#!/usr/bin/env python3
\"\"\"Cross-environment launcher for `agx mcp-serve` (works in GUI apps and Windows).\"\"\"

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _find_agx() -> str:
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "agx",
        Path("/opt/homebrew/bin/agx"),
        Path("/usr/local/bin/agx"),
    ]
    for cand in candidates:
        if cand.is_file() and (sys.platform == "win32" or os.access(str(cand), os.X_OK)):
            return str(cand)
    found = shutil.which("agx")
    if found:
        return found
    sys.stderr.write("agx-relay: `agx` executable not found. Run `./install.sh` or `.\\\\install.ps1` in the agx repo first.\\n")
    raise SystemExit(1)


if __name__ == "__main__":
    exe = _find_agx()
    if sys.platform == "win32":
        if exe.lower().endswith((".cmd", ".bat")):
            rc = subprocess.call([exe, "mcp-serve", *sys.argv[1:]], shell=True)
        else:
            rc = subprocess.call([sys.executable, "-B", exe, "mcp-serve", *sys.argv[1:]])
        raise SystemExit(rc)
    os.execv(exe, [exe, "mcp-serve", *sys.argv[1:]])
"""

_PRE_INVOCATION_SCRIPT = """#!/usr/bin/env python3
\"\"\"O(1) PreInvocation hook for quota-saving Subagent forwarding to Gemini Web.\"\"\"

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
_SLASH_PREFIXES = ("/gemini-web", "/gemini-mcp")
_SWARM_WORD_RE = re.compile(r"(?:^|[^a-zA-Z])swarm(?:[^a-zA-Z]|$)", re.IGNORECASE)
_ORCH_RE = re.compile(r"orkestrat|orchestrat", re.IGNORECASE)
_HOST_CTX_RE = re.compile(r"(?:^|[^a-zA-Z])(?:host|gemini|web|worker|agen|agent)(?:[^a-zA-Z]|$)", re.IGNORECASE)


def _wants_swarm(text: str) -> bool:
    t = str(text or "")
    return bool(_SWARM_WORD_RE.search(t)) or (bool(_ORCH_RE.search(t)) and bool(_HOST_CTX_RE.search(t)))


def _normalize_key(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if _SAFE_KEY_RE.fullmatch(s):
        return s.lower()
    return "s_" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:32]


def _relays_dir() -> Path:
    agx_home = os.environ.get("AGX_HOME", "").strip()
    if agx_home:
        return Path(agx_home).expanduser() / "mcp_relays"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "agx" / "mcp_relays"


def main() -> int:
    raw_in = sys.stdin.read()
    if not raw_in.strip():
        sys.stdout.write("{}\\n")
        return 0
    try:
        payload = json.loads(raw_in)
    except json.JSONDecodeError:
        sys.stdout.write("{}\\n")
        return 0
    if not isinstance(payload, dict):
        sys.stdout.write("{}\\n")
        return 0

    is_claude_hook = bool(
        payload.get("hook_event_name") == "UserPromptSubmit"
        or ("session_id" in payload and "conversationId" not in payload)
    )

    if not is_claude_hook:
        inv_num = payload.get("invocationNum")
        if inv_num is not None:
            try:
                if int(inv_num) != 0:
                    sys.stdout.write("{}\\n")
                    return 0
            except (TypeError, ValueError):
                sys.stdout.write("{}\\n")
                return 0

        conv_id = str(payload.get("conversationId") or "").strip()
        root_id = str(payload.get("rootConversationId") or "").strip()
        parent_id = str(payload.get("parentConversationId") or "").strip()
        if parent_id or (root_id and conv_id and root_id != conv_id):
            sys.stdout.write("{}\\n")
            return 0
        last_input = str(payload.get("lastUserInput") or "").strip()
    else:
        conv_id = str(payload.get("session_id") or "").strip()
        last_input = str(payload.get("prompt") or "").strip()

    safe_key = _normalize_key(conv_id)
    if not safe_key or not last_input:
        sys.stdout.write("{}\\n")
        return 0

    low_in = last_input.lower()
    is_slash_cmd = any(low_in == p or low_in.startswith(p + " ") or low_in.startswith(p + "-") for p in _SLASH_PREFIXES)
    relay_file = _relays_dir() / f"{safe_key}.json"
    relay_doc = {}
    if relay_file.is_file():
        try:
            loaded = json.loads(relay_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                relay_doc = loaded
        except (OSError, json.JSONDecodeError):
            pass

    relay_active = bool(relay_doc.get("relay_enabled"))
    swarm_intent = _wants_swarm(last_input)
    if not relay_active and not is_slash_cmd and not swarm_intent:
        sys.stdout.write("{}\\n")
        return 0

    if is_slash_cmd:
        sub_id = str(relay_doc.get("subagent_id") or "")
        msg = (
            f"[Gemini Web Selector Context] host_session_key={safe_key!r} | "
            f"relay_enabled={relay_active} | active_model={relay_doc.get('model_display') or relay_doc.get('model') or 'auto-best'} | "
            f"effort={relay_doc.get('effort') or 'auto-best'} | remote_conv={relay_doc.get('conversation_id') or 'new'} | "
            f"subagent_id={sub_id!r}. "
            f"Use `session_key={safe_key!r}` when calling `agx_mcp_model` (for quick model/on/off toggle) or delegating to `gemini-web` subagent."
        )
    elif not relay_active:
        cur_mode = str(relay_doc.get("swarm_orchestrator") or "gemini_web")
        msg = (
            f"[Gemini Web Swarm Mode] host_session_key={safe_key!r} | relay_enabled=False | current_orchestrator={cur_mode}. "
            "User requested a Gemini Web swarm in natural language — NO slash command is needed; act immediately in this turn and never tell the user to run /gemini-web or switch mode manually. "
            "Workers run on Gemini Web regardless of relay_enabled. Parse the orchestrator from the user's words and call agx_swarm_mode yourself if switching: "
            f"(1) host/local/laptop/sini as orchestrator -> call `agx_swarm_mode(session_key={safe_key!r}, mode='host')`, then plan slices and call `agx_swarm(action='add', session_key={safe_key!r}, name=..., brief=..., tasks=[...])`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait` to summon/coordinate/monitor workers, then verify the final disk/runtime result. "
            f"(2) Gemini Web as orchestrator -> call `agx_swarm_mode(session_key={safe_key!r}, mode='gemini_web')`, then `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key={safe_key!r}, wait_seconds=35)` and poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal, then verify the report on disk/runtime. "
            "If the user did not name an orchestrator, keep current_orchestrator above; if they named it, override it. Always pass the real session_key."
        )
    elif is_claude_hook:
        mdl = str(relay_doc.get("model") or "auto-best")
        mdl_disp = str(relay_doc.get("model_display") or mdl)
        eff = str(relay_doc.get("effort") or "auto-best")
        r_conv = str(relay_doc.get("conversation_id") or "new")
        msg = (
            f"[Gemini Web Subagent Relay ACTIVE | session_key={safe_key} | web_model={mdl_disp} | effort={eff} | remote_conv={r_conv}] "
            "GEMINI WEB-FIRST ROUTING (conserve host quota): "
            "A) GEMINI WEB RELAY PATH (DEFAULT): route ALL substantive user requests (Q&A, explanations, advice, code/UI/content edits, file/command/MCP tasks, analysis, audit, architecture, refactoring, builds, debugging, research) to Gemini Web; when in doubt or ambiguous, forward to Gemini Web. "
            "1) Do NOT call `agx_relay_chat` or poll `agx_task_status` directly in the primary conversation. "
            f"2) Gather only minimal local file/diff context if needed, then delegate to Haiku subagent `gemini-web` passing `host_session_key={safe_key}` and the user's message. "
            f"3) Orchestrator Verification & Triage: inspect `verified_after_write` / `checks` and verify modified files against disk/runtime; fix minor localized issues on host and re-verify, or escalate complex bugs to Web `4 Neon` (`model='neon', effort='high'`). Output with `✦ Gemini Web · {mdl_disp} ({eff})`. "
            "B) HOST DIRECT EXCEPTION (NARROW): handle directly on host ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management slash commands, or when user explicitly asks to answer on host; end with `✦ Host Direct (fast path)`. "
            "C) SWARM MODE — natural-language swarm requests need NO slash command: when the user mentions swarm/parallel workers (`swarm`, `orkestrator`, etc.), act immediately without asking them to run a command; parse their requested orchestrator yourself (`host`/lokal/laptop/sini -> host orchestrates; `gemini_web` -> Gemini Web orchestrates; unspecified -> keep current mode), call `agx_swarm_mode(session_key=..., mode='gemini_web'|'host')` yourself only when switching, and execute this turn (workers run on Gemini Web even when relay_enabled=false). Two orchestrator options per session (default `gemini_web`): (1) `gemini_web` — host is thin: forward via `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=..., wait_seconds=35)`, poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal; Gemini Web plans/summons workers (`swarm_coord` add/post/read_board/wait/model/kill/cancel), monitors, verifies, returns report; host then verifies disk/runtime. (2) `host` — host plans and monitors directly via `agx_swarm(action='add', ...)`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`, then verifies; Gemini Web workers only execute."
        )
    else:
        mdl = str(relay_doc.get("model") or "auto-best")
        mdl_disp = str(relay_doc.get("model_display") or mdl)
        eff = str(relay_doc.get("effort") or "auto-best")
        r_conv = str(relay_doc.get("conversation_id") or "new")
        sub_id = str(relay_doc.get("subagent_id") or "").strip()
        reuse_note = (
            f"Existing idle relay subagent_id={sub_id!r}: wake it via `send_message(Recipient={sub_id!r}, Message=...)` "
            "(if that subagent is no longer active, spawn a fresh `invoke_subagent(TypeName='gemini-web', Model='flash_lite', ...)`)."
            if sub_id
            else "No relay subagent spawned yet in this chat: launch `invoke_subagent(TypeName='gemini-web', Model='flash_lite', Role='Gemini Web 转发子代理', Prompt=...)`."
        )
        msg = (
            f"[Gemini Web Subagent Relay ACTIVE | session_key={safe_key} | web_model={mdl_disp} | effort={eff} | remote_conv={r_conv}] "
            "GEMINI WEB-FIRST ROUTING (conserve host quota): "
            "A) GEMINI WEB RELAY PATH (DEFAULT): route ALL substantive user requests (Q&A, explanations, advice, code/UI/content edits, file/command/MCP tasks, analysis, codebase audit, architecture, refactoring, builds, debugging, research) to Gemini Web; when in doubt or ambiguous, forward to Gemini Web. "
            "1) Do NOT call `agx_relay_chat` or poll `agx_task_status` directly in the primary agent (polling in main context wastes primary quota). "
            f"2) Gather only minimal local file/diff context if needed, then delegate to `flash_lite` subagent (`gemini-web`) passing `host_session_key={safe_key}` and the user's message. {reuse_note} "
            "3) Wait for the subagent's single reply (do not poll) and run Orchestrator Verification & Triage on disk/runtime before reporting done: check `verified_after_write=True` / `checks`, inspect `git status`, and run syntax/test/HTTP checks on modified files; fix minor/localized bugs on host and re-verify, or escalate complex logic/multi-file bugs to Web `4 Neon` (`model='neon', effort='high'`) via `gemini-web`. Present the verified answer with `✦ Gemini Web · "
            f"{mdl_disp} ({eff})`. "
            "B) HOST DIRECT EXCEPTION (NARROW): handle directly on host ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or when user explicitly asks to answer on host; finish with `✦ Host Direct (fast path)`. "
            "C) SWARM MODE — natural-language swarm requests need NO slash command: when the user mentions swarm/parallel workers (`swarm`, `orkestrator`, etc.), act immediately without asking them to run a command; parse their requested orchestrator yourself (`host`/lokal/laptop/sini -> host orchestrates; `gemini_web` -> Gemini Web orchestrates; unspecified -> keep current mode), call `agx_swarm_mode(session_key=..., mode='gemini_web'|'host')` yourself only when switching, and execute this turn (workers run on Gemini Web even when relay_enabled=false). Two orchestrator options per session (default `gemini_web`): (1) `gemini_web` — host is thin: forward via `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=..., wait_seconds=35)`, poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal; Gemini Web plans/summons workers (`swarm_coord` add/post/read_board/wait/model/kill/cancel), monitors, verifies, returns report; host then verifies disk/runtime. (2) `host` — host plans and monitors directly via `agx_swarm(action='add', ...)`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`, then verifies; Gemini Web workers only execute."
        )

    if is_claude_hook:
        out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": msg}}
    else:
        out = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _sanitize_single_line(text: str) -> str:
    """剥离一切 CR/LF/Tab 控制符为单行空格，防止远端模型元数据破坏 YAML frontmatter 缩进。"""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _clean_slug(raw: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    s = re.sub(r"^gemini-", "", s)
    return s or "auto"


def _load_effective_relay_state(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """加载用于构造 `/gemini-web*` 下拉菜单的有效账号状态（启用多账号池时自动合并池内全部可用模型）。"""
    if isinstance(state, dict):
        return state
    base_st = ga.load_state()
    try:
        import account_pool as _ap

        if _ap.has_pool_accounts():
            return _ap.build_merged_pool_state(base_st)
    except Exception:  # noqa: BLE001
        pass
    return base_st


def build_account_relay_presets(state: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """按当前账号（或多账号池聚合视图）`available_models` 动态构造下拉菜单与 Subagent 预设列表（离线时回退标准预设）。"""
    st = _load_effective_relay_state(state)
    avail = st.get("available_models") if isinstance(st, dict) else None

    eff_label_by_cat = {
        "MODE_CATEGORY_ULTRA": ("high", "Deep Think High"),
        "MODE_CATEGORY_PRO": ("high", "Deep Think High"),
        "MODE_CATEGORY_THINKING": ("high", "Extended Thinking"),
        "MODE_CATEGORY_FAST_DYNAMIC_THINKING": ("high", "Dynamic Thinking"),
        "MODE_CATEGORY_FAST": ("high", "Fast High"),
        "MODE_CATEGORY_FLASH_PLUS": ("high", "Fast High"),
        "MODE_CATEGORY_FLASH_LITE": ("high", "Lite High"),
        "MODE_CATEGORY_AUTO": ("high", "Auto High"),
    }

    presets: list[dict[str, str]] = []
    seen_slugs: set[str] = set()

    cat_rank = {
        "MODE_CATEGORY_ULTRA": 0,
        "MODE_CATEGORY_PRO": 1,
        "MODE_CATEGORY_THINKING": 2,
        "MODE_CATEGORY_FAST_DYNAMIC_THINKING": 3,
        "MODE_CATEGORY_FLASH_PLUS": 4,
        "MODE_CATEGORY_FAST": 5,
        "MODE_CATEGORY_FLASH_LITE": 6,
        "MODE_CATEGORY_AUTO": 7,
    }
    if isinstance(avail, list) and avail:
        sorted_avail = sorted(
            (r for r in avail if isinstance(r, dict)),
            key=lambda r: cat_rank.get(str(r.get("mode_category") or "").strip(), 6),
        )
        for rec in sorted_avail:
            disp = _sanitize_single_line(ga.model_display_name_from_record(rec))
            cat = str(rec.get("mode_category") or "").strip()
            if cat == "MODE_CATEGORY_AUTO" or disp.lower() == "auto":
                continue
            aliases = ga.model_short_aliases(rec)
            base_alias = aliases[0] if aliases else _clean_slug(disp)
            slug = _clean_slug(base_alias)
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            eff_val, tier_badge = eff_label_by_cat.get(cat, ("high", "Web"))
            presets.append({
                "slug": slug,
                "model_arg": base_alias,
                "effort": eff_val,
                "display": disp,
                "menu_label": f"Gemini Web · {disp} ({tier_badge})",
                "short_desc": i18n.tr(f"Gemini Web · {disp} ({tier_badge}) — 切换当前会话走轻量 Subagent 省配额转发"),
            })

    if not presets:
        presets = [
            {
                "slug": "carbon",
                "model_arg": "carbon",
                "effort": "high",
                "display": "4 Carbon",
                "menu_label": "Gemini Web · 4 Carbon (Deep Think High)",
                "short_desc": i18n.tr("Gemini Web · 4 Carbon (Deep Think High) — 切换当前会话走轻量 Subagent 省配额转发"),
            },
            {
                "slug": "neon",
                "model_arg": "neon",
                "effort": "high",
                "display": "4 Neon",
                "menu_label": "Gemini Web · 4 Neon (Deep Think High)",
                "short_desc": i18n.tr("Gemini Web · 4 Neon (Deep Think High) — 切换当前会话走轻量 Subagent 省配额转发"),
            },
            {
                "slug": "hydrogen",
                "model_arg": "hydrogen",
                "effort": "high",
                "display": "4 Hydrogen",
                "menu_label": "Gemini Web · 4 Hydrogen (Fast High)",
                "short_desc": i18n.tr("Gemini Web · 4 Hydrogen (Fast High) — 切换当前会话走轻量 Subagent 省配额转发"),
            },
            {
                "slug": "helium",
                "model_arg": "helium",
                "effort": "high",
                "display": "Helium",
                "menu_label": "Gemini Web · Helium (Fast High)",
                "short_desc": i18n.tr("Gemini Web · Helium (Fast High) — 切换当前会话走轻量 Subagent 省配额转发"),
            },
        ]
    return presets


SWARM_CMD_MARKER = "agx-swarm-command"
SWARM_SLASH_VARIANTS: tuple[dict[str, str], ...] = (
    {"mode": "host", "suffix": "swarm-host-orchestrator", "title": "Host Orchestrator"},
    {"mode": "gemini_web", "suffix": "swarm-gemini-web-orchestrator", "title": "Gemini Web Orchestrator"},
)


def _swarm_auto_preset() -> dict[str, str]:
    return {
        "slug": "auto",
        "model_arg": "auto",
        "effort": "high",
        "display": "Auto",
        "menu_label": "Gemini Web · Auto (Flash Lite)",
        "short_desc": "Gemini Web · Auto (Flash Lite) — swarm orchestrator switch.",
    }


def _swarm_command_specs(presets: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Build non-colliding swarm slash command specs: base dynamic + per-model x each orchestrator."""
    specs: list[dict[str, Any]] = []
    for v in SWARM_SLASH_VARIANTS:
        specs.append(
            {
                "cmd": f"gemini-web-{v['suffix']}",
                "mode": v["mode"],
                "title": v["title"],
                "preset": None,
            }
        )
    seen: set[str] = set()
    catalog: list[dict[str, str]] = []
    for p in presets:
        slug = str(p.get("slug") or "").strip()
        if slug and slug not in seen:
            seen.add(slug)
            catalog.append(p)
    if "auto" not in seen:
        catalog.append(_swarm_auto_preset())
    for p in catalog:
        for v in SWARM_SLASH_VARIANTS:
            specs.append(
                {
                    "cmd": f"gemini-web-{p['slug']}-{v['suffix']}",
                    "mode": v["mode"],
                    "title": v["title"],
                    "preset": p,
                }
            )
    return specs


def _swarm_short_desc(spec: dict[str, Any]) -> str:
    preset = spec.get("preset")
    if isinstance(preset, dict) and preset.get("menu_label"):
        menu = _sanitize_single_line(str(preset["menu_label"]))
    else:
        menu = "Current Gemini Web model"
    behavior = (
        "Host orchestrator via agx_swarm; Gemini Web workers execute"
        if spec.get("mode") == "host"
        else "Gemini Web orchestrator via agx_swarm_orchestrate; host stays thin"
    )
    return _sanitize_single_line(f"{menu} — Swarm: {behavior}")


def _swarm_instruction_md(
    spec: dict[str, Any],
    *,
    harness_label: str,
    fallback_key: str,
    args_hint: str,
) -> str:
    cmd = str(spec["cmd"])
    mode = str(spec["mode"])
    title = str(spec["title"])
    preset = spec.get("preset")
    if isinstance(preset, dict):
        menu = _sanitize_single_line(str(preset.get("menu_label") or preset.get("menu_arg") or preset.get("model_arg") or "Gemini Web"))
        relay_flag = "false" if mode == "host" else "true"
        relay_note = (
            " (relay stays off: the host orchestrates the swarm)."
            if mode == "host"
            else " (Gemini Web relay active: thin host forwards)."
        )
        model_step = (
            f"Call MCP tool `agx_mcp_model(session_key=<session_key>, model={json.dumps(preset['model_arg'])}, "
            f"effort={json.dumps(preset.get('effort') or 'high')}, relay_enabled={relay_flag})` "
            f"(from MCP server `agx`) to persist this model/effort for this session{relay_note}"
        )
        confirm = f"Switched to {menu} — {title} active for swarm (workers run on Gemini Web)."
    else:
        menu = "current session model"
        model_step = "Keep the current session model/effort (no model switch; manual effort tiers stay auto/low/medium/high)."
        confirm = f"Swarm orchestrator set to {title} (workers use the current session model on Gemini Web)."
    lines = [
        f"You are running inside {harness_label}. The agx MCP server (`agx`, tools prefixed `agx_`) provides the Gemini Web swarm.",
        "",
        f"User invoked `/{cmd}` — configure this session for a Gemini Web swarm with **{title}** and model **{menu}**.",
        "",
        f"1. Determine `session_key`: use `host_session_key` from `[Gemini Web Selector Context]` (session id / Conversation ID) or your active session id; fall back to `{fallback_key}` only when none is available.",
        f"2. {model_step}",
        f"3. Call MCP tool `agx_swarm_mode(session_key=<session_key>, mode=\"{mode}\")` to persist the swarm orchestrator for this session.",
        f"4. If there is no trailing task after `/{cmd}`, reply with exactly one line:",
        f"   `{confirm}`",
        f"5. If there is a trailing task ({args_hint}):",
    ]
    if mode == "host":
        lines += [
            "   - Do NOT call `agx_swarm_orchestrate` (it refuses while the host is orchestrator).",
            "   - Host plans the slices and orchestrates directly; workers execute on Gemini Web:",
            "     - Summon: `agx_swarm(action=\"add\", session_key=<session_key>, name=..., brief=..., tasks=[...] or n=...)` (single worker: `name` + `brief`; group: `tasks` or `n` creates `<name>-1..N`, group mention `@<name>`).",
            "     - Coordinate: `agx_swarm_post(session_key=<session_key>, text=\"@<worker> ...\")` (`@all` wakes everyone; `@coordinator` reaches the orchestrator), inspect with `agx_swarm_read_board(session_key=<session_key>, since=...)`, wait with `agx_swarm_wait(session_key=<session_key>, since=..., wait_seconds=25)`.",
            "     - Manage: `agx_swarm(action=\"model\"|\"kill\"|\"cancel\", ...)`; `kill` is permanent, `cancel` stops the whole swarm.",
            "     - Caps: `max_rounds` default 8 (max 30), `max_steps` default 15 (max 40), `max_concurrency` default 3 (max 8); manual effort stays auto/low/medium/high.",
            "   - When workers post `[done] @coordinator`, inspect and verify their output on disk/runtime (tests/build/checks); wake incomplete workers with `@name` follow-up before reporting the final result.",
        ]
    else:
        lines += [
            "   - Gather minimal local file/diff context if needed, then call `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=<session_key>, wait_seconds=35)`.",
            "   - Poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal (`completed`, `needs_approval`, `needs_input`, `failed`, `cancelled`). If `needs_approval`, show the exact card/options and never auto-approve.",
            "   - Gemini Web becomes the orchestrator: it plans the split, summons workers via `swarm_coord` tools (`add`/`post`/`read_board`/`wait`/`model`/`kill`/`cancel`), monitors the shared board, verifies worker output, and returns one report.",
            "   - Verify the final result on host disk/runtime before reporting done.",
        ]
    return "\n".join(lines) + "\n"


def _build_swarm_cmd_md(
    spec: dict[str, Any],
    *,
    harness_label: str,
    fallback_key: str,
    fmt: str = "generic",
) -> str:
    desc = _swarm_short_desc(spec)
    if fmt == "claude":
        body = _swarm_instruction_md(spec, harness_label=harness_label, fallback_key=fallback_key, args_hint="`$ARGUMENTS`")
        return (
            "---\n"
            f"description: {json.dumps(desc, ensure_ascii=False)}\n"
            'argument-hint: "[task]"\n'
            "---\n\n"
            f"<!-- {SWARM_CMD_MARKER} -->\n\n"
            f"{body}"
        )
    if fmt == "opencode":
        body = _swarm_instruction_md(spec, harness_label=harness_label, fallback_key=fallback_key, args_hint="`$ARGUMENTS`")
        return (
            "---\n"
            f"description: {json.dumps(desc, ensure_ascii=False)}\n"
            "---\n\n"
            f"<!-- {SWARM_CMD_MARKER} -->\n\n"
            f"{body}"
        )
    if fmt == "antigravity":
        body = _swarm_instruction_md(
            spec,
            harness_label=harness_label,
            fallback_key=fallback_key,
            args_hint="the trailing prompt/task after the slash command",
        )
        return (
            "---\n"
            f"name: {spec['cmd']}\n"
            "description: >-\n"
            f"  {_sanitize_single_line(desc)}\n"
            "---\n\n"
            f"<!-- {SWARM_CMD_MARKER} -->\n\n"
            f"# `/{spec['cmd']}` — {desc}\n\n"
            f"{body}"
        )
    body = _swarm_instruction_md(
        spec,
        harness_label=harness_label,
        fallback_key=fallback_key,
        args_hint="the trailing task typed after the command, if any",
    )
    return (
        "---\n"
        f"description: {json.dumps(desc, ensure_ascii=False)}\n"
        "---\n\n"
        f"<!-- {SWARM_CMD_MARKER} -->\n\n"
        f"{body}"
    )


def _build_swarm_cmd_toml(
    spec: dict[str, Any],
    *,
    harness_label: str = "Gemini CLI",
    fallback_key: str = "<workspace>-gemini",
) -> str:
    desc = _sanitize_single_line(_swarm_short_desc(spec))
    body = _swarm_instruction_md(
        spec,
        harness_label=harness_label,
        fallback_key=fallback_key,
        args_hint="the trailing arguments `{{args}}`",
    )
    return (
        f"# {SWARM_CMD_MARKER}\n"
        f"description = {json.dumps(desc, ensure_ascii=False)}\n"
        f"prompt = {json.dumps(body, ensure_ascii=False)}\n"
    )


AGX_MD_SIGNATURES: tuple[str, ...] = (
    SWARM_CMD_MARKER,
    "agx_mcp_model",
    "agx_swarm_mode",
    "agx_swarm_orchestrate",
    "agx_snapgent_run",
    "agx_relay_chat",
    "agx_relay",
)


def _looks_like_agx_generated_md(path: Path) -> bool:
    """Return True when a markdown file carries agx relay/swarm signatures (safe to clean up)."""
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return any(sig in txt for sig in AGX_MD_SIGNATURES)


def _write_swarm_cmd_file(path: Path, content: str) -> bool:
    """Write a generated swarm slash command; never overwrite an unrelated user file with the same name."""
    if path.exists():
        try:
            if SWARM_CMD_MARKER not in path.read_text(encoding="utf-8", errors="ignore"):
                return False
        except OSError:
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(content, encoding="utf-8")
    except OSError:
        return False
    return True


def _swarm_command_files(presets: list[dict[str, str]], *, builder: Any) -> list[tuple[str, str]]:
    return [(str(spec["cmd"]), builder(spec)) for spec in _swarm_command_specs(presets)]


def _build_subagent_body(pinned_model: str, pinned_effort: str, display_label: str) -> str:
    if pinned_model:
        pin_rule = (
            f"- Model preset for this subagent: `{pinned_model}` (`effort=\"{pinned_effort}\"`). "
            f"Pass `model=\"{pinned_model}\"` and `effort=\"{pinned_effort}\"` on the first unbound turn (or when explicitly switching to {display_label}); "
            "omit them on follow-up turns if the user hot-switched models via `agx_mcp_model`."
        )
    else:
        pin_rule = (
            "- Dynamic session model: omit `model`/`effort` on `agx_relay_chat` unless the caller explicitly specifies a model override, "
            "so `agx_relay_chat` automatically uses the model selected for `host_session_key` (or the account's best available tier)."
        )

    return f"""# Role: Gemini Web Lightweight Subagent Forwarder ({display_label})

You run in an isolated, ultra-low-cost `flash_lite` / `haiku` subagent context (~2K tokens) so all MCP tool schemas and multi-step `agx_task_status` polling happen here instead of re-billing the host Main Agent's large conversation history.

# Turn Execution Protocol

1. **Extract `host_session_key` & Own `subagent_id`**:
   - Use the `host_session_key` passed by the Main Agent (or active host `conversationId` if operating directly as a main agent) as `session_key`.
   - Read your own `<user_information>` `Conversation ID` (if running as a subagent) and pass it as `subagent_id` to `agx_relay_chat` / `agx_mcp_model` so subsequent host turns can wake you directly via `send_message`.
2. **Model Routing**:
   {pin_rule}
3. **Call `agx_snapgent_run` (for workspace/coding/tool tasks) or `agx_relay_chat` (for pure Q&A) & Poll Inside This Subagent**:
   - If the task involves reading/writing/editing files, running commands, or using skills/plugins/MCP tools, call `agx_snapgent_run(prompt=<user prompt>, cwd=<workspace_cwd_if_known>, session_key=<host_session_key>, subagent_id=<your_conv_id>, include_global_mcps=True, max_steps=25, relay_enabled=True, wait_seconds=35)` (plus `model="neon", effort="high"` if the caller explicitly escalates to Neon) so Gemini Web executes all local tools directly via snapgentV4 (`vscode_mcp.exe` + global MCPs/skills/rules) and returns only a concise summary.
   - For pure Q&A without workspace/tool needs, call `agx_relay_chat(prompt=<user prompt>, session_key=<host_session_key>, subagent_id=<your_conv_id>, local_context=<optional>, prior_context=<optional_first_turn_only>, relay_enabled=True, wait_seconds=25)` (from server `agx-relay_gemini` or `agx`; pass `model`/`effort` if the caller escalated).
   - While `status == "running"`, use **adaptive polling** inside THIS subagent until terminal (`completed`, `needs_approval`, `needs_input`, `failed`, or `cancelled`):
     - If `schedule` tool is available and `elapsed >= 50` (long generation/coding task), call `schedule(DurationSeconds=60, Prompt="Poll agx_task_status for <task_id>")` and end turn to wait with zero token burn before polling again.
     - Otherwise, poll `agx_task_status(task_id=..., wait_seconds=55)` (use `wait_seconds=35` on the 1st poll if `elapsed < 25`, then `55` on subsequent polls).
   - If `status == "needs_approval"` (154 sandbox confirmation card) or `"needs_input"` (151 questionnaire), immediately return the exact card details and options to the Main Agent / user without auto-approving.
4. **Verbatim Return**:
   - Return Gemini Web's complete response (`display_text`), preserving any `[snapgent steps=..., verified_after_write=..., checks=..., modified_files=...]` header, along with `active_model` / `model`, `conversation_id` (`c_...`), and any requested local file edits, concisely and verbatim without substituting your own answer.
"""


def _build_antigravity_agent_md(
    name: str,
    desc: str,
    pinned_model: str,
    pinned_effort: str,
    display_label: str,
    *,
    agy_model_tier: str = "flash_lite",
    is_main_agent: bool = True,
) -> str:
    clean_desc = _sanitize_single_line(desc)
    body = _build_subagent_body(pinned_model, pinned_effort, _sanitize_single_line(display_label))
    return (
        "---\n"
        f"name: {name}\n"
        "description: >-\n"
        f"  {clean_desc}\n"
        f"model: {agy_model_tier}\n"
        f"mainAgent: {'true' if is_main_agent else 'false'}\n"
        "subagent: true\n"
        "inheritMcp: true\n"
        "---\n\n"
        f"{body}"
    )


def _build_claude_agent_md(name: str, desc: str, pinned_model: str, pinned_effort: str, display_label: str) -> str:
    body = _build_subagent_body(pinned_model, pinned_effort, display_label)
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(desc, ensure_ascii=False)}\n"
        "model: haiku\n"
        "---\n\n"
        f"{body}"
    )


RELAY_EFFORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("auto", "Auto"),
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
)


def _effort_menu_lines() -> str:
    return "\n".join(
        f'      - `"{label}"` -> `effort="{val}"`'
        for val, label in RELAY_EFFORT_CHOICES
    )


def _build_picker_skill_md(presets: list[dict[str, str]]) -> str:
    options_lines = []
    for idx, p in enumerate(presets):
        prefix = "(Recommended) " if idx == 0 else ""
        opt_label = i18n.tr(f'{p["menu_label"]} — Subagent 省配额转发')
        options_lines.append(f'   - `"{prefix}{opt_label}"` -> `model="{p["model_arg"]}", effort="{p["effort"]}", relay_enabled=True`')
    auto_opt = i18n.tr("Gemini Web · Auto (网页自动路由) — Subagent 省配额转发")
    off_opt = i18n.tr("关闭 Gemini Web 转发（恢复宿主当前模型直答）")
    options_lines.append(f'   - `"{auto_opt}"` -> `model="auto", effort="auto", relay_enabled=True`')
    options_lines.append(f'   - `"{off_opt}"` -> `relay_enabled=False`')
    joined_opts = "\n".join(options_lines)
    picker_desc = _sanitize_single_line(
        i18n.tr("Gemini Web 模型与思考强度选择器（Subagent 省配额转发）— 弹出单选菜单直选当前账号网页版 Gemini 模型与 effort，或在会话中途无损热切模型、绑定历史对话与关闭转发。")
    )
    picker_q = i18n.tr("选择当前对话要使用的 Gemini 网页版模型（经轻量 flash_lite Subagent 转发，不耗主模型轮询配额）：")
    effort_q = i18n.tr("选择思考强度 / effort：")
    sub_role = i18n.tr("Gemini Web 转发子代理")
    effort_lines = _effort_menu_lines()

    return f"""---
name: gemini-web
description: >-
  {picker_desc}
---

# `/gemini-web` — Interactive Model & Effort Picker & Lightweight Subagent Relay

Always determine `host_session_key` from `[Gemini Web Selector Context]` or `<user_information>` `Conversation ID` (fallback: `<workspace>-main`).

1. **Zero-Argument Dropdown Invocation (`/gemini-web`)**:
   - Immediately present a clean single-select model menu to the user via `ask_question` (`is_multi_select=False`, question: `"{picker_q}"`):
{joined_opts}
   - If the user chose a model option (not Auto/Off), immediately ask a second single-select `ask_question` (`is_multi_select=False`, question: `"{effort_q}"`) with these effort choices:
{effort_lines}
   - After effort selection, call `agx_mcp_model(session_key=<host_session_key>, model=<chosen_model>, effort=<chosen_effort>, relay_enabled=True)` (from MCP server `agx-relay_gemini` or `agx`) to persist the choice.
   - If the tool response contains non-empty `routing_notices`, tell the user first that the requested model is not available on this account and which available model it was auto-switched to, then confirm the active model/effort in one short line (including bound `c_xxx` session if any).

2. **Direct Argument Invocation (`/gemini-web <model> [effort]` | `/gemini-web off` | `/gemini-web reset` | `/gemini-web bind <c_xxx|url>`)**:
   - `off`: call `agx_mcp_model(session_key=<host_session_key>, relay_enabled=False)` and confirm return to host model.
   - `reset`: call `agx_mcp_model(session_key=<host_session_key>, reset_context=True)` to start a fresh remote `c_xxx` session.
   - `bind <target>`: call `agx_mcp_model(session_key=<host_session_key>, relay_enabled=True, bind_conversation=<target>)`.
   - `<model> [effort]`: call `agx_mcp_model(session_key=<host_session_key>, relay_enabled=True, model=<model>, effort=<effort>)`. Effort accepts `auto`, `low`, `medium`, `high`.
   - If `routing_notices` is returned, report it to the user before continuing.
   - If the user also included a question/task after the model or command, delegate the turn to `invoke_subagent(TypeName="gemini-web", Model="flash_lite", Role="{sub_role}", Prompt=...)` passing `host_session_key`.
"""


def _build_effort_skill_md() -> str:
    effort_desc = _sanitize_single_line(
        i18n.tr("Gemini Web 思考强度选择器 — 手动选择 auto/low/medium/high，不切换当前模型。")
    )
    effort_q = i18n.tr("选择思考强度 / effort：")
    effort_lines = _effort_menu_lines()
    return f"""---
name: gemini-web-effort
description: >-
  {effort_desc}
---

# `/gemini-web-effort` — Manual Thinking Effort Picker

Always determine `host_session_key` from `[Gemini Web Selector Context]` or `<user_information>` `Conversation ID` (fallback: `<workspace>-main`).

1. Present a clean single-select effort menu via `ask_question` (`is_multi_select=False`, question: `"{effort_q}"`):
{effort_lines}
2. Call `agx_mcp_model(session_key=<host_session_key>, effort=<chosen_effort>, relay_enabled=True)` (from MCP server `agx-relay_gemini` or `agx`).
3. If the response contains `routing_notices`, tell the user the requested model is unavailable and auto-switched to the available model; otherwise confirm one line with `active_model_display` and `active_effort`.
"""


def _build_one_click_model_skill_md(preset: dict[str, str]) -> str:
    skill_name = f"gemini-web-{preset['slug']}"
    clean_desc = _sanitize_single_line(i18n.tr(preset["short_desc"]))
    clean_menu = _sanitize_single_line(preset["menu_label"])
    confirm_msg = i18n.tr(f"✦ 已切换至 {clean_menu}（轻量 flash_lite Subagent 转发已开启，远端会话上下文自动保持）。")
    sub_role = i18n.tr("Gemini Web 转发子代理")
    return f"""---
name: {skill_name}
description: >-
  {clean_desc}
---

# `/{skill_name}` — One-Click Switch to {clean_menu} (Subagent Relay)

1. Read `host_session_key` from `[Gemini Web Selector Context]` or `<user_information>` `Conversation ID`.
2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, model="{preset['model_arg']}", effort="{preset['effort']}", relay_enabled=True)` (from server `agx-relay_gemini` or `agx`).
3. If the user only ran `/{skill_name}` with no trailing prompt, reply in one concise line:
   `{confirm_msg}`
4. If the user included a trailing prompt/task after `/{skill_name}` (including coding, file editing, or local MCP tasks):
   - Do NOT implement or author the solution directly on the host model after `agx_mcp_model`.
   - Gather minimal local files/skill context into `local_context`, then delegate to `invoke_subagent(TypeName="gemini-web", Model="flash_lite", Role="{sub_role}", Prompt=...)` (or `send_message` to existing `subagent_id` if shown in `[Gemini Web Selector Context]`) with `host_session_key`.
   - After `gemini-web` replies, apply any requested host edits and run Orchestrator Verification & Triage on disk/runtime (confirm `verified_after_write=True` / `checks` and run a local syntax/test/HTTP check on modified files). If bugs or misses remain: fix small localized issues directly on the host and re-verify; for complex logic, architectural, or multi-file bugs, escalate to Web `4 Neon` (`model="neon", effort="high"`) via `gemini-web` with the exact error logs, then re-verify before reporting done. For pure Q&A/text tasks, present Gemini Web's reply verbatim.
"""


def _build_claude_picker_cmd_md(presets: list[dict[str, str]]) -> str:
    opt_lines = "\n".join(
        f'- `{p["menu_label"]}` -> `model="{p["model_arg"]}", effort="{p["effort"]}", relay_enabled=True`'
        for p in presets
    )
    cmd_desc = json.dumps(_sanitize_single_line(i18n.tr("Gemini Web 模型选择器（经轻量 Haiku Subagent 省配额转发）")), ensure_ascii=False)
    off_lbl = i18n.tr("关闭 Gemini Web 转发（切回宿主模型）")
    return f"""---
description: {cmd_desc}
argument-hint: "[off|reset|bind <url>|model]"
---

User invoked `/gemini-web $ARGUMENTS`.

Determine `host_session_key` from `[Gemini Web Selector Context]` (injected by the `UserPromptSubmit` hook; fallback to `<workspace-folder-name>-claude`).

1. If `$ARGUMENTS` is empty, present a clean single-choice menu (using `AskUserQuestion` if available, otherwise list numbered options and switch on user choice):
{opt_lines}
- `Gemini Web · Auto` -> `model="auto", effort="auto", relay_enabled=True`
- `{off_lbl}` -> `relay_enabled=False`
2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, ...)` (from MCP server `agx`) to persist the selected model and `relay_enabled` state.
3. If `$ARGUMENTS` contains a trailing task/question, delegate that turn to the Haiku subagent `gemini-web` via Claude's Task/Agent subagent tool passing `host_session_key`.
"""


def _build_claude_one_click_cmd_md(preset: dict[str, str]) -> str:
    clean_desc = _sanitize_single_line(i18n.tr(preset["short_desc"]))
    clean_menu = _sanitize_single_line(preset["menu_label"])
    confirm_msg = i18n.tr(f"✦ 已切换至 {clean_menu}（轻量 Haiku Subagent 转发已开启）。")
    return (
        "---\n"
        f"description: {json.dumps(clean_desc, ensure_ascii=False)}\n"
        "---\n\n"
        f"User invoked `/gemini-web-{preset['slug']} $ARGUMENTS`.\n\n"
        "1. Read `host_session_key` from `[Gemini Web Selector Context]` (fallback: `<workspace-folder-name>-claude`).\n"
        f"2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, model={json.dumps(preset['model_arg'])}, effort={json.dumps(preset['effort'])}, relay_enabled=True)` (from MCP server `agx`).\n"
        f"3. If `$ARGUMENTS` is empty, confirm in one line: `{confirm_msg}`\n"
        "4. If `$ARGUMENTS` contains a prompt, delegate it to the Haiku subagent `gemini-web` via Claude's Task/Agent subagent tool with `host_session_key`, and present Gemini Web's reply verbatim.\n"
    )


def _build_claude_effort_cmd_md() -> str:
    effort_desc = json.dumps(
        _sanitize_single_line(i18n.tr("Gemini Web · 手动选择思考强度 effort（auto/low/medium/high）")),
        ensure_ascii=False,
    )
    options = "\n".join(f"- `{label}` -> `effort=\"{val}\"`" for val, label in RELAY_EFFORT_CHOICES)
    return f"""---
description: {effort_desc}
argument-hint: "[auto|low|medium|high]"
---

User invoked `/gemini-web-effort $ARGUMENTS`.

Determine `host_session_key` from `[Gemini Web Selector Context]` (fallback to `<workspace>-claude`).

1. If `$ARGUMENTS` is empty, present a clean single-choice effort menu (using `AskUserQuestion` if available, otherwise list numbered options):
{options}
2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, effort=<chosen_or_argument>, relay_enabled=True)` (from MCP server `agx`).
3. If the tool response returns non-empty `routing_notices`, tell the user first that the requested model is not available on this account and which available model was auto-switched to; then confirm one short line with active model and effort.
"""


def _build_claude_off_cmd_md() -> str:
    off_desc = json.dumps(_sanitize_single_line(i18n.tr("Gemini Web · 关闭转发 — 恢复宿主模型直接回答")), ensure_ascii=False)
    off_confirm = i18n.tr("✦ 已关闭 Gemini Web Subagent 转发，后续对话恢复由宿主模型直接回答。")
    return (
        "---\n"
        f"description: {off_desc}\n"
        "---\n\n"
        "1. Read `host_session_key` from `[Gemini Web Selector Context]` (fallback: `<workspace-folder-name>-claude`).\n"
        "2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, relay_enabled=False)` (from MCP server `agx`).\n"
        f"3. Confirm in one concise line: `{off_confirm}`\n"
    )


def _build_gemini_web_off_skill_md() -> str:
    off_desc = _sanitize_single_line(
        i18n.tr("Gemini Web · 关闭转发 — 退出轻量 Subagent 网页转发模式，恢复当前宿主模型直接回答")
    )
    off_confirm = i18n.tr("✦ 已关闭 Gemini Web Subagent 转发，后续对话恢复由宿主当前模型直接回答（远端 c_xxx 会话记录已保留，随时可重新开启接续）。")
    return f"""---
name: gemini-web-off
description: >-
  {off_desc}
---

# `/gemini-web-off` — Disable Gemini Web Subagent Relay

1. Read `host_session_key` from `[Gemini Web Selector Context]` or `<user_information>` `Conversation ID`.
2. Call MCP tool `agx_mcp_model(session_key=<host_session_key>, relay_enabled=False)` (from server `agx-relay_gemini` or `agx`).
3. Confirm in one concise line: `{off_confirm}`
"""


def _build_gemini_mcp_compat_skill_md() -> str:
    compat_desc = _sanitize_single_line(
        i18n.tr("管理 Gemini Web MCP 会话绑定、查看当前账号实时可选模型（`/gemini-mcp models`）、绑定分享短链（`bind`）或开关轻量 Subagent 转发。")
    )
    return f"""---
name: gemini-mcp
description: >-
  {compat_desc}
---

# `/gemini-mcp` — Advanced Session & Model Control (Subagent-Backed)

Use `session_key` = active host `Conversation ID` (from `[Gemini Web Selector Context]` or `<user_information>`).

- `/gemini-mcp` or `/gemini-mcp models` / `status`: call `agx_mcp_model(session_key=...)` and display the account's live `selectable_models`, active model, effort, `conversation_id`, and `relay_enabled` status.
- `/gemini-mcp on [model] [effort]` or `/gemini-mcp <model> [effort]`: call `agx_mcp_model(session_key=..., relay_enabled=True, model=..., effort=...)`. All subsequent turns are forwarded via the lightweight `flash_lite` subagent `gemini-web`.
- `/gemini-mcp bind <c_xxx|url|share_link>`: call `agx_mcp_model(session_key=..., relay_enabled=True, bind_conversation=...)`.
- `/gemini-mcp reset`: call `agx_mcp_model(session_key=..., reset_context=True)`.
- `/gemini-mcp off`: call `agx_mcp_model(session_key=..., relay_enabled=False)`.
"""


def _build_opencode_one_click_cmd_md(preset: dict[str, str]) -> str:
    clean_desc = _sanitize_single_line(i18n.tr(preset["short_desc"]))
    clean_menu = _sanitize_single_line(preset["menu_label"])
    return (
        "---\n"
        f"description: {json.dumps(clean_desc, ensure_ascii=False)}\n"
        "---\n\n"
        "You are running inside OpenCode. The agx MCP server (server name `agx`, tools prefixed `agx_`) is the relay.\n\n"
        "1. Determine `session_key`: use `host_session_key` from `[Gemini Web Selector Context]` (your active OpenCode `ses_...` session id); only fall back to `<workspace>-main` if no `ses_...` id is present.\n"
        "2. Call MCP tool `agx_mcp_model` with:\n"
        f"   `session_key=<session_key>, model={json.dumps(preset['model_arg'])}, effort={json.dumps(preset['effort'])}, relay_enabled=true`\n"
        "3. If `$ARGUMENTS` is empty, reply with exactly one line:\n"
        f"   `Switched to {clean_menu} — agx relay active (subsequent prompts stay on Gemini Web until /gemini-web-off).`\n"
        "4. If `$ARGUMENTS` carries a task:\n"
        "   - Use **Gemini Web-First Routing** (conserve host quota): default ALL substantive tasks (Q&A, explanations, code/UI edits, commands, analysis, debugging, builds) to Gemini Web; when in doubt, forward to Gemini Web. Handle directly on host (`✦ Host Direct`) ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or when user explicitly asks for host:\n"
        "   - Do NOT answer or implement substantive tasks yourself on the host model.\n"
        "   - Gather any needed local file/skill context.\n"
        "   - Pure Q&A / text task -> call `agx_relay_chat`:\n"
        "     `prompt=$ARGUMENTS, session_key=<session_key>, local_context=<gathered context>, wait_seconds=55`\n"
        "   - Coding / file edit / command / MCP task -> call `agx_snapgent_run`:\n"
        "     `prompt=$ARGUMENTS, cwd=<workspace>, session_key=<session_key>, include_global_mcps=true, max_steps=25, wait_seconds=35`\n"
        "   - While a call returns `running`, poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal (`completed`, `needs_approval`, `needs_input`, `failed`, `cancelled`).\n"
        "   - SWARM MODE — natural-language swarm requests need NO slash command: act immediately when the user mentions swarm/parallel workers, parse the requested orchestrator yourself, call `agx_swarm_mode(session_key=<session_key>, mode=\"gemini_web\"|\"host\")` yourself when switching, and execute this turn (workers run on Gemini Web even when relay_enabled=false). Two orchestrator options (default gemini_web): (1) gemini_web — host thin: forward via `agx_swarm_orchestrate(prompt=$ARGUMENTS, cwd=<workspace>, session_key=<session_key>, wait_seconds=35)` and poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal; Gemini Web plans/summons/monitors/verifies workers (`swarm_coord` add/post/read_board/wait/model/kill/cancel), returns report; host then verifies disk/runtime. (2) host — host plans and monitors directly via `agx_swarm(action=\"add\", ...)`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`, then verifies; Gemini Web workers only execute.\n"
        "   - If the task requires local writes or checks the relay returned, execute them on the host, then run Orchestrator Verification & Triage against disk/runtime (confirm `verified_after_write=True` / `checks` and run a syntax/test/HTTP check on modified files). If bugs or misses remain: fix small localized issues directly on the host and re-verify; for complex logic or multi-file bugs, escalate to Web `4 Neon` (`agx_snapgent_run` / `agx_relay_chat` with `model=\"neon\", effort=\"high\"`) with exact failure logs, then re-verify. Present the verified Gemini Web response verbatim.\n"
        "   - If status is `needs_approval` or `needs_input`, show the exact card/options to the user without auto-approving.\n"
    )


def _build_opencode_effort_cmd_md() -> str:
    options = "\n".join(f"- `{label}` -> `effort=\"{val}\"`" for val, label in RELAY_EFFORT_CHOICES)
    return (
        "---\n"
        'description: "Gemini Web · Choose thinking effort manually (auto/low/medium/high) without switching model"\n'
        "---\n\n"
        "You are running inside OpenCode. The agx MCP server (server name `agx`, tools prefixed `agx_`) is the relay.\n\n"
        "1. Determine `session_key`: use `host_session_key` from `[Gemini Web Selector Context]` (active OpenCode `ses_...` id); fallback `<workspace>-main`.\n"
        "2. If `$ARGUMENTS` is empty, ask the user to pick one effort (single-choice menu if available):\n"
        f"{options}\n"
        "3. Call MCP tool `agx_mcp_model` with `session_key=<session_key>, effort=<chosen_or_argument>, relay_enabled=true`.\n"
        "4. If the response contains `routing_notices`, tell the user first which requested model is unavailable and which available model was auto-switched to; otherwise confirm active model + effort in one line.\n"
    )


def _build_opencode_off_cmd_md() -> str:
    return (
        "---\n"
        'description: "Disable the agx Gemini Web relay for this session and return to the host model."\n'
        "---\n\n"
        "Determine `session_key` (use `host_session_key` from `[Gemini Web Selector Context]` or active `ses_...` session id, else `<workspace>-main`).\n\n"
        "Call MCP tool `agx_mcp_model` with:\n"
        "`session_key=<session_key>, relay_enabled=false`\n\n"
        "Reply with exactly one line:\n"
        "`Switched back to host model — agx relay off for this session.`\n"
    )


_OPENCODE_RELAY_PLUGIN_TS = r'''import { createHash } from "node:crypto"
import { existsSync, readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

const SAFE_KEY_RE = /^[a-zA-Z0-9_-]{1,80}$/
const MARKER_ACTIVE = "[Gemini Web Relay ACTIVE"
const MARKER_CTX = "[Gemini Web Selector Context]"
const MARKER_SWARM = "[Gemini Web Swarm Mode]"
const SWARM_WORD_RE = /(?:^|[^a-zA-Z])swarm(?:[^a-zA-Z]|$)/i
const ORCH_RE = /orkestrat|orchestrat/i
const HOST_CTX_RE = /(?:^|[^a-zA-Z])(?:host|gemini|web|worker|agen|agent)(?:[^a-zA-Z]|$)/i
const wantsSwarm = (text: string): boolean => SWARM_WORD_RE.test(text) || (ORCH_RE.test(text) && HOST_CTX_RE.test(text))

const lastCmdBySession = new Map<string, string>()
const lastTextBySession = new Map<string, string>()

function normalizeKey(raw: string): string {
  const s = (raw || "").trim()
  if (!s) return ""
  if (SAFE_KEY_RE.test(s)) return s.toLowerCase()
  return "s_" + createHash("sha256").update(s, "utf8").digest("hex").slice(0, 32)
}

function relaysDir(): string {
  const agxHome = (process.env.AGX_HOME || "").trim()
  if (agxHome) return join(agxHome, "mcp_relays")
  const xdg = (process.env.XDG_CONFIG_HOME || "").trim()
  return join(xdg || join(homedir(), ".config"), "agx", "mcp_relays")
}

function readRelayDoc(safeKey: string): Record<string, any> | null {
  if (!safeKey) return null
  const p = join(relaysDir(), `${safeKey}.json`)
  if (!existsSync(p)) return null
  try {
    const parsed = JSON.parse(readFileSync(p, "utf8"))
    return parsed && typeof parsed === "object" ? parsed : null
  } catch {
    return null
  }
}

function extractTextFromParts(parts: any): string {
  if (!Array.isArray(parts)) return ""
  return parts
    .map((p: any) => (p && typeof p.text === "string" ? p.text : ""))
    .join(" ")
    .trim()
}

function extractLastUserText(messages: any): string {
  if (!Array.isArray(messages)) return ""
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    const role = m?.info?.role ?? m?.role
    if (role === "user") {
      const txt = extractTextFromParts(m?.parts ?? m?.content)
      if (txt) return txt
    }
  }
  return ""
}

function buildInstruction(sessionID: string, providerID: string, userText: string, cmdName: string): string | null {
  if (!sessionID || providerID === "agx") return null
  const safeKey = normalizeKey(sessionID)
  if (!safeKey) return null

  const lowCmd = (cmdName || "").toLowerCase().trim()
  const lowTxt = (userText || "").toLowerCase().trim()
  if (lowCmd === "gemini-web-off" || lowTxt.startsWith("/gemini-web-off") || lowTxt.startsWith("/gemini-mcp off")) {
    return null
  }

  const doc = readRelayDoc(safeKey)
  const isSlash = lowCmd.startsWith("gemini-web") || lowCmd.startsWith("gemini-mcp") || lowTxt.startsWith("/gemini-web") || lowTxt.startsWith("/gemini-mcp")
  if (isSlash) {
    const mdl = String(doc?.model_display || doc?.model || "auto-best")
    const eff = String(doc?.effort || "auto-best")
    const rConv = String(doc?.conversation_id || "new")
    return `${MARKER_CTX} host_session_key="${safeKey}" | relay_enabled=${Boolean(doc?.relay_enabled)} | active_model=${mdl} | effort=${eff} | remote_conv=${rConv}. Always pass session_key="${safeKey}" (never "<workspace>-main") to agx_mcp_model / agx_snapgent_run / agx_relay_chat.`
  }

  if (!doc?.relay_enabled) {
    if (!wantsSwarm(lowTxt)) return null
    const curMode = String(doc?.swarm_orchestrator || "gemini_web")
    return `${MARKER_SWARM} host_session_key="${safeKey}" | relay_enabled=false | current_orchestrator=${curMode}. ` +
      "User requested a Gemini Web swarm in natural language — NO slash command is needed: act immediately this turn and never tell the user to run /gemini-web or switch mode manually. " +
      "Workers run on Gemini Web regardless of relay_enabled. Parse the orchestrator from the user's words and call agx_swarm_mode yourself if switching: " +
      `(1) host/local/laptop/sini as orchestrator -> call agx_swarm_mode(session_key="${safeKey}", mode="host"), then plan slices and call agx_swarm(action="add", session_key="${safeKey}", name=..., brief=..., tasks=[...]), agx_swarm_post, agx_swarm_read_board, agx_swarm_wait to summon/coordinate/monitor workers, then verify the final disk/runtime result. ` +
      `(2) Gemini Web as orchestrator -> call agx_swarm_mode(session_key="${safeKey}", mode="gemini_web"), then agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key="${safeKey}", wait_seconds=35) and poll agx_task_status(task_id=..., wait_seconds=55) until terminal, then verify the report on disk/runtime. ` +
      "If the user did not name an orchestrator, keep current_orchestrator above; always pass the real session_key."
  }
  const mdl = String(doc.model_display || doc.model || "auto-best")
  const eff = String(doc.effort || "auto-best")
  const rConv = String(doc.conversation_id || "new")
  return (
    `${MARKER_ACTIVE} | session_key=${safeKey} | web_model=${mdl} (${eff}) | remote_conv=${rConv}]\n` +
    "GEMINI WEB-FIRST ROUTING (active until /gemini-web-off — conserve host quota):\n" +
    "- GEMINI WEB RELAY PATH (DEFAULT): route ALL substantive user requests (Q&A, explanations, advice, code/UI/content edits, file/command/MCP tasks, analysis, codebase audit, architecture, refactoring, builds, debugging, research) to Gemini Web. When in doubt or ambiguous, forward to Gemini Web:\n" +
    `  1) Forward via MCP server \`agx\` using session_key="${safeKey}". Coding/file/command/MCP task -> \`agx_snapgent_run(prompt=<task + minimal context>, cwd=<workspace>, session_key="${safeKey}", include_global_mcps=true, max_steps=25, wait_seconds=35)\`. Pure Q&A/text/analysis -> \`agx_relay_chat(prompt=<task>, session_key="${safeKey}", local_context=<optional>, wait_seconds=55)\`.\n` +
    "  2) Poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal (`completed`, `needs_approval`, `needs_input`, `failed`, `cancelled`).\n" +
    "  3) Orchestrator Verification & Triage: verify `verified_after_write=True` / `checks` and run local syntax/test/HTTP checks on modified files; fix minor localized bugs on host and re-verify, or escalate complex failures to Web `4 Neon` (`model=\"neon\", effort=\"high\"`). End with `✦ Gemini Web · " + mdl + " (" + eff + ")`.\n" +
    "   - SWARM MODE — natural-language swarm requests need NO slash command: act immediately when the user mentions swarm/parallel workers, parse the requested orchestrator yourself, call `agx_swarm_mode(session_key=\"${safeKey}\", mode=\"gemini_web\"|\"host\")` yourself when switching, and execute this turn (workers run on Gemini Web even when relay_enabled=false). Two orchestrator options (default gemini_web): (1) gemini_web — forward via `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=\"${safeKey}\", wait_seconds=35)` and poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal; Gemini Web becomes orchestrator (`swarm_coord` add/post/read_board/wait/model/kill/cancel), monitors/verifies, returns report; host only final-verifies. (2) host — host plans/monitors directly via `agx_swarm(action=\"add\", ...)`/`agx_swarm_post`/`agx_swarm_read_board`/`agx_swarm_wait`, then verifies; workers only execute.\n" +
    "- HOST DIRECT EXCEPTION (NARROW): handle directly on host ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or when user explicitly asks for host. End with `✦ Host Direct (fast path)`."
  )
}

function pushSystemBlock(systemArr: any, text: string): void {
  if (!Array.isArray(systemArr) || !text) return
  const already = systemArr.some((b: any) => {
    const t = typeof b === "string" ? b : typeof b?.text === "string" ? b.text : ""
    return t.includes(MARKER_ACTIVE) || t.includes(MARKER_CTX) || t.includes(MARKER_SWARM)
  })
  if (already) return
  const usesObjects = systemArr.some((b: any) => b && typeof b === "object")
  systemArr.push(usesObjects ? { type: "text", text } : text)
}

const AgxRelayOpenCodePlugin = {
  id: "agx-relay",

  async setup(ctx: any) {
    for (const hookName of ["context", "generate"]) {
      await ctx?.session?.hook?.(hookName, (e: any) => {
        const sessionID = String(e?.sessionID || "")
        const providerID = String(e?.model?.providerID ?? e?.model?.provider ?? "")
        const userText = extractLastUserText(e?.messages) || lastTextBySession.get(sessionID) || ""
        const cmdName = lastCmdBySession.get(sessionID) || ""
        const block = buildInstruction(sessionID, providerID, userText, cmdName)
        if (block) pushSystemBlock(e?.system, block)
        if (cmdName) lastCmdBySession.delete(sessionID)
      })
    }
  },

  async server() {
    return {
      "command.execute.before": async (input: any, output: any) => {
        const sessionID = String(input?.sessionID || "")
        const cmd = String(input?.command || "")
        if (sessionID && cmd) lastCmdBySession.set(sessionID, cmd)
        if (sessionID && (cmd.startsWith("gemini-web") || cmd.startsWith("gemini-mcp")) && cmd !== "gemini-web-off") {
          const safeKey = normalizeKey(sessionID)
          if (safeKey && Array.isArray(output?.parts)) {
            output.parts.unshift({ type: "text", text: `${MARKER_CTX} host_session_key="${safeKey}"\n` })
          }
        }
      },
      "chat.message": async (input: any, output: any) => {
        const sessionID = String(input?.sessionID || "")
        const txt = extractTextFromParts(output?.parts)
        if (sessionID && txt) lastTextBySession.set(sessionID, txt)
      },
      "experimental.chat.system.transform": async (input: any, output: any) => {
        const sessionID = String(input?.sessionID || "")
        const providerID = String(input?.model?.providerID || "")
        const userText = lastTextBySession.get(sessionID) || ""
        const cmdName = lastCmdBySession.get(sessionID) || ""
        const block = buildInstruction(sessionID, providerID, userText, cmdName)
        if (block) pushSystemBlock(output?.system, block)
        if (cmdName) lastCmdBySession.delete(sessionID)
      },
    }
  },
}

export default AgxRelayOpenCodePlugin
export { AgxRelayOpenCodePlugin }
'''


def _real_py_cmd() -> str:
    """Resolve real Python executable (avoids Windows uv/venv stub job-object issues)."""
    if sys.platform == "win32":
        base_exe = str(getattr(sys, "_base_executable", "") or "").strip()
        if base_exe and os.path.isfile(base_exe):
            return base_exe
        return sys.executable
    return shutil.which("python3") or sys.executable


def _resolve_agx_mcp_argv() -> list[str]:
    """Return `[command, *args]` to run `agx mcp-serve` reliably on the current OS."""
    if sys.platform == "win32":
        return [_real_py_cmd(), "-B", str(ga.get_self_entrypoint_path()), "mcp-serve"]
    agx_exe = shutil.which("agx") or str(Path.home() / ".local" / "bin" / "agx")
    return [agx_exe, "mcp-serve"]


def _merge_json_mcp_server(cfg_path: Path, server_name: str, entry: dict[str, Any]) -> bool:
    """Idempotently register `mcpServers.<server_name>` in a JSON config file without clobbering existing servers."""
    data: dict[str, Any] = {}
    if cfg_path.exists():
        raw = cfg_path.read_text(encoding="utf-8-sig").strip()
        if raw:
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"{cfg_path} top-level value is not a JSON object; aborted write.")
            data = loaded
    mcp_servers = data.get("mcpServers")
    if isinstance(mcp_servers, dict) and server_name in mcp_servers:
        return False
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if cfg_path.exists():
        mb._backup_file_0600(cfg_path, skip_if_exists=True)
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    mcp_servers[server_name] = entry
    mb._atomic_write_user_config(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600, enforce_mode=False)
    return True


def _build_generic_one_click_cmd_md(preset: dict[str, str], *, harness_label: str, fallback_key: str) -> str:
    clean_desc = _sanitize_single_line(i18n.tr(preset["short_desc"]))
    clean_menu = _sanitize_single_line(preset["menu_label"])
    return (
        "---\n"
        f"description: {json.dumps(clean_desc, ensure_ascii=False)}\n"
        "---\n\n"
        f"You are running inside {harness_label}. The agx MCP server (`agx`, tools `agx_*`) is the sticky Gemini Web relay.\n\n"
        f"1. Determine `session_key`: use your active session/conversation id if available, otherwise `{fallback_key}`.\n"
        "2. Call MCP tool `agx_mcp_model` with:\n"
        f"   `session_key=<session_key>, model={json.dumps(preset['model_arg'])}, effort={json.dumps(preset['effort'])}, relay_enabled=true`\n"
        "3. If no trailing task was provided, reply with one line:\n"
        f"   `Switched to {clean_menu} — sticky agx relay active for this conversation until /gemini-web-off.`\n"
        "4. Apply **Gemini Web-First Routing** on this task and subsequent turns until `/gemini-web-off` (to conserve host quota):\n"
        "   - **Gemini Web Relay Path (Default)** — route ALL substantive user requests (Q&A, explanations, code/UI/content edits, file/command/MCP tasks, analysis, audit, architecture, refactoring, builds, debugging, research) to Gemini Web; when in doubt, forward to Gemini Web:\n"
        "     - Workspace/code/command/MCP task -> call `agx_snapgent_run(prompt=<task>, cwd=<workspace>, session_key=<session_key>, include_global_mcps=true, max_steps=25, wait_seconds=35)`.\n"
        "     - Pure Q&A / text / analysis -> call `agx_relay_chat(prompt=<task>, session_key=<session_key>, wait_seconds=55)`.\n"
        "     - Poll `agx_task_status(task_id=..., wait_seconds=55)` until terminal.\n"
        "     - Orchestrator Verification & Triage: verify `verified_after_write=True` / `checks` and run a local syntax/test/HTTP check on modified files. Fix small localized issues on host and re-verify; escalate complex logic or multi-file bugs to Web `4 Neon` (`model=\"neon\", effort=\"high\"`) and re-verify.\n"
        "   - **Swarm Mode — natural-language swarm requests need NO slash command: act immediately when the user mentions swarm/parallel workers, parse the requested orchestrator yourself, call `agx_swarm_mode(session_key=<session_key>, mode=\"gemini_web\"|\"host\")` yourself when switching, and execute this turn (workers run on Gemini Web even when relay_enabled=false); two orchestrator options (default gemini_web):** (1) gemini_web: forward via `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=<session_key>, wait_seconds=35)` and poll `agx_task_status(task_id=..., wait_seconds=55)`; Gemini Web plans/summons/monitors/verifies workers (`swarm_coord` add/post/read_board/wait/model/kill/cancel), host final-verifies disk/runtime. (2) host: host orchestrates directly via `agx_swarm(action=\"add\", ...)`/`agx_swarm_post`/`agx_swarm_read_board`/`agx_swarm_wait`, then verifies.\n"
        "   - **Host Direct Exception (Narrow)** — handle directly on host (`✦ Host Direct (fast path)`) ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or when the user explicitly asks for the host.\n"
    )


def _build_generic_effort_cmd_md(*, harness_label: str, fallback_key: str) -> str:
    options = "\n".join(f"   - `{label}` -> `effort=\"{val}\"`" for val, label in RELAY_EFFORT_CHOICES)
    return (
        "---\n"
        'description: "Gemini Web · Choose thinking effort manually (auto/low/medium/high) without switching model"\n'
        "---\n\n"
        f"You are running inside {harness_label}. The agx MCP server (`agx`, tools `agx_*`) is the sticky Gemini Web relay.\n\n"
        f"1. Determine `session_key`: use your active session/conversation id if available, otherwise `{fallback_key}`.\n"
        "2. If no effort argument was provided, present a clean single-choice effort menu:\n"
        f"{options}\n"
        "3. Call MCP tool `agx_mcp_model` with `session_key=<session_key>, effort=<chosen>, relay_enabled=true`.\n"
        "4. If the response contains `routing_notices`, tell the user first that the requested model is not available on this account and which available model was auto-switched to; then confirm active model + effort in one line.\n"
    )


def _build_generic_off_cmd_md(*, fallback_key: str) -> str:
    return (
        "---\n"
        'description: "Disable the agx Gemini Web sticky relay for this session and return to the host model."\n'
        "---\n\n"
        f"Determine `session_key` (same id used to enable the relay, or `{fallback_key}`), call MCP tool `agx_mcp_model(session_key=<session_key>, relay_enabled=false)`, and reply:\n"
        "`Switched back to host model — agx relay off for this session.`\n"
    )


_CURSOR_STICKY_RULE_MDC = """---
description: Gemini Web-first routing and Orchestrator Verification protocol when /gemini-web-* is active in this chat
alwaysApply: true
---

If `/gemini-web-*` (or `agx_mcp_model(relay_enabled=true)`) was activated in this conversation and `/gemini-web-off` has NOT been invoked:
1. **Gemini Web Relay Path (Default):** To conserve host quota, forward ALL substantive user requests (Q&A, explanations, code/UI/content edits, commands, analysis, audit, refactoring, builds, debugging, research) via `agx` MCP (`agx_snapgent_run` for workspace/code/command/MCP tasks; `agx_relay_chat` for pure Q&A/text) using the same `session_key`, polling `agx_task_status(task_id=..., wait_seconds=55)` until terminal. When in doubt, forward to Gemini Web.
2. **Host Direct Exception (Narrow):** Handle directly on host (`✦ Host Direct (fast path)`) ONLY for truly trivial micro-actions (tiny typo/one-word tweak, simple status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or when the user explicitly asks to answer on the host.
3. **Orchestrator Verification & Triage:** Before presenting relayed work, verify `verified_after_write=True` / `checks` and run local syntax/test/HTTP checks; fix minor localized bugs on host or escalate complex failures to `model="neon", effort="high"`.
4. **Swarm Mode (two orchestrator options; default `gemini_web`, switch via `agx_swarm_mode(session_key=..., mode="gemini_web"|"host")` or honor explicit user choice):** (1) `gemini_web`: forward via `agx_swarm_orchestrate(prompt=<task + minimal context>, cwd=<workspace>, session_key=..., wait_seconds=35)` and poll `agx_task_status(task_id=..., wait_seconds=55)`; Gemini Web becomes orchestrator (plans, summons workers via `swarm_coord` add/post/read_board/wait/model/kill/cancel, monitors board, verifies, returns report); host only final-verifies disk/runtime. (2) `host`: host plans and monitors directly via `agx_swarm(action="add", ...)`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`, then verifies; Gemini Web workers only execute.
"""

_CODEX_MCP_BEGIN = "# --- agx-mcp-begin ---"
_CODEX_MCP_END = "# --- agx-mcp-end ---"


def _ensure_codex_mcp_server(codex_dir: Path | None = None, *, remove: bool = False) -> bool:
    c_dir = codex_dir or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cfg_path = c_dir / "config.toml"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    pat = re.compile(re.escape(_CODEX_MCP_BEGIN) + r".*?" + re.escape(_CODEX_MCP_END) + r"\n?", flags=re.DOTALL)
    cleaned = pat.sub("", existing)

    if remove:
        if cleaned == existing:
            return False
        mb._backup_file_0600(cfg_path, skip_if_exists=True)
        mb._atomic_write_user_config(cfg_path, cleaned.rstrip() + "\n", mode=0o600, enforce_mode=False)
        return True

    if "[mcp_servers.agx]" in cleaned:
        return False
    argv = _resolve_agx_mcp_argv()
    cmd_json = json.dumps(argv[0])
    args_json = json.dumps(argv[1:])
    block = (
        f"\n{_CODEX_MCP_BEGIN}\n"
        "[mcp_servers.agx]\n"
        f"command = {cmd_json}\n"
        f"args = {args_json}\n"
        "startup_timeout_sec = 30\n"
        f"{_CODEX_MCP_END}\n"
    )
    if cfg_path.exists():
        mb._backup_file_0600(cfg_path, skip_if_exists=True)
    else:
        c_dir.mkdir(parents=True, exist_ok=True)
    mb._atomic_write_user_config(cfg_path, cleaned.rstrip() + block, mode=0o600, enforce_mode=False)
    return True


def _prune_stale_relay_dropdowns(folder: Path, preset_slugs: set[str]) -> None:
    """删除上一轮账号模型遗留的 `gemini-web-<slug>.md` 下拉命令（保留本次预设与 auto/off）。"""
    if not folder.is_dir():
        return
    keep = {f"gemini-web-{slug}.md" for slug in preset_slugs} | {
        "gemini-web-auto.md",
        "gemini-web-off.md",
        "gemini-web-effort.md",
    }
    for v in SWARM_SLASH_VARIANTS:
        keep.add(f"gemini-web-{v['suffix']}.md")
        for slug in set(preset_slugs) | {"auto"}:
            keep.add(f"gemini-web-{slug}-{v['suffix']}.md")
    for p in folder.glob("gemini-web*.md"):
        if p.is_file() and p.name not in keep and _looks_like_agx_generated_md(p):
            try:
                p.unlink()
            except OSError:
                pass


def install_cursor_relay(*, cursor_dir: Path | None = None, state: dict[str, Any] | None = None) -> list[Path]:
    """Install Cursor `~/.cursor/commands/gemini-web*.md`, sticky rule, and `mcpServers.agx`."""
    cur_dir = cursor_dir or (Path.home() / ".cursor")
    cmds_dir = cur_dir / "commands"
    rules_dir = cur_dir / "rules"
    cmds_dir.mkdir(parents=True, exist_ok=True)
    rules_dir.mkdir(parents=True, exist_ok=True)

    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    _prune_stale_relay_dropdowns(cmds_dir, {p["slug"] for p in presets})
    written: list[Path] = []
    for p in presets:
        cp = cmds_dir / f"gemini-web-{p['slug']}.md"
        cp.write_text(_build_generic_one_click_cmd_md(p, harness_label="Cursor", fallback_key="<workspace>-cursor"), encoding="utf-8")
        written.append(cp)
    auto_preset = {
        "slug": "auto",
        "model_arg": "auto",
        "effort": "high",
        "menu_label": "Gemini Web · Auto (Flash Lite)",
        "short_desc": "Gemini Web · Auto (Flash Lite) — switch this session to the agx relay.",
    }
    ap_path = cmds_dir / "gemini-web-auto.md"
    ap_path.write_text(_build_generic_one_click_cmd_md(auto_preset, harness_label="Cursor", fallback_key="<workspace>-cursor"), encoding="utf-8")
    written.append(ap_path)
    off_p = cmds_dir / "gemini-web-off.md"
    off_p.write_text(_build_generic_off_cmd_md(fallback_key="<workspace>-cursor"), encoding="utf-8")
    written.append(off_p)
    effort_p = cmds_dir / "gemini-web-effort.md"
    effort_p.write_text(_build_generic_effort_cmd_md(harness_label="Cursor", fallback_key="<workspace>-cursor"), encoding="utf-8")
    written.append(effort_p)
    for spec in _swarm_command_specs(presets):
        cp = cmds_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_md(spec, harness_label="Cursor", fallback_key="<workspace>-cursor")):
            written.append(cp)
    rule_p = rules_dir / "agx-relay.mdc"
    rule_p.write_text(_CURSOR_STICKY_RULE_MDC, encoding="utf-8")
    written.append(rule_p)

    argv = _resolve_agx_mcp_argv()
    if _merge_json_mcp_server(cur_dir / "mcp.json", "agx", {"command": argv[0], "args": argv[1:]}):
        written.append(cur_dir / "mcp.json")
    return written


def uninstall_cursor_relay(*, cursor_dir: Path | None = None) -> list[Path]:
    cur_dir = cursor_dir or (Path.home() / ".cursor")
    removed: list[Path] = []
    for p in (cur_dir / "commands").glob("gemini-web*.md"):
        if p.is_file():
            p.unlink()
            removed.append(p)
    rule_p = cur_dir / "rules" / "agx-relay.mdc"
    if rule_p.is_file():
        rule_p.unlink()
        removed.append(rule_p)
    return removed


def install_codex_relay(*, codex_dir: Path | None = None, state: dict[str, Any] | None = None) -> list[Path]:
    """Install Codex CLI `~/.codex/prompts/gemini-web*.md` and `[mcp_servers.agx]` in `config.toml`."""
    c_dir = codex_dir or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    prompts_dir = c_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    _prune_stale_relay_dropdowns(prompts_dir, {p["slug"] for p in presets})
    written: list[Path] = []
    for p in presets:
        cp = prompts_dir / f"gemini-web-{p['slug']}.md"
        cp.write_text(_build_generic_one_click_cmd_md(p, harness_label="Codex CLI", fallback_key="<workspace>-codex"), encoding="utf-8")
        written.append(cp)
    auto_preset = {
        "slug": "auto",
        "model_arg": "auto",
        "effort": "high",
        "menu_label": "Gemini Web · Auto (Flash Lite)",
        "short_desc": "Gemini Web · Auto (Flash Lite) — switch this session to the agx relay.",
    }
    ap_path = prompts_dir / "gemini-web-auto.md"
    ap_path.write_text(_build_generic_one_click_cmd_md(auto_preset, harness_label="Codex CLI", fallback_key="<workspace>-codex"), encoding="utf-8")
    written.append(ap_path)
    off_p = prompts_dir / "gemini-web-off.md"
    off_p.write_text(_build_generic_off_cmd_md(fallback_key="<workspace>-codex"), encoding="utf-8")
    written.append(off_p)
    effort_p = prompts_dir / "gemini-web-effort.md"
    effort_p.write_text(_build_generic_effort_cmd_md(harness_label="Codex CLI", fallback_key="<workspace>-codex"), encoding="utf-8")
    written.append(effort_p)
    for spec in _swarm_command_specs(presets):
        cp = prompts_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_md(spec, harness_label="Codex CLI", fallback_key="<workspace>-codex")):
            written.append(cp)
    if _ensure_codex_mcp_server(c_dir, remove=False):
        written.append(c_dir / "config.toml")
    return written


def uninstall_codex_relay(*, codex_dir: Path | None = None) -> list[Path]:
    c_dir = codex_dir or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    removed: list[Path] = []
    for p in (c_dir / "prompts").glob("gemini-web*.md"):
        if p.is_file():
            p.unlink()
            removed.append(p)
    if _ensure_codex_mcp_server(c_dir, remove=True):
        removed.append(c_dir / "config.toml")
    return removed


def install_gemini_cli_relay(*, gemini_dir: Path | None = None, state: dict[str, Any] | None = None) -> list[Path]:
    g_dir = gemini_dir or (Path.home() / ".gemini")
    settings_p = g_dir / "settings.json"
    argv = _resolve_agx_mcp_argv()
    written: list[Path] = []
    if _merge_json_mcp_server(settings_p, "agx", {"command": argv[0], "args": argv[1:]}):
        written.append(settings_p)
    cmds_dir = g_dir / "commands"
    cmds_dir.mkdir(parents=True, exist_ok=True)
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    for spec in _swarm_command_specs(presets):
        cp = cmds_dir / f"{spec['cmd']}.toml"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_toml(spec)):
            written.append(cp)
    return written


def install_windsurf_relay(*, windsurf_dir: Path | None = None, state: dict[str, Any] | None = None) -> list[Path]:
    w_dir = windsurf_dir or (Path.home() / ".codeium" / "windsurf")
    written: list[Path] = []
    cfg_p = w_dir / "mcp_config.json"
    argv = _resolve_agx_mcp_argv()
    if _merge_json_mcp_server(cfg_p, "agx", {"command": argv[0], "args": argv[1:]}):
        written.append(cfg_p)
    wf_dir = w_dir / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    for spec in _swarm_command_specs(presets):
        cp = wf_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_md(spec, harness_label="Windsurf", fallback_key="<workspace>-windsurf")):
            written.append(cp)
    return written


def install_roo_relay(*, roo_dir: Path | None = None, state: dict[str, Any] | None = None) -> list[Path]:
    """Install Roo Code swarm slash commands (`~/.roo/commands/gemini-web-*`) and `mcpServers.agx`."""
    r_dir = roo_dir or (Path.home() / ".roo")
    cmds_dir = r_dir / "commands"
    cmds_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    for spec in _swarm_command_specs(presets):
        cp = cmds_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_md(spec, harness_label="Roo Code", fallback_key="<workspace>-roo")):
            written.append(cp)
    cfg_p = r_dir / "mcp_settings.json"
    argv = _resolve_agx_mcp_argv()
    if _merge_json_mcp_server(cfg_p, "agx", {"command": argv[0], "args": argv[1:]}):
        written.append(cfg_p)
    return written


def uninstall_roo_relay(*, roo_dir: Path | None = None) -> list[Path]:
    r_dir = roo_dir or (Path.home() / ".roo")
    removed: list[Path] = []
    cmds_dir = r_dir / "commands"
    if cmds_dir.is_dir():
        for p in cmds_dir.glob("gemini-web*.md"):
            if p.is_file():
                try:
                    if SWARM_CMD_MARKER not in p.read_text(encoding="utf-8", errors="ignore"):
                        continue
                    p.unlink()
                    removed.append(p)
                except OSError:
                    pass
    return removed


def _opencode_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "opencode"
    return Path.home() / ".config" / "opencode"


def install_opencode_relay(
    *,
    opencode_dir: Path | None = None,
    state: dict[str, Any] | None = None,
) -> list[Path]:
    """Install OpenCode `plugins/agx-relay.ts` and `commands/gemini-web-*.md` for sticky multi-turn relay."""
    oc_dir = opencode_dir or _opencode_config_dir()
    plugins_dir = oc_dir / "plugins"
    cmds_dir = oc_dir / "commands"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    cmds_dir.mkdir(parents=True, exist_ok=True)

    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    _prune_stale_relay_dropdowns(cmds_dir, {p["slug"] for p in presets})
    written: list[Path] = []

    plugin_p = plugins_dir / "agx-relay.ts"
    plugin_p.write_text(_OPENCODE_RELAY_PLUGIN_TS, encoding="utf-8")
    written.append(plugin_p)

    for p in presets:
        cmd_p = cmds_dir / f"gemini-web-{p['slug']}.md"
        cmd_p.write_text(_build_opencode_one_click_cmd_md(p), encoding="utf-8")
        written.append(cmd_p)

    auto_preset = {
        "slug": "auto",
        "model_arg": "auto",
        "effort": "high",
        "menu_label": "Gemini Web · Auto (Flash Lite)",
        "short_desc": "Gemini Web · Auto (Flash Lite) — switch this session to the agx relay and optionally forward the trailing task.",
    }
    auto_p = cmds_dir / "gemini-web-auto.md"
    auto_p.write_text(_build_opencode_one_click_cmd_md(auto_preset), encoding="utf-8")
    written.append(auto_p)

    off_p = cmds_dir / "gemini-web-off.md"
    off_p.write_text(_build_opencode_off_cmd_md(), encoding="utf-8")
    written.append(off_p)

    effort_p = cmds_dir / "gemini-web-effort.md"
    effort_p.write_text(_build_opencode_effort_cmd_md(), encoding="utf-8")
    written.append(effort_p)

    for spec in _swarm_command_specs(presets):
        cp = cmds_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(cp, _build_swarm_cmd_md(spec, harness_label="OpenCode", fallback_key="<workspace>-main", fmt="opencode")):
            written.append(cp)

    # Ensure `mcp.agx` exists in opencode.json / opencode.jsonc so any OpenCode install has agx tools ready
    oc_jsonc = oc_dir / "opencode.jsonc"
    oc_json = oc_dir / "opencode.json"
    has_agx_in_jsonc = False
    if oc_jsonc.is_file():
        try:
            has_agx_in_jsonc = bool(re.search(r'"agx"\s*:\s*\{[^}]*"mcp-serve"', oc_jsonc.read_text(encoding="utf-8-sig"), re.DOTALL))
        except OSError:
            has_agx_in_jsonc = False
    if not has_agx_in_jsonc:
        try:
            data: dict[str, Any] = {}
            if oc_json.is_file():
                raw = oc_json.read_text(encoding="utf-8-sig").strip()
                if raw:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        data = loaded
            mcp_obj = data.get("mcp")
            if not (isinstance(mcp_obj, dict) and "agx" in mcp_obj):
                if oc_json.is_file():
                    mb._backup_file_0600(oc_json, skip_if_exists=True)
                if not isinstance(mcp_obj, dict):
                    mcp_obj = {}
                    data["mcp"] = mcp_obj
                mcp_obj["agx"] = {
                    "type": "local",
                    "command": _resolve_agx_mcp_argv(),
                    "enabled": True,
                }
                mb._atomic_write_user_config(oc_json, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600, enforce_mode=False)
                written.append(oc_json)
        except Exception:  # noqa: BLE001
            pass
    return written


def uninstall_opencode_relay(*, opencode_dir: Path | None = None) -> list[Path]:
    oc_dir = opencode_dir or _opencode_config_dir()
    removed: list[Path] = []
    plugin_p = oc_dir / "plugins" / "agx-relay.ts"
    if plugin_p.is_file():
        plugin_p.unlink()
        removed.append(plugin_p)
    cmds_dir = oc_dir / "commands"
    if cmds_dir.is_dir():
        for p in cmds_dir.glob("gemini-web*.md"):
            if p.is_file():
                p.unlink()
                removed.append(p)
    return removed


def _plugin_staging_dir() -> Path:
    return ga.BASE_DIR / "plugins" / PLUGIN_NAME


def _build_agent_specs(presets: list[dict[str, str]]) -> list[tuple[str, str, str, str, str, bool]]:
    """返回 `(agent_name, description, pinned_model, pinned_effort, display_label, is_main_agent)`。"""
    top_label = presets[0]["display"] if presets else "Best Available"
    specs: list[tuple[str, str, str, str, str, bool]] = [
        (
            "gemini-web",
            f"Gemini Web · Dynamic Subagent Relay (ultra-low quota flash_lite forwarder; defaults to account best [{top_label}] with live model switching).",
            "",
            "",
            "Dynamic Session Model",
            True,
        ),
    ]
    for p in presets:
        specs.append((
            f"gemini-web-{p['slug']}",
            f"{p['menu_label']} — Ultra-low quota flash_lite Subagent forwarder with continuous remote Gemini Web context.",
            p["model_arg"],
            p["effort"],
            p["menu_label"],
            True,
        ))
    # 保留 `gemini-mcp` 兼容入口（支持已配置 `agy --agent gemini-mcp` 的脚本）
    specs.append((
        "gemini-mcp",
        "Gemini Web MCP Subagent Relay (compatible alias for `gemini-web`; supports live model switching and continuous remote context).",
        "",
        "",
        "Dynamic Session Model",
        True,
    ))
    return specs


def materialize_antigravity_plugin(
    out_dir: Path | None = None,
    *,
    state: dict[str, Any] | None = None,
    agy_model_tier: str = "flash_lite",
) -> Path:
    """生成通过 `agy plugin validate --strict` 校验的账号自适应 `agx-relay` 插件目录。"""
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    agent_specs = _build_agent_specs(presets)

    root = out_dir or _plugin_staging_dir()
    if root.exists():
        shutil.rmtree(root)
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "agents").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "gemini-web").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "gemini-web-off").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "gemini-web-effort").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "gemini-mcp").mkdir(parents=True, exist_ok=True)

    top_slug = presets[0]["slug"] if presets else "neon"
    suggested = [
        "/gemini-web",
        f"/gemini-web-{top_slug}-swarm-host-orchestrator",
        f"/gemini-web-{top_slug}-swarm-gemini-web-orchestrator",
    ]
    manifest = {
        "name": PLUGIN_NAME,
        "displayName": "AGX Gemini Web Subagent Selector",
        "version": PLUGIN_VERSION,
        "description": (
            "Pick Gemini Web models directly from `/` dropdown (`/gemini-web*`) or `/agents` (`gemini-web*`) "
            "and forward turns through an ultra-low-quota flash_lite Subagent."
        ),
        "logo": "assets/logo.svg",
        "author": {"name": "agx"},
        "suggestedPrompts": suggested,
    }
    (root / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (root / "assets" / "logo.svg").write_text(_PLUGIN_LOGO_SVG, encoding="utf-8")

    slash_bullets = "\n".join(f"- `/gemini-web-{p['slug']}` — {p['menu_label']}" for p in presets)
    (root / "README.md").write_text(
        "# AGX Gemini Web Subagent Selector\n\n"
        "Select Gemini Web models directly from the `/` dropdown or `/agents` picker while offloading all MCP polling to an isolated `flash_lite` Subagent:\n\n"
        "- `/gemini-web` — Interactive single-select popup for your account's Gemini Web models (with effort picker)\n"
        "- `/gemini-web-effort` — Manual thinking effort picker (auto / low / medium / high)\n"
        "- `/gemini-web-<model>-swarm-host-orchestrator` — Swarm with the host as orchestrator (`agx_swarm*`); Gemini Web workers execute\n"
        "- `/gemini-web-<model>-swarm-gemini-web-orchestrator` — Swarm with Gemini Web as orchestrator (`agx_swarm_orchestrate`); thin host\n"
        f"{slash_bullets}\n"
        "- `/gemini-web-off` — Disable Subagent forwarding and return to the host model\n",
        encoding="utf-8",
    )

    py_cmd = _real_py_cmd()
    if sys.platform == "win32":
        mcp_cfg = {
            "mcpServers": {
                "gemini": {
                    "command": py_cmd,
                    "args": ["-B", str(ga.get_self_entrypoint_path()), "mcp-serve"],
                }
            }
        }
    else:
        mcp_cfg = {
            "mcpServers": {
                "gemini": {
                    "command": py_cmd,
                    "args": ["-B", "${PLUGIN_ROOT}/scripts/mcp_entry.py"],
                }
            }
        }
    (root / "mcp_config.json").write_text(json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    hook_cmd = (
        subprocess.list2cmdline([py_cmd, "-B", "./scripts/pre_invocation.py"])
        if sys.platform == "win32"
        else f"{py_cmd} -B ./scripts/pre_invocation.py"
    )
    hooks_cfg = {
        "gemini-web-subagent-relay": {
            "enabled": True,
            "PreInvocation": [
                {
                    "type": "command",
                    "command": hook_cmd,
                    "timeout": 5,
                }
            ],
        }
    }
    (root / "hooks.json").write_text(json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    entry_py = root / "scripts" / "mcp_entry.py"
    entry_py.write_text(_MCP_ENTRY_SCRIPT, encoding="utf-8")
    os.chmod(entry_py, 0o755)

    hook_py = root / "scripts" / "pre_invocation.py"
    hook_py.write_text(_PRE_INVOCATION_SCRIPT, encoding="utf-8")
    os.chmod(hook_py, 0o755)

    for ag_name, ag_desc, p_mdl, p_eff, disp_lbl, is_main in agent_specs:
        (root / "agents" / f"{ag_name}.md").write_text(
            _build_antigravity_agent_md(
                ag_name,
                ag_desc,
                p_mdl,
                p_eff,
                disp_lbl,
                agy_model_tier=agy_model_tier,
                is_main_agent=is_main,
            ),
            encoding="utf-8",
        )

    (root / "skills" / "gemini-web" / "SKILL.md").write_text(_build_picker_skill_md(presets), encoding="utf-8")
    (root / "skills" / "gemini-web-off" / "SKILL.md").write_text(_build_gemini_web_off_skill_md(), encoding="utf-8")
    (root / "skills" / "gemini-web-effort" / "SKILL.md").write_text(_build_effort_skill_md(), encoding="utf-8")
    (root / "skills" / "gemini-mcp" / "SKILL.md").write_text(_build_gemini_mcp_compat_skill_md(), encoding="utf-8")
    for p in presets:
        s_dir = root / "skills" / f"gemini-web-{p['slug']}"
        s_dir.mkdir(parents=True, exist_ok=True)
        (s_dir / "SKILL.md").write_text(_build_one_click_model_skill_md(p), encoding="utf-8")
    for spec in _swarm_command_specs(presets):
        s_dir = root / "skills" / str(spec["cmd"])
        s_dir.mkdir(parents=True, exist_ok=True)
        (s_dir / "SKILL.md").write_text(
            _build_swarm_cmd_md(spec, harness_label="Antigravity", fallback_key="<workspace>-agy", fmt="antigravity"),
            encoding="utf-8",
        )

    return root


def install_antigravity_plugin(plugin_dir: Path, *, state: dict[str, Any] | None = None) -> tuple[bool, str]:
    """调用 `agy plugin validate --strict` 与 `agy plugin install` 安装插件（自动验证 `flash_lite` 支持）。"""
    agy_bin = mb._resolve_real_binary("agy")
    if not agy_bin:
        return False, i18n.tr(f"未在 PATH 中检测到 `agy` CLI；插件包已生成至 {plugin_dir}")

    val_proc = subprocess.run(
        [agy_bin, "plugin", "validate", "--strict", str(plugin_dir)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if val_proc.returncode != 0:
        detail_first = f"{val_proc.stdout or ''}\n{val_proc.stderr or ''}".strip()
        if "flash_lite" in detail_first or "invalid model" in detail_first.lower():
            # 若宿主 CLI 的静态 frontmatter 校验仅放行 `flash`（运行时 invoke_subagent 仍传 Model='flash_lite'），自动兼容重生成
            materialize_antigravity_plugin(plugin_dir, state=state, agy_model_tier="flash")
            val_proc = subprocess.run(
                [agy_bin, "plugin", "validate", "--strict", str(plugin_dir)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        if val_proc.returncode != 0:
            detail = f"{val_proc.stdout or ''}\n{val_proc.stderr or ''}".strip()
            return False, i18n.tr(f"插件严格校验未通过: {detail}")

    subprocess.run(
        [agy_bin, "plugin", "uninstall", PLUGIN_NAME],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    ins_proc = subprocess.run(
        [agy_bin, "plugin", "install", str(plugin_dir)],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if ins_proc.returncode != 0:
        detail = (ins_proc.stderr or ins_proc.stdout or "").strip()
        # Windows: if Antigravity holds files inside ~/.gemini/config/plugins/<name>, copy in-place instead of leaving the plugin directory half-moved.
        fallback_dst = Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME
        low_det = detail.lower()
        if sys.platform == "win32" and ("used by another process" in low_det or "being used" in low_det or "access is denied" in low_det):
            try:
                fallback_dst.mkdir(parents=True, exist_ok=True)
                shutil.copytree(plugin_dir, fallback_dst, dirs_exist_ok=True)
            except OSError as cp_exc:
                return False, i18n.tr(f"`agy plugin install` 失败: {detail} (in-place fallback error: {cp_exc})")
        else:
            return False, i18n.tr(f"`agy plugin install` 失败: {detail}")

    subprocess.run(
        [agy_bin, "plugin", "enable", PLUGIN_NAME],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    presets = build_account_relay_presets(state)
    slash_list = ", ".join([f"`/gemini-web-{p['slug']}`" for p in presets] + ["`/gemini-web`", "`/gemini-web-off`"])
    return True, i18n.tr(f"已安装并启用 Antigravity 插件 `{PLUGIN_NAME}`（下拉直选: {slash_list} · 底层走轻量 Subagent 转发）")


def uninstall_antigravity_plugin() -> tuple[bool, str]:
    agy_bin = mb._resolve_real_binary("agy")
    if not agy_bin:
        return False, i18n.tr("未在 PATH 中检测到 `agy` CLI。")
    proc = subprocess.run(
        [agy_bin, "plugin", "uninstall", PLUGIN_NAME],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode == 0:
        return True, i18n.tr(f"已从 Antigravity 卸载插件 `{PLUGIN_NAME}`。")
    return False, (proc.stderr or proc.stdout or i18n.tr("插件未安装")).strip()


def _cleanup_legacy_claude_files(agents_dir: Path, cmds_dir: Path) -> None:
    for old_p in (*agents_dir.glob("gemini-mcp*.md"), *agents_dir.glob("gemini-web*.md")):
        if not _looks_like_agx_generated_md(old_p):
            continue
        try:
            old_p.unlink()
        except OSError:
            pass
    for old_c in (*cmds_dir.glob("gemini-mcp*.md"), *cmds_dir.glob("gemini-web*.md")):
        if not _looks_like_agx_generated_md(old_c):
            continue
        try:
            old_c.unlink()
        except OSError:
            pass


_CLAUDE_HOOK_SCRIPT_NAME = "agx_gemini_web_hook.py"


def _merge_claude_user_prompt_hook(settings_path: Path, hook_script_path: Path, *, remove: bool = False) -> bool:
    """非破坏性合并或移除 Claude Code `settings.json` 中的 `UserPromptSubmit` 转发钩子。"""
    if not settings_path.exists() and remove:
        return False
    data: dict[str, Any] = {}
    if settings_path.exists():
        raw = settings_path.read_text(encoding="utf-8").strip()
        if raw:
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"{settings_path} 顶层不是 JSON 对象，已中止写入。")
            data = loaded

    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, dict):
        if remove:
            return False
        hooks_obj = {}
        data["hooks"] = hooks_obj

    ups_list = hooks_obj.get("UserPromptSubmit")
    if not isinstance(ups_list, list):
        if remove:
            return False
        ups_list = []

    def _is_agx_entry(item: Any) -> bool:
        return isinstance(item, dict) and _CLAUDE_HOOK_SCRIPT_NAME in json.dumps(item, ensure_ascii=False)

    filtered = [item for item in ups_list if not _is_agx_entry(item)]
    if remove:
        if len(filtered) == len(ups_list):
            return False
        if filtered:
            hooks_obj["UserPromptSubmit"] = filtered
        else:
            hooks_obj.pop("UserPromptSubmit", None)
        if not hooks_obj:
            data.pop("hooks", None)
        mb._atomic_write_user_config(settings_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600, enforce_mode=False)
        return True

    had_agx = len(filtered) != len(ups_list)
    mb._backup_file_0600(settings_path, skip_if_exists=had_agx)
    cmd_str = (
        subprocess.list2cmdline([_real_py_cmd(), "-B", str(hook_script_path)])
        if sys.platform == "win32"
        else f"python3 -B {ga.shlex.quote(str(hook_script_path))}"
    )
    filtered.append({"hooks": [{"type": "command", "command": cmd_str}]})
    hooks_obj["UserPromptSubmit"] = filtered
    mb._atomic_write_user_config(settings_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600, enforce_mode=False)
    return True


def install_claude_code_agents(
    *,
    claude_home: Path | None = None,
    claude_json_path: Path | None = None,
    claude_settings_path: Path | None = None,
    merge_mcp: bool = True,
    state: dict[str, Any] | None = None,
    refresh_assets_only: bool = False,
) -> list[Path]:
    """为 Claude Code 安装 `haiku` 轻量 Subagent (`gemini-web*.md`)、下拉斜杠命令与 `UserPromptSubmit` 持久转发钩子。"""
    st = _load_effective_relay_state(state)
    presets = build_account_relay_presets(st)
    agent_specs = _build_agent_specs(presets)

    c_dir = claude_home or (Path.home() / ".claude")
    agents_dir = c_dir / "agents"
    cmds_dir = c_dir / "commands"
    hooks_dir = c_dir / "hooks"
    agents_dir.mkdir(parents=True, exist_ok=True)
    cmds_dir.mkdir(parents=True, exist_ok=True)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_legacy_claude_files(agents_dir, cmds_dir)

    written: list[Path] = []
    for ag_name, ag_desc, p_mdl, p_eff, disp_lbl, _is_main in agent_specs:
        p = agents_dir / f"{ag_name}.md"
        mb._atomic_write_user_config(
            p,
            _build_claude_agent_md(ag_name, _sanitize_single_line(ag_desc), p_mdl, p_eff, _sanitize_single_line(disp_lbl)),
            mode=0o644,
            enforce_mode=False,
        )
        written.append(p)

    picker_cmd = cmds_dir / "gemini-web.md"
    mb._atomic_write_user_config(
        picker_cmd,
        _build_claude_picker_cmd_md(presets),
        mode=0o644,
        enforce_mode=False,
    )
    written.append(picker_cmd)

    for p in presets:
        cp = cmds_dir / f"gemini-web-{p['slug']}.md"
        mb._atomic_write_user_config(
            cp,
            _build_claude_one_click_cmd_md(p),
            mode=0o644,
            enforce_mode=False,
        )
        written.append(cp)

    off_cmd = cmds_dir / "gemini-web-off.md"
    mb._atomic_write_user_config(
        off_cmd,
        _build_claude_off_cmd_md(),
        mode=0o644,
        enforce_mode=False,
    )
    written.append(off_cmd)

    effort_cmd = cmds_dir / "gemini-web-effort.md"
    mb._atomic_write_user_config(
        effort_cmd,
        _build_claude_effort_cmd_md(),
        mode=0o644,
        enforce_mode=False,
    )
    written.append(effort_cmd)

    for spec in _swarm_command_specs(presets):
        cp = cmds_dir / f"{spec['cmd']}.md"
        if _write_swarm_cmd_file(
            cp,
            _build_swarm_cmd_md(
                spec,
                harness_label="Claude Code",
                fallback_key="<workspace-folder-name>-claude",
                fmt="claude",
            ),
        ):
            written.append(cp)

    if refresh_assets_only:
        return written

    hook_script_p = hooks_dir / _CLAUDE_HOOK_SCRIPT_NAME
    mb._atomic_write_user_config(hook_script_p, _PRE_INVOCATION_SCRIPT, mode=0o755, enforce_mode=True)
    written.append(hook_script_p)

    c_settings = claude_settings_path or (c_dir / "settings.json")
    _merge_claude_user_prompt_hook(c_settings, hook_script_p, remove=False)
    written.append(c_settings)

    if merge_mcp:
        cj = claude_json_path or (Path.home() / ".claude.json")
        data: dict[str, Any] = {}
        if cj.exists():
            raw = cj.read_text(encoding="utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if not isinstance(loaded, dict):
                    raise ValueError(f"{cj} 顶层不是 JSON 对象，已中止写入以保护原文件。")
                data = loaded
        mcp_servers = data.get("mcpServers")
        already = isinstance(mcp_servers, dict) and "agx" in mcp_servers
        if not already:
            mb._backup_file_0600(cj, skip_if_exists=True)
            if not isinstance(mcp_servers, dict):
                mcp_servers = {}
                data["mcpServers"] = mcp_servers
            mcp_argv = _resolve_agx_mcp_argv()
            mcp_servers["agx"] = {"command": mcp_argv[0], "args": mcp_argv[1:]}
            mb._atomic_write_user_config(cj, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600, enforce_mode=True)
            written.append(cj)

    return written


def uninstall_claude_code_agents(
    *,
    claude_home: Path | None = None,
    claude_settings_path: Path | None = None,
) -> list[Path]:
    c_dir = claude_home or (Path.home() / ".claude")
    removed: list[Path] = []
    for folder in (c_dir / "agents", c_dir / "commands"):
        if not folder.is_dir():
            continue
        for pat in ("gemini-web*.md", "gemini-mcp*.md"):
            for p in folder.glob(pat):
                if p.is_file():
                    p.unlink()
                    removed.append(p)
    hook_script_p = c_dir / "hooks" / _CLAUDE_HOOK_SCRIPT_NAME
    if hook_script_p.is_file():
        hook_script_p.unlink()
        removed.append(hook_script_p)
    c_settings = claude_settings_path or (c_dir / "settings.json")
    try:
        if _merge_claude_user_prompt_hook(c_settings, hook_script_p, remove=True):
            removed.append(c_settings)
    except Exception:  # noqa: BLE001
        pass
    return removed


def _mirror_generated_plugin_dir(src: Path, dst: Path) -> None:
    """将重新生成的插件文件同步到已安装插件目录，并清理上一轮模型遗留的生成项（不碰其他插件文件）。"""
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "agents").mkdir(parents=True, exist_ok=True)
    (dst / "skills").mkdir(parents=True, exist_ok=True)
    src_agents = {p.name for p in (src / "agents").glob("gemini-web*.md") if p.is_file()}
    for p in (dst / "agents").glob("gemini-web*.md"):
        if p.is_file() and p.name not in src_agents:
            try:
                p.unlink()
            except OSError:
                pass
    src_skills = {p.name for p in (src / "skills").iterdir() if p.is_dir() and p.name.startswith("gemini-web")}
    for p in (dst / "skills").iterdir():
        if p.is_dir() and p.name.startswith("gemini-web") and p.name not in src_skills:
            shutil.rmtree(p, ignore_errors=True)
    for root, _dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        target_dir = dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for fn in files:
            try:
                shutil.copy2(Path(root) / fn, target_dir / fn)
            except OSError:
                pass


def refresh_installed_relay_assets(state: dict[str, Any] | None = None) -> list[str]:
    """仅刷新已经安装过 `/gemini-web*` 资产的宿主插件/命令（不会给未安装的宿主新建文件）。"""
    st = _load_effective_relay_state(state)
    updated: list[str] = []
    home = Path.home()
    agy_dir = home / ".gemini" / "config" / "plugins" / PLUGIN_NAME
    if (agy_dir / "plugin.json").is_file():
        try:
            src = materialize_antigravity_plugin(state=st)
            _mirror_generated_plugin_dir(src, agy_dir)
            updated.append("Antigravity")
        except Exception:  # noqa: BLE001
            pass
    if (home / ".claude" / "commands" / "gemini-web.md").is_file():
        try:
            install_claude_code_agents(merge_mcp=False, state=st, refresh_assets_only=True)
            hook_p = home / ".claude" / "hooks" / _CLAUDE_HOOK_SCRIPT_NAME
            if hook_p.is_file():
                mb._atomic_write_user_config(hook_p, _PRE_INVOCATION_SCRIPT, mode=0o755, enforce_mode=True)
            updated.append("Claude Code")
        except Exception:  # noqa: BLE001
            pass
    oc_dir = _opencode_config_dir()
    oc_commands_dir = oc_dir / "commands"
    oc_installed = (oc_dir / "plugins" / "agx-relay.ts").is_file() or any(oc_commands_dir.glob("gemini-web*.md"))
    if oc_installed:
        try:
            install_opencode_relay(state=st)
            updated.append("OpenCode")
        except Exception:  # noqa: BLE001
            pass
    codex_dir = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    codex_prompts = codex_dir / "prompts"
    if codex_prompts.is_dir() and any(codex_prompts.glob("gemini-web*.md")):
        try:
            install_codex_relay(codex_dir=codex_dir, state=st)
            updated.append("Codex CLI")
        except Exception:  # noqa: BLE001
            pass
    cursor_dir = home / ".cursor"
    cursor_cmds = cursor_dir / "commands"
    if cursor_cmds.is_dir() and any(cursor_cmds.glob("gemini-web*.md")):
        try:
            install_cursor_relay(cursor_dir=cursor_dir, state=st)
            updated.append("Cursor")
        except Exception:  # noqa: BLE001
            pass
    gemini_dir = home / ".gemini"
    gemini_cmds = gemini_dir / "commands"
    if gemini_cmds.is_dir() and any(gemini_cmds.glob("gemini-web*.toml")):
        try:
            install_gemini_cli_relay(gemini_dir=gemini_dir, state=st)
            updated.append("Gemini CLI")
        except Exception:  # noqa: BLE001
            pass
    windsurf_dir = home / ".codeium" / "windsurf"
    windsurf_wf = windsurf_dir / "workflows"
    if windsurf_wf.is_dir() and any(windsurf_wf.glob("gemini-web*.md")):
        try:
            install_windsurf_relay(windsurf_dir=windsurf_dir, state=st)
            updated.append("Windsurf")
        except Exception:  # noqa: BLE001
            pass
    roo_dir = home / ".roo"
    roo_cmds = roo_dir / "commands"
    if roo_cmds.is_dir() and any(roo_cmds.glob("gemini-web*.md")):
        try:
            install_roo_relay(roo_dir=roo_dir, state=st)
            updated.append("Roo Code")
        except Exception:  # noqa: BLE001
            pass
    return updated


def _cmd_mcp_agent(args: argparse.Namespace) -> int:
    pal = ga.get_palette(args)
    action = args.agent_action
    target = args.target
    state = _load_effective_relay_state()
    presets = build_account_relay_presets(state)

    if action == "build":
        out_p = Path(args.output).expanduser().resolve() if args.output else None
        built = materialize_antigravity_plugin(out_p, state=state)
        print(pal.ok(f"✓ 已按当前账号可用模型生成插件包目录: {built}"))
        return 0

    if action == "install":
        ok_any = False
        if target in ("all", "agy"):
            p_dir = materialize_antigravity_plugin(state=state)
            ok, msg = install_antigravity_plugin(p_dir, state=state)
            if ok:
                print(pal.ok(f"✓ {msg}"))
                ok_any = True
            elif target == "agy":
                print(pal.error(msg), file=sys.stderr)
                return 1
            else:
                print(pal.warn(f"• Antigravity: {msg}"))

        if target in ("all", "claude"):
            try:
                files = install_claude_code_agents(merge_mcp=not bool(args.no_mcp_merge), state=state)
                print(pal.ok(f"✓ 已为 Claude Code 安装 `gemini-web*` Subagent 与下拉斜杠菜单 ({len(files)} 个文件)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "claude":
                    print(pal.error(f"Claude Code 安装失败: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Claude Code: {exc}"))

        if target in ("all", "opencode") and (target == "opencode" or _opencode_config_dir().is_dir()):
            try:
                oc_files = install_opencode_relay(state=state)
                print(pal.ok(f"✓ Installed OpenCode persistent relay plugin & slash commands ({len(oc_files)} files)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "opencode":
                    print(pal.error(f"OpenCode relay install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• OpenCode: {exc}"))

        codex_dir = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        if target == "codex" or (target == "all" and codex_dir.is_dir()):
            try:
                cx_files = install_codex_relay(codex_dir=codex_dir, state=state)
                print(pal.ok(f"✓ Installed Codex CLI prompts & `[mcp_servers.agx]` ({len(cx_files)} files)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "codex":
                    print(pal.error(f"Codex relay install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Codex: {exc}"))

        cursor_dir = Path.home() / ".cursor"
        if target == "cursor" or (target == "all" and cursor_dir.is_dir()):
            try:
                cr_files = install_cursor_relay(cursor_dir=cursor_dir, state=state)
                print(pal.ok(f"✓ Installed Cursor commands, sticky rule & `mcpServers.agx` ({len(cr_files)} files)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "cursor":
                    print(pal.error(f"Cursor relay install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Cursor: {exc}"))

        gemini_settings = Path.home() / ".gemini" / "settings.json"
        if target == "gemini" or (target == "all" and gemini_settings.is_file()):
            try:
                gm_files = install_gemini_cli_relay(gemini_dir=Path.home() / ".gemini", state=state)
                if gm_files or target == "gemini":
                    print(pal.ok(f"✓ Configured Gemini CLI `mcpServers.agx` + swarm slash commands ({len(gm_files)} updated)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "gemini":
                    print(pal.error(f"Gemini CLI install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Gemini CLI: {exc}"))

        windsurf_dir = Path.home() / ".codeium" / "windsurf"
        if target == "windsurf" or (target == "all" and windsurf_dir.is_dir()):
            try:
                ws_files = install_windsurf_relay(windsurf_dir=windsurf_dir, state=state)
                if ws_files or target == "windsurf":
                    print(pal.ok(f"✓ Configured Windsurf `mcpServers.agx` + swarm workflows ({len(ws_files)} updated)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "windsurf":
                    print(pal.error(f"Windsurf install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Windsurf: {exc}"))

        roo_dir = Path.home() / ".roo"
        if target == "roo" or (target == "all" and roo_dir.is_dir()):
            try:
                roo_files = install_roo_relay(roo_dir=roo_dir, state=state)
                print(pal.ok(f"✓ Installed Roo Code swarm slash commands & `mcpServers.agx` ({len(roo_files)} files)"))
                ok_any = True
            except Exception as exc:  # noqa: BLE001
                if target == "roo":
                    print(pal.error(f"Roo Code relay install failed: {exc}"), file=sys.stderr)
                    return 1
                print(pal.warn(f"• Roo Code: {exc}"))

        print("")
        print(pal.header("使用方式（下拉直选当前账号网页模型 + 轻量 Subagent 极省配额转发）"))
        print(i18n.tr("  1. 在聊天框输入 `/gemini-web` 直接从下拉列表中点选（零参数回车即切换）："))
        print(i18n.tr("     • `/gemini-web`              弹出交互单选菜单，上下键点选网页版模型或关闭转发"))
        for p in presets:
            cmd_col = f"`/gemini-web-{p['slug']}`"
            print(i18n.tr(f"     • {cmd_col:26s} 一键切换为 {p['menu_label']} (flash_lite Subagent 转发)"))
        print(i18n.tr("     • `/gemini-web-off`          关闭 Subagent 转发，恢复宿主原有模型直接回答"))
        print(i18n.tr("  2. 或在 `/agents` 选择器中直接选 `gemini-web`（支持会话中途随时切模型，远端上下文不断连）"))
        print(i18n.tr("  3. Swarm slash commands (all harnesses): `/gemini-web-<model>-swarm-host-orchestrator` (host orchestrates) and `/gemini-web-<model>-swarm-gemini-web-orchestrator` (Gemini Web orchestrates); dynamic variants `/gemini-web-swarm-host-orchestrator` and `/gemini-web-swarm-gemini-web-orchestrator`."))
        return 0 if ok_any else 1

    if action == "uninstall":
        if target in ("all", "agy"):
            ok, msg = uninstall_antigravity_plugin()
            print(pal.ok(f"✓ {msg}") if ok else pal.meta(f"• Antigravity: {msg}"))
        if target in ("all", "claude"):
            removed = uninstall_claude_code_agents()
            print(pal.ok(f"✓ 已移除 Claude Code `gemini-web*` / `gemini-mcp*` 文件 ({len(removed)} 个)"))
        if target in ("all", "opencode"):
            removed_oc = uninstall_opencode_relay()
            print(pal.ok(f"✓ Removed OpenCode `agx-relay` files ({len(removed_oc)})"))
        if target in ("all", "codex"):
            removed_cx = uninstall_codex_relay()
            print(pal.ok(f"✓ Removed Codex `agx-relay` files ({len(removed_cx)})"))
        if target in ("all", "cursor"):
            removed_cr = uninstall_cursor_relay()
            print(pal.ok(f"✓ Removed Cursor `agx-relay` files ({len(removed_cr)})"))
        if target in ("all", "roo"):
            removed_roo = uninstall_roo_relay()
            print(pal.ok(f"✓ Removed Roo Code swarm slash commands ({len(removed_roo)})"))
        return 0

    # status
    p_dir = _plugin_staging_dir()
    print(pal.header("agx Gemini Web Subagent 转发器状态"))
    agy_bin = mb._resolve_real_binary("agy")
    if agy_bin:
        proc = subprocess.run([agy_bin, "plugin", "list"], capture_output=True, text=True, timeout=10, check=False)
        out_txt = proc.stdout or ""
        matched_line = next((ln for ln in out_txt.splitlines() if PLUGIN_NAME in ln), "")
        if not matched_line:
            st_badge = pal.warn("未安装")
        elif "disabled" in matched_line.lower():
            st_badge = pal.warn("已安装但已禁用 (运行 `agy plugin enable agx-relay` 启用)")
        else:
            st_badge = pal.ok("已安装并启用")
        print(i18n.tr(f"Antigravity 插件 (`{PLUGIN_NAME}`): {st_badge} (本地模板: {p_dir})"))
    else:
        print(i18n.tr(f"Antigravity CLI: {pal.meta('未检测到')}"))
    c_agent = Path.home() / ".claude" / "agents" / "gemini-web.md"
    print(i18n.tr(f"Claude Code Subagent (`gemini-web`): {pal.ok('已安装') if c_agent.is_file() else pal.warn('未安装')} ({c_agent})"))
    print(i18n.tr(f"当前账号动态生成下拉项: {', '.join('/gemini-web-' + p['slug'] for p in presets)}"))
    return 0


def register_mcp_agent_subparser(
    subparsers: argparse._SubParsersAction[Any],
    add_color_fn: Callable[[argparse.ArgumentParser], None],
) -> None:
    """向主 CLI 注册 `mcp-agent` 子命令。"""
    p_ma = subparsers.add_parser(
        "mcp-agent",
        allow_abbrev=False,
        help="按当前账号可用模型生成并安装 `/gemini-web*` 下拉直选菜单与 `flash_lite` Subagent 省配额转发插件",
    )
    p_ma.add_argument(
        "agent_action",
        nargs="?",
        default="status",
        choices=("install", "uninstall", "status", "build"),
        help="执行动作: install(安装) / uninstall(卸载) / status(状态) / build(仅导出插件目录)",
    )
    p_ma.add_argument(
        "--target",
        choices=("all", "agy", "claude", "opencode", "codex", "cursor", "gemini", "windsurf", "roo"),
        default="all",
        help="Target host harness (default: all auto-detected harnesses)",
    )
    p_ma.add_argument("--output", default="", help="配合 build 指定插件输出目录")
    p_ma.add_argument("--no-mcp-merge", action="store_true", help="安装 Claude Code Agent 时不修改 ~/.claude.json")
    add_color_fn(p_ma)
    p_ma.set_defaults(func=_cmd_mcp_agent)
