<p align="center">
  <img src="assets/banner.png" alt="Hermes Agent" width="100%">
</p>

# Hermes Agent ☤

<p align="center">
  <a href="https://hermes-agent.nousresearch.com/docs/"><img src="https://img.shields.io/badge/Docs-hermes--agent.nousresearch.com-FFD700?style=for-the-badge" alt="Documentation"></a>
  <a href="https://discord.gg/NousResearch"><img src="https://img.shields.io/badge/Discord-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord"></a>
  <a href="https://github.com/NousResearch/hermes-agent/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=for-the-badge" alt="License: MIT"></a>
  <a href="https://nousresearch.com"><img src="https://img.shields.io/badge/Built%20by-Nous%20Research-blueviolet?style=for-the-badge" alt="Built by Nous Research"></a>
  <a href="README.zh-CN.md"><img src="https://img.shields.io/badge/Lang-中文-red?style=for-the-badge" alt="中文"></a>
</p>

**The self-improving AI agent built by [Nous Research](https://nousresearch.com).** It's the only agent with a built-in learning loop — it creates skills from experience, improves them during use, nudges itself to persist knowledge, searches its own past conversations, and builds a deepening model of who you are across sessions. Run it on a $5 VPS, a GPU cluster, or serverless infrastructure that costs nearly nothing when idle. It's not tied to your laptop — talk to it from Telegram while it works on a cloud VM.

Use any model you want — [Nous Portal](https://portal.nousresearch.com), [OpenRouter](https://openrouter.ai) (200+ models), [NovitaAI](https://novita.ai) (AI-native cloud for Model API, Agent Sandbox, and GPU Cloud), [NVIDIA NIM](https://build.nvidia.com) (Nemotron), [Xiaomi MiMo](https://platform.xiaomimimo.com), [z.ai/GLM](https://z.ai), [Kimi/Moonshot](https://platform.moonshot.ai), [MiniMax](https://www.minimax.io), [Hugging Face](https://huggingface.co), OpenAI, or your own endpoint. Switch with `hermes model` — no code changes, no lock-in.

<table>
<tr><td><b>A real terminal interface</b></td><td>Full TUI with multiline editing, slash-command autocomplete, conversation history, interrupt-and-redirect, and streaming tool output.</td></tr>
<tr><td><b>Lives where you do</b></td><td>Telegram, Discord, Slack, WhatsApp, Signal, and CLI — all from a single gateway process. Voice memo transcription, cross-platform conversation continuity.</td></tr>
<tr><td><b>A closed learning loop</b></td><td>Agent-curated memory with periodic nudges. Autonomous skill creation after complex tasks. Skills self-improve during use. FTS5 session search with LLM summarization for cross-session recall. <a href="https://github.com/plastic-labs/honcho">Honcho</a> dialectic user modeling. Compatible with the <a href="https://agentskills.io">agentskills.io</a> open standard.</td></tr>
<tr><td><b>Scheduled automations</b></td><td>Built-in cron scheduler with delivery to any platform. Daily reports, nightly backups, weekly audits — all in natural language, running unattended.</td></tr>
<tr><td><b>Delegates and parallelizes</b></td><td>Spawn isolated subagents for parallel workstreams. Write Python scripts that call tools via RPC, collapsing multi-step pipelines into zero-context-cost turns.</td></tr>
<tr><td><b>Runs anywhere, not just your laptop</b></td><td>Seven terminal backends — local, Docker, SSH, Singularity, Modal, Daytona, and Vercel Sandbox. Daytona and Modal offer serverless persistence — your agent's environment hibernates when idle and wakes on demand, costing nearly nothing between sessions. Run it on a $5 VPS or a GPU cluster.</td></tr>
<tr><td><b>Research-ready</b></td><td>Batch trajectory generation, trajectory compression for training the next generation of tool-calling models.</td></tr>
</table>

---

## Quick Install

### Linux, macOS, WSL2, Termux

```bash
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
```

### Windows (native, PowerShell) — Early Beta

> **Heads up:** Native Windows support is **early beta**. It installs and runs, but hasn't been road-tested as broadly as our Linux/macOS/WSL2 paths. Please [file issues](https://github.com/NousResearch/hermes-agent/issues) when you hit rough edges. For the most battle-tested Windows setup today, run the Linux/macOS one-liner above inside **WSL2**.

Run this in PowerShell:

```powershell
irm https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.ps1 | iex
```

The installer handles everything: uv, Python 3.11, Node.js, ripgrep, ffmpeg, **and a portable Git Bash** (MinGit, unpacked to `%LOCALAPPDATA%\hermes\git` — no admin required, completely isolated from any system Git install).  Hermes uses this bundled Git Bash to run shell commands.

If you already have Git installed, the installer detects it and uses that instead.  Otherwise a ~45MB MinGit download is all you need — it won't touch or interfere with any system Git.

> **Android / Termux:** The tested manual path is documented in the [Termux guide](https://hermes-agent.nousresearch.com/docs/getting-started/termux). On Termux, Hermes installs a curated `.[termux]` extra because the full `.[all]` extra currently pulls Android-incompatible voice dependencies.
>
> **Windows:** Native Windows is supported as an **early beta** — the PowerShell one-liner above installs everything, but expect rough edges and please file issues when you hit them. If you'd rather use WSL2 (our most battle-tested Windows path), the Linux command works there too. Native Windows install lives under `%LOCALAPPDATA%\hermes`; WSL2 installs under `~/.hermes` as on Linux.  The only Hermes feature that currently needs WSL2 specifically is the browser-based dashboard chat pane (it uses a POSIX PTY — classic CLI and gateway both run natively).

After installation:

```bash
source ~/.bashrc    # reload shell (or: source ~/.zshrc)
hermes              # start chatting!
```

---

## Getting Started

```bash
hermes              # Interactive CLI — start a conversation
hermes model        # Choose your LLM provider and model
hermes tools        # Configure which tools are enabled
hermes config set   # Set individual config values
hermes gateway      # Start the messaging gateway (Telegram, Discord, etc.)
hermes setup        # Run the full setup wizard (configures everything at once)
hermes claw migrate # Migrate from OpenClaw (if coming from OpenClaw)
hermes update       # Update to the latest version
hermes doctor       # Diagnose any issues
```

📖 **[Full documentation →](https://hermes-agent.nousresearch.com/docs/)**

## CLI vs Messaging Quick Reference

Hermes has two entry points: start the terminal UI with `hermes`, or run the gateway and talk to it from Telegram, Discord, Slack, WhatsApp, Signal, or Email. Once you're in a conversation, many slash commands are shared across both interfaces.

| Action | CLI | Messaging platforms |
|---------|-----|---------------------|
| Start chatting | `hermes` | Run `hermes gateway setup` + `hermes gateway start`, then send the bot a message |
| Start fresh conversation | `/new` or `/reset` | `/new` or `/reset` |
| Change model | `/model [provider:model]` | `/model [provider:model]` |
| Set a personality | `/personality [name]` | `/personality [name]` |
| Retry or undo the last turn | `/retry`, `/undo` | `/retry`, `/undo` |
| Compress context / check usage | `/compress`, `/usage`, `/insights [--days N]` | `/compress`, `/usage`, `/insights [days]` |
| Browse skills | `/skills` or `/<skill-name>` | `/<skill-name>` |
| Interrupt current work | `Ctrl+C` or send a new message | `/stop` or send a new message |
| Platform-specific status | `/platforms` | `/status`, `/sethome` |

For the full command lists, see the [CLI guide](https://hermes-agent.nousresearch.com/docs/user-guide/cli) and the [Messaging Gateway guide](https://hermes-agent.nousresearch.com/docs/user-guide/messaging).

---

## Kanban Queue

Hermes can park work requests directly on a Kanban-backed queue with `/enqueue`. Queue items are created in safe mode, start in triage, include a standard request/goal/acceptance-criteria body, and use an idempotency key so retried requests do not create duplicates.

```text
/enqueue priority:high repo:hermes Codex MCP heartbeat 안정화
/enqueue tomorrow 18:00 다음 주 운동 루틴 초안 생성
```

Inspect the queue without mutating Kanban state or dispatching workers:

```bash
hermes kanban queue-watchdog --dry-run
```

`--safe-report` appends the rendered queue report to the current running task, and
`--notify-discord` is required before the reporter sends anything to Discord.
Dry-runs only produce `discord_preview` and never update reporter throttle state.
The watchdog uses a profile-local execution lock by default, and reporter
throttle JSON updates are protected by a small file lock around read/update/write.
`--codex-inspector` only adds inspector metadata unless
`--allow-external-inspector` is also present. The default inspector provider is
the Hermes auxiliary LLM (`auxiliary`); use `--inspector-provider codex_exec`
with the explicit allow flag to invoke the local Codex CLI. The Codex CLI path
uses the bundled inspector JSON Schema to constrain and validate the response.

Install the safe scheduler route as a no-agent cron job:

```bash
hermes kanban queue-watchdog --scheduler-safe-defaults
```

Managed scheduler dispatch is intentionally separate and only installs when
`queue.scheduler_default_mode: managed` is set and `--scheduler-managed-defaults`
is requested.

Queue defaults live under `queue.*` in `config.yaml`; the default mode is `safe`,
`max_running` is `1`, and reporter throttle state is stored under
`$HERMES_HOME/cache/` unless `queue.report_state_path` overrides it.

---

## AI Agent Trend Automation

This checkout includes a VM/server-safe Job Registry slice for collecting AI Agent / MCP / Coding Agent / local-first AI trends, appending raw rows to Google Sheets when configured, and sending Discord digests through either a webhook or Hermes cron final delivery.

- Daily job registry: `jobs/daily/daily_ai_agent_trend_collector.yaml`
- Weekly job registry: `jobs/weekly/weekly_ai_agent_trend_digest.yaml`
- Runtime helper: `scripts/ai_agent_trend_collector.py`
- Operations docs: `docs/ai-agent-trends/`

The workflow reads secrets only from environment variables such as optional `AI_TRENDS_SPREADSHEET_ID`, optional `AI_TRENDS_DISCORD_WEBHOOK_URL`, optional `AI_TRENDS_GITHUB_TOKEN`, and optional X API settings. If Google Sheets is not configured, evaluated reports are archived under `~/.hermes/ai-trends/`; if the Discord webhook is not configured, the scheduled Hermes cron job posts the final briefing through its `deliver` target. It does not depend on local PC paths, browser cookies, desktop sessions, or downloaded files.

Discord report copy is Korean-first: Hermes-authored daily/weekly summaries, item titles, evidence, importance/relevance reasons, and score explanations are required to be Korean report prose. Source names, product/company/paper/repo names, URLs, and optional original titles may remain in the original language. External Discord link previews are generated from third-party site metadata and are documented as outside Hermes translation control.

---

## Documentation

All documentation lives at **[hermes-agent.nousresearch.com/docs](https://hermes-agent.nousresearch.com/docs/)**:

| Section | What's Covered |
|---------|---------------|
| [Quickstart](https://hermes-agent.nousresearch.com/docs/getting-started/quickstart) | Install → setup → first conversation in 2 minutes |
| [CLI Usage](https://hermes-agent.nousresearch.com/docs/user-guide/cli) | Commands, keybindings, personalities, sessions |
| [Configuration](https://hermes-agent.nousresearch.com/docs/user-guide/configuration) | Config file, providers, models, all options |
| [Messaging Gateway](https://hermes-agent.nousresearch.com/docs/user-guide/messaging) | Telegram, Discord, Slack, WhatsApp, Signal, Home Assistant |
| [Security](https://hermes-agent.nousresearch.com/docs/user-guide/security) | Command approval, DM pairing, container isolation |
| [Tools & Toolsets](https://hermes-agent.nousresearch.com/docs/user-guide/features/tools) | 40+ tools, toolset system, terminal backends |
| [Skills System](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills) | Procedural memory, Skills Hub, creating skills |
| [Memory](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory) | Persistent memory, user profiles, best practices |
| [MCP Integration](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp) | Connect any MCP server for extended capabilities |
| [Cron Scheduling](https://hermes-agent.nousresearch.com/docs/user-guide/features/cron) | Scheduled tasks with platform delivery |
| [Context Files](https://hermes-agent.nousresearch.com/docs/user-guide/features/context-files) | Project context that shapes every conversation |
| [Architecture](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture) | Project structure, agent loop, key classes |
| [Contributing](https://hermes-agent.nousresearch.com/docs/developer-guide/contributing) | Development setup, PR process, code style |
| [CLI Reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands) | All commands and flags |
| [Environment Variables](https://hermes-agent.nousresearch.com/docs/reference/environment-variables) | Complete env var reference |

### Weekly workout automation

Hermes includes a weekly workout automation entry point for generating next-week routine drafts from spreadsheet history, posting the draft to Discord, and applying confirmed workouts to Google Calendar.

- Data can come from Google Sheets (`workout.workout_log_spreadsheet_url`, `workout.inbody_spreadsheet_url`, and optional `workout.monthly_record_spreadsheet_url`) or a local CSV (`workout.csv_path`). The legacy `workout.spreadsheet_url` still works; if it points at gid `1437827383`, Hermes treats that tab as InBody data and reads the sibling workout-log gid `193458085`. Header aliases can be overridden with `workout.column_map`.
- Draft generation now summarizes weight, skeletal muscle mass, body-fat percentage trends, recent workout logs, and existing monthly records so Discord drafts include brief reasons for the selected body part, volume, and weekday placement.
- Generated drafts can also be appended to Google Sheets with `workout.draft_spreadsheet_url`; when the URL includes `gid`, Hermes resolves the matching tab through sheet metadata before appending rows.
- Dry-run a draft with `python scripts/workout_weekly_job.py draft --dry-run`.
- Schedule the weekly draft as a Hermes no-agent cron job at Asia/Seoul Sunday 18:00 with `python scripts/install_workout_weekly_cron.py`; see `cron/workout_weekly_job.example.json`.
- Hermes cron uses the global Hermes timezone, so set top-level `timezone: Asia/Seoul` or `HERMES_TIMEZONE=Asia/Seoul` for the `0 18 * * 0` schedule.
- Discord drafts are posted to `workout.discord_channel_id`; Hermes creates or reuses a per-week thread named `운동 루틴 확정 YYYY-MM-DD 주차` and only processes workout edits or confirmations inside that thread.
- Set `workout.discord_allowed_user_ids` to the Discord user IDs allowed to revise or confirm the routine. Empty means the workout plugin refuses confirmation messages.
- Discord approval accepts `/workout confirm <token>`, `/workout deny <token>`, or clear Korean confirmation/denial text such as `확정`, `이대로 확정`, `캘린더 등록`, `거절`, and `취소` in the configured channel.
- Manual Discord logging accepts `/workout log`, `/workout inbody`, `/workout today`, `/workout recent`, `/workout undo`, and the same commands without the leading slash (`workout log`, `workout inbody`, `workout today`, `workout recent`, `workout undo`, `workout help`) from allowed users in the workout channel. These commands use the configured Google OAuth token and append to the configured workout-log/InBody tabs directly.
- The bundled `workout-weekly` gateway plugin listens in `workout.discord_channel_id`, updates state, and applies confirmed events to Google Calendar.
- Google Calendar writes are refused unless the pending workout plan status is explicitly confirmed.
- Calendar events use deterministic Hermes event IDs plus private `hermes_marker`/`spec_hash` properties to upsert idempotently and avoid duplicates.
- Google Sheets `gid` values are resolved through sheet metadata to a quoted A1 range; missing gids fail closed instead of silently falling back.
- Workout workflow timezone defaults to `Asia/Seoul` and is included in calendar payloads.

Calendar application is a separate step after confirmation:

```bash
python scripts/workout_weekly_job.py message "/workout confirm <token>"
python scripts/workout_weekly_job.py apply <token>
```

### Weekly profile update drafts

Hermes includes an MVP workflow for turning weekly Wiki and GitHub activity into LinkedIn, Facebook Page, Instagram feed, and Instagram Story draft files. The MVP is approval-first: it creates review artifacts and a manual posting checklist, but does not call LinkedIn, Facebook, or Instagram publishing APIs.

- `/profile start` initializes `weekly-profile-update/00_state.yaml` and waits for a Discord operator in `weekly_profile_update.control_channel_id`.
- `/profile resume` approves source collection for the current run, reads Wiki changes through `ssh hermes-pc-wsl` from `weekly_profile_update.wiki_path`, collects recent public GitHub activity when `github_username` or `github_repos` is configured, and writes drafts under `weekly_profile_update.output_dir` (default `~/.hermes/weekly-profile-update`).
- `/profile approve draft`, `/profile reject draft`, `/profile rerun github|linkedin|facebook|instagram`, `/profile assets`, `/profile approve assets`, and `/profile approve publish linkedin|facebook|instagram|all` update state only after Discord command approval.
- Images are never selected by the agent. Candidate images must be uploaded by the user in Discord and approved with `/profile approve assets`.
- Final publish approval records intent for manual posting; automatic social publishing is reserved for a later implementation.

Non-secret settings belong in config.yaml:

```yaml
timezone: Asia/Seoul
workout:
  spreadsheet_url: ""
  sheet_range: ""
  csv_path: ""
  inbody_spreadsheet_url: ""
  inbody_sheet_range: ""
  workout_log_spreadsheet_url: ""
  workout_log_sheet_range: ""
  monthly_record_spreadsheet_url: ""
  monthly_record_sheet_range: ""
  draft_spreadsheet_url: ""
  draft_sheet_range: ""
  discord_channel_id: ""
  discord_guild_id: ""
  discord_allowed_user_ids: []
  calendar_id: primary
  timezone: Asia/Seoul
  default_weekday_time: "18:00"
  default_weekend_time: "18:00"
  duration_minutes: 60
  column_map:
    exercise: 운동명
    body_part: 운동 부위
weekly_profile_update:
  control_channel_id: "1504020211194662994"
  discord_allowed_user_ids: []
  output_dir: ""
  wiki_ssh_host: hermes-pc-wsl
  wiki_path: /mnt/e/Wiki
  github_username: ""
  github_repos: []
  public_ban_keywords: []
```

Optional env override names for local testing are documented in `.env.example`; secrets such as Discord and Google credentials stay in `.env` or the existing Google OAuth token file.

---

## Migrating from OpenClaw

If you're coming from OpenClaw, Hermes can automatically import your settings, memories, skills, and API keys.

**During first-time setup:** The setup wizard (`hermes setup`) automatically detects `~/.openclaw` and offers to migrate before configuration begins.

**Anytime after install:**

```bash
hermes claw migrate              # Interactive migration (full preset)
hermes claw migrate --dry-run    # Preview what would be migrated
hermes claw migrate --preset user-data   # Migrate without secrets
hermes claw migrate --overwrite  # Overwrite existing conflicts
```

What gets imported:
- **SOUL.md** — persona file
- **Memories** — MEMORY.md and USER.md entries
- **Skills** — user-created skills → `~/.hermes/skills/openclaw-imports/`
- **Command allowlist** — approval patterns
- **Messaging settings** — platform configs, allowed users, working directory
- **API keys** — allowlisted secrets (Telegram, OpenRouter, OpenAI, Anthropic, ElevenLabs)
- **TTS assets** — workspace audio files
- **Workspace instructions** — AGENTS.md (with `--workspace-target`)

See `hermes claw migrate --help` for all options, or use the `openclaw-migration` skill for an interactive agent-guided migration with dry-run previews.

## Persistent Memory

Hermes keeps bounded long-term memory in `~/.hermes/memories/MEMORY.md` and `~/.hermes/memories/USER.md`, managed through the official `memory` tool. Discord gateway sessions expose the same tool when built-in memory is enabled, so natural requests like "remember this", "기억해라", "메모리에 넣어라", or "앞으로는 한국어로 답변해라" can be saved without a separate slash command.

User preferences, tone, language, and response style belong in `target="user"`. Environment, project, and operational knowledge belong in `target="memory"`. Writes are durable immediately, but the current session keeps its frozen startup memory snapshot; new entries become system-prompt context in the next session. Credential material such as API keys, tokens, OAuth files, private keys, passwords, and cookies must not be stored.

---

## Contributing

We welcome contributions! See the [Contributing Guide](https://hermes-agent.nousresearch.com/docs/developer-guide/contributing) for development setup, code style, and PR process.

Quick start for contributors — clone and go with `setup-hermes.sh`:

```bash
git clone https://github.com/NousResearch/hermes-agent.git
cd hermes-agent
./setup-hermes.sh     # installs uv, creates venv, installs .[all], symlinks ~/.local/bin/hermes
./hermes              # auto-detects the venv, no need to `source` first
```

Manual path (equivalent to the above):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv venv .venv --python 3.11
source .venv/bin/activate
uv pip install -e ".[all,dev]"
scripts/run_tests.sh
```

---

## Community

- 💬 [Discord](https://discord.gg/NousResearch)
- 📚 [Skills Hub](https://agentskills.io)
- 🐛 [Issues](https://github.com/NousResearch/hermes-agent/issues)
- 🔌 [HermesClaw](https://github.com/AaronWong1999/hermesclaw) — Community WeChat bridge: Run Hermes Agent and OpenClaw on the same WeChat account.

---

## License

MIT — see [LICENSE](LICENSE).

Built by [Nous Research](https://nousresearch.com).
