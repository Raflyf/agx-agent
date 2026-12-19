<div align="center">
  <img src="assets/logo.svg" width="84" height="84" alt="agx-agent logo" />
  <br/>
  <h1>agx-agent</h1>
  <p><strong>Autonomous Gemini Web Agent + Local MCP &amp; Workspace Bridge</strong></p>
  <p>Connect your Google Gemini Web session (<code>4 Neon</code>, <code>Helium</code>, <code>4 Hydrogen</code>, <code>4 Carbon</code>) to local workspace tools, MCP servers (<code>snapgentV4</code>, <code>context7</code>, <code>scrapling</code>, <code>context-mode</code>, <code>serena</code>, <code>fast</code>), global rules/skills, Antigravity/Claude Code subagent relays, and a Tri-Protocol Gateway.</p>
</div>

---

## What `agx-agent` Adds Over Upstream `xsser/agx`

1. **Autonomous Tool-Calling Bridge (`agx snapgent` &amp; MCP `agx_snapgent_run`)**
   - Gemini Web executes file reads, edits, writes, searches, and shell commands directly instead of dumping raw code blocks back to your IDE host (cutting host token usage sharply—the host receives only a concise summary to verify).
   - **Auto-adapts to any machine:**
     - Automatically connects to [`snapgentV4`](https://github.com/Raflyf/snapgent-connector-rebuild) (`vscode_mcp.exe`) if present (`--config`, `AGX_SNAPGENT_CONFIG`, current/sibling directory, `%USERPROFILE%`, or annotated next to the packaged `bin/agx` zipapp), enabling full `C:/` &amp; `D:/` reads (`ZS_ALLOW_DISK_READS=1`) and 28 workspace/git/command tools.
     - Automatically falls back to a built-in Python stdlib `local` toolset (`read_file`, `write_file`, `edit_file`, `list_dir`, `search_files`, `run_command`) on fresh devices without `snapgentV4`.
   - **Multi-Harness Global Discovery:** Automatically discovers stdio &amp; Streamable HTTP MCP servers (`context7`, `scrapling`, `context-mode`, `serena`, `blender`, `fast`, etc.), rules (`~/.gemini/config/AGENTS.md`, `~/.gemini/GEMINI.md`, `~/.claude/CLAUDE.md`, `<cwd>/AGENTS.md`), and skills (`~/.gemini/config/skills/`, `~/.gemini/antigravity/skills/`, `~/.claude/skills/`, `~/.agents/skills/`, `<cwd>/.agents/skills/`, and installed plugins).
   - **Resilient Tool Loop:** Uses clean fenced ```` ```json ```` command blocks, detects truncated/unclosed tool calls for automatic recovery, unwraps rewritten localhost URLs, and restarts hung MCP subprocesses automatically after timeouts. When an `agx_snapgent_run` resumes an existing Gemini Web conversation (including one created by ordinary relay chat), the local tool catalog and fenced-command bridge contract are re-injected on the first turn so snapgent tool use is never silently skipped.

2. **First-Class Windows Support &amp; Installer (`install.ps1`)**
   - One-command PowerShell setup (`.\install.ps1`) creating `.venv`, installing optional TUI packages (`prompt-toolkit`, `pygments`, `wcwidth`), building `bin\agx` if missing, installing `%USERPROFILE%\.local\bin\agx.cmd`, and updating User `PATH`.
   - Fixed Windows `.venv` worker PID/create-time tracking in `src/mcp_server.py` (eliminates false `"Background worker process exited unexpectedly"` errors).
   - Fixed `agx mcp-agent install` on Windows (`sys.executable` + `subprocess.list2cmdline` instead of the Microsoft Store `python3` stub or POSIX `shlex.quote`).

3. **Adaptive Long-Poll &amp; Token-Saving Relay**
   - Raised `MAX_WAIT_SECONDS` from `25s` to `55s` for `agx_task_status` and added adaptive `schedule` backoff in `agx-relay` subagents (`35s` -> `55s` / `60s` sleep) to avoid rapid polling turns during long coding generations.

4. **Gemini Web Swarm Mode (two selectable orchestrators: `gemini_web` default or `host`)**
   - Antigravity `/swarm` semantics on top of the Gemini Web relay. Natural-language requests work with no slash command: say `pakai swarm di Gemini Web dengan orkestrator host: <task>` or `pakai swarm: <task>` and the host agent switches mode + executes the swarm itself. Per-session preference is read/set via `agx_swarm_mode(session_key=..., mode="gemini_web"|"host")` (also echoed as `swarm_orchestrator` in `agx_mcp_model`).
   - `gemini_web` (default, **thin host**): the host only forwards the task via `agx_swarm_orchestrate` and later verifies the final result on disk/runtime; **Gemini Web itself becomes the orchestrator** — it plans the split, summons multiple independent Gemini Web workers (each with its own remote conversation and local workspace/MCP tools), monitors the shared board, and verifies worker output before returning one report.
   - `host`: the host itself orchestrates directly through `agx_swarm` / `agx_swarm_post` / `agx_swarm_read_board` / `agx_swarm_wait`; Gemini Web workers only execute the slices.
   - Workers coordinate through `swarm_coord` tools (`add` / `post` / `read_board` / `wait` / `model` / `kill` / `cancel`) and a shared append-only board with `@name` / `@all` mention wakeups. Waiting workers cost nothing until named, agent-to-agent collaboration uses `swarm__post_message` / `swarm__read_board` / `swarm__list_agents`, and every worker round is bounded (`max_rounds`, `max_steps`) with a thread-pool cap (`max_concurrency`, default 3, max 8). `kill` is permanent; `cancel` stops the detached worker and all members.
   - Host control tools `agx_swarm` (`status` / `models` / `add` / `model` / `kill` / `title` / `cancel`), `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait` remain available for explicit inspection/manual control. State lives under `~/.config/agx/mcp_swarms/`.

---

## Quick Start

### Windows (PowerShell)

```powershell
git clone https://github.com/Raflyf/agx-agent.git
cd agx-agent
.\install.ps1
```

### macOS / Linux

```bash
git clone https://github.com/Raflyf/agx-agent.git
cd agx-agent
./install.sh
```

### 1. Authenticate Your Google Account

- **Windows (recommended):** Open `https://gemini.google.com` in Chrome, press `F12` -> **Network** -> reload -> right-click a request -> **Copy as cURL**, then run:
  ```powershell
  agx login --clipboard --wait
  ```
- **macOS / Linux (auto Chrome scan) or interactive CDP:**
  ```bash
  agx login                 # macOS/Linux local Chromium scan
  agx login --cdp-login     # Dedicated interactive CDP browser window
  ```
- Verify session and live models:
  ```bash
  agx status
  agx models
  ```

### 2. Run Autonomous Agent Mode (`agx snapgent`)

Let Gemini Web inspect files, apply edits, run verification commands, and report back concisely:

```powershell
agx snapgent --cwd D:\path\to\project "Inspect the repo, fix the failing tests, and verify with pytest"
```

Useful flags:
- `--cwd <path>`: Target workspace directory (write operations stay contained here; disk reads work across `C:/` and `D:/`).
- `-m neon|helium|hydrogen|auto`: Override active Gemini Web model.
- `-c <c_xxx>`: Resume an existing Gemini Web conversation ID.
- `--max-steps 25`: Max tool-calling rounds (default `15`).
- `--all-global-mcps`: Also load global/plugin MCP configs from `~/.gemini/config/`, `~/.gemini/antigravity/`, `~/.claude.json`.
- `--all-mcps` / `--mcp <name>`: Enable extra servers from `snapgent` `config.json` (e.g. `figcraft`, `rea`, `word`).
- `--config <path>`: Explicit path to `snapgent` `config.json` (or set env `AGX_SNAPGENT_CONFIG`).

### 3. Gemini Web Swarm Mode (`agx_swarm_mode` + `agx_swarm_orchestrate`)

**Natural language works directly — no slash command or special syntax needed.** Just mention `swarm` (and optionally the orchestrator) in a normal request, and the host agent will switch the mode itself and run the swarm in the same turn, even when relay routing is off:

- `pakai swarm di Gemini Web dengan orkestrator host: <task>` -> host sets `mode="host"` and orchestrates directly via `agx_swarm` / `agx_swarm_post` / `agx_swarm_read_board` / `agx_swarm_wait`.
- `pakai swarm, orkestrator Gemini Web: <task>` or just `pakai swarm: <task>` -> host sets/keeps `mode="gemini_web"` and forwards via `agx_swarm_orchestrate`.

Swarm mode offers two orchestrator choices per session (default `gemini_web`); inspect or switch manually any time (optional):

```text
agx_swarm_mode(session_key="<host session>")                          # query current mode
agx_swarm_mode(session_key="<host session>", mode="host")             # host orchestrates directly
agx_swarm_mode(session_key="<host session>", mode="gemini_web")       # Gemini Web orchestrates (default)
```

**Option A — `gemini_web` (default, thin host):** forward the task once, let **Gemini Web act as the orchestrator** (plan, summon workers, monitor the board, verify output, report back), then verify the final result on the host:

```text
agx_swarm_orchestrate(prompt="<user task>", session_key="<host session>", cwd="<workspace>", wait_seconds=35)
# -> running + task_id; poll until terminal:
agx_task_status(task_id="gt_...", wait_seconds=55)
```

`agx_swarm_orchestrate` refuses to forward while the session mode is `host`; switch back to `gemini_web` first.

Inside that run Gemini Web gets coordinator MCP tools (`swarm_coord__add`, `swarm_coord__post`, `swarm_coord__read_board`, `swarm_coord__wait`, `swarm_coord__model`, `swarm_coord__kill`, `swarm_coord__cancel`) and runs the full swarm protocol itself:

```text
swarm_coord__add(name="audit", brief="Review slice", tasks=["frontend", "backend"], new_swarm=true)
swarm_coord__post(text="@audit-1 report findings so far; @audit-2 verify build")
swarm_coord__wait(since=<last seq>, wait_seconds=25)
swarm_coord__model(name="audit-1", model="neon", effort="high")   # only while waiting/stopped
swarm_coord__kill(name="audit-1")                                 # permanent
swarm_coord__cancel()                                             # stop swarm + detached worker
```

- `add` creates (or joins) the active swarm for the session; `new_swarm=true` forces a fresh one. Single worker: `name` + `brief`; group: `name` + `brief` + `tasks=[...]` or `n=N` (workers `<name>-1..N`, group-mentionable as `@<name>`).
- Workers wake on `@name`, group name, or `@all`; `@coordinator` reaches the orchestrator. Waiting/stopped workers sleep at zero cost. `max_rounds` (default 8, max 30) caps a worker's wakeup rounds; hitting the cap sets it `stopped` (mention blocked).
- Manual effort tiers stay `auto` / `low` / `medium` / `high`; model/effort switches are only allowed while a worker is `waiting` or `stopped`.
- **Lifecycle:** when a `gemini_web`-orchestrated task reaches a terminal state (`completed`, `failed`, or `cancelled` — including dead-worker reconciliation and `agx_task_cancel`), its swarm is auto-finalized: status is recorded with `finished_at`/`finish_reason`, pending queue work is cleared, members are marked `stopped`/`killed`, and the detached worker is terminated. Terminal swarms are excluded from active-swarm lookup, so the next `agx_swarm` call starts a fresh swarm (or reports `status: none`) and late mutations are rejected.
- **Verification gates:** `gemini_web` runs run Windows-safe `run_command` hygiene (single-line commands, no unquoted `< > | &` in inline `python -c`/`node -e`; prefer temporary script files deleted afterward), require live desktop + mobile headless-browser checks for web/UI work, require detached server launch verified by a fresh HTTP 200, and surface failed tool calls, deleted files, and approval/input prompts as explicit task statuses (`needs_approval`/`needs_input`). Every `run_command`/check `FAIL` must be root-caused or reported.
- **Option B — `host`:** in `host` mode the host itself plans and monitors directly via `agx_swarm(action="add", ...)`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`, then verifies the final result; Gemini Web workers only execute.
- Host control tools (`agx_swarm`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait`) remain available in both modes for explicit status/inspection or manual stop.

---

## Multi-Harness Integration (`agx mcp-agent install`)

Generate account-tailored `/gemini-web*` slash commands, lightweight `flash_lite` / `haiku` subagents, sticky multi-turn relay hooks/plugins, and MCP registrations automatically across all detected harnesses (Antigravity, Claude Code, OpenCode, Codex CLI, Cursor, Gemini CLI, Windsurf, Roo Code):

```bash
agx mcp-agent install
```

- `/gemini-web`: Interactive model picker (`4 Carbon`, `4 Neon`, `Helium`, `4 Hydrogen`, `Auto`, `Off`), followed by a manual effort picker (`auto`, `low`, `medium`, `high`).
- `/gemini-web-effort`: Manual thinking effort picker (`auto` / `low` / `medium` / `high`).
- `/gemini-web-neon <task>` / `/gemini-web-helium <task>` / `/gemini-web-hydrogen <task>`: Enables Gemini Web-first sticky relay (`Gemini Web-First Routing`) to conserve host quota: all substantive prompts (Q&amp;A, code/UI edits, commands, analysis, audits, refactoring, builds, and debugging) default to Gemini Web via `agx_snapgent_run` / `agx_relay_chat` with post-write verification &amp; Host Orchestrator Triage until `/gemini-web-off`, while host direct execution is narrowed to truly trivial micro-actions (tiny typo/one-word tweak, status/ping), ordinary light casual conversation/chit-chat, relay-management commands, or explicit host requests; relayed output is always verified on the host before reporting completion.
- `/gemini-web-off`: Disable relay forwarding and return directly to the host model.
- **Swarm slash commands** (installed across Antigravity, Claude Code, OpenCode, Codex CLI, Cursor, Gemini CLI, Windsurf, and Roo Code; one per available model + `auto`, plus dynamic no-model variants):
  - `/gemini-web-<model>-swarm-host-orchestrator [task]` — sets the session's worker model/effort, writes `agx_swarm_mode(mode="host")`, and lets the host orchestrate workers directly (`agx_swarm*`); workers execute on Gemini Web.
  - `/gemini-web-<model>-swarm-gemini-web-orchestrator [task]` — sets the session's worker model/effort, writes `agx_swarm_mode(mode="gemini_web")`, and forwards via `agx_swarm_orchestrate`; Gemini Web plans/summons/monitors/verifies workers while the host stays thin.
  - `/gemini-web-swarm-host-orchestrator` / `/gemini-web-swarm-gemini-web-orchestrator` — same switches using the current session model.
  - Command names are disjoint from existing `/gemini-web*` commands; generated files carry an `agx-swarm-command` marker and installers never overwrite an unrelated user-authored file with the same name.
- **Visible downgrade notices:** when a requested model is unavailable on the current account, CLI/TUI/MCP results report both the requested and substituted model; the local gateway exposes the same notice via `X-Agx-Routing-Notices`.
- **Automatic model catalog refresh:** cached `available_models` are refreshed on a TTL (default `1800s`, override with `AGX_MODEL_REFRESH_TTL_SEC`); Auto/Flash-Lite-only caches retry on a short interval (`AGX_MODEL_INCOMPLETE_RETRY_SEC`, default `60s`), and an explicit request for a missing model forces one live `otAQ7b` refresh (cooldown `AGX_MODEL_MISS_REFRESH_COOLDOWN_SEC`, default `60s`) before any downgrade notice. When model names/IDs change, already-installed `/gemini-web*` menus are regenerated automatically without rerunning `agx mcp-agent install`.
- **Auto-start / auto-stop gateway:** When any harness starts `agx mcp-serve`, the local Tri-Protocol Gateway starts automatically via PID leases and exits automatically once all connected harnesses close or are terminated.

> **Windows Note for Antigravity:** If Antigravity's Windows sandbox denies non-elevated MCP writes to `%USERPROFILE%\.config\agx\.session_state.lock`, run Antigravity as Administrator or run `agx` commands directly from PowerShell.

---

## MCP Server, Gateway &amp; TUI

| Feature | Command | Details |
|---|---|---|
| **Stdio MCP Server** | `agx mcp-serve` | Exposes `agx_auth_status`, `agx_conversations_list`, `agx_conversation_read`, `agx_task_start`, `agx_task_status`, `agx_task_reply`, `agx_task_cancel`, `agx_mcp_model`, `agx_relay_chat`, `agx_snapgent_run`, `agx_swarm_orchestrate`, `agx_swarm_mode`, `agx_swarm`, `agx_swarm_post`, `agx_swarm_read_board`, `agx_swarm_wait` |
| **Remote Streamable HTTP MCP** | `agx mcp-http start --daemon` | Local `127.0.0.1:18088` + Tailscale Funnel HTTPS support + HMAC `agt1` tokens |
| **Tri-Protocol API Gateway** | `agx gateway start --daemon` | OpenAI (`/v1/chat/completions`, `/v1/responses`), Anthropic (`/v1/messages`), Gemini/Vertex (`:streamGenerateContent`) on `127.0.0.1:18080` |
| **IDE Connectors** | `agx connect opencode --write` / `agx connect codex --write` | Register `agx` models directly in OpenCode or Codex CLI |
| **Interactive TUI &amp; Chat** | `agx` / `agx chat "..."` / `agx resume` | Full-screen TUI with thinking stream, multi-account pool (`agx account add`), and history resume |

---

## License &amp; Upstream Acknowledgments

Released under the [MIT License](LICENSE).

Based on [`xsser/agx`](https://github.com/xsser/agx) (`Copyright (c) 2026 Contributors`) with upstream acknowledgments to:
- [@nguyenzap](https://github.com/nguyenzap) — Gateway client tool-call routing, `[Tool Result]` labeling &amp; stream drift/stall diagnostics
- [@anungma](https://github.com/anungma) — Windows OMP multimodal `image_url` gateway feedback
- [@Echiiiro453](https://github.com/Echiiiro453) — Native Windows runtime compatibility &amp; CDP session renewal
- [@thecoldblooded](https://github.com/thecoldblooded) — Multimodal upload &amp; multi-account failover exploration
- [@chbndrhnns](https://github.com/chbndrhnns) — Multi-language UI localization proposal
