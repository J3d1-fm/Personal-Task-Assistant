---
name: daily-task-ritual
description: >-
  Maintain and debug this repository’s daily digest, optional bounded agent work loop, Telegram notifications and watch scheduler. Use for automation/ changes, missed runs, delivery or scheduling questions. Debug runs stay local with --no-notify; install or enable scheduling only for an explicit request.
---

# The daily task ritual

Once a day the assistant should check the board and tell the human what is on
it. Reporting and executing are deliberately separate, both in `automation/`:

1. **The ritual (`automation/daily_ritual.py`)** — the whole of the daily run,
   and read-only: it never mutates the board. Health-checks the tracker, reads
   it over REST, classifies the board (`build_situation`), and writes a dated
   digest to `automation/logs/` ordered by what needs the human first: overdue,
   waiting-review, blocked, unassigned-to-triage, due-soon, then the agent
   queue. This is the guaranteed daily deliverable — "here is your board today"
   — provided the tracker read and notification delivery actually succeed. A
   written digest is not proof of delivery.
2. **Agent work loop (opt-in, NOT part of the ritual)** — gives a model ONLY
   the `task_assistant_*` MCP tools and the worker instructions, then it
   claims -> acts -> finishes tasks to `waiting_review`. Reached from the watch
   loop (`WATCH_WORK=1`) or the sandbox executor; `WORK_RUNNER` picks the
   backend (`automation/work_runner.py`): `claude` = headless Claude Code CLI
   on the user's subscription (no API key; needs `claude /login` once and
   `WORK_CLAUDE_BIN` for launchd), `api`/unset = the Anthropic-API loop in
   `work_loop.py` (needs `ANTHROPIC_API_KEY`). Both run behind the SAME rails,
   enforced in the MCP server's worker mode (`TASK_MCP_WORKER_MODE`,
   `TASK_MCP_CLAIM_BUDGET` — refuses done/cancelled, caps claims).
   The ritual had its own copy of this gate behind `DAILY_RITUAL_WORK`; it was
   never enabled and was removed in 0.22.1, because execution lives in the
   hourly agent runner and the Claude dispatch pass
   (`automation/CLAUDE_DISPATCH.txt`). Do not re-add it without deciding how it
   and the hourly runner share claims — see automation/README.md, "Where
   execution lives".

Since 0.9.0 two more pieces live in `automation/`:

3. **Outbound Telegram (`notify.py`)** — with `TELEGRAM_BOT_TOKEN` +
   `TELEGRAM_NOTIFY_CHAT_ID` the ritual delivers the digest as a message
   (plus a spoken voice note with `TELEGRAM_DIGEST_VOICE=1`, macOS
   `say`/`afconvert` only). Send failures log and never break callers;
   `--no-notify` skips delivery.
4. **Watch loop (`watch.py`, opt-in, `install.sh --watch`)** — polls every
   `WATCH_INTERVAL` (30s): pushes due reminders (stamps
   `reminder_last_sent_at` only after delivery), announces `waiting_review`
   entries with ✅/🔁/✋ inline buttons (presses are handled by the polling
   adapter — the bot's single `getUpdates` consumer; never add a second one),
   and with `WATCH_WORK=1` kicks the work loop when agent-ready backlog
   appears. State in `automation/.watch_state.json`.

## Optional sandbox worker (0.21.0)

`WORK_RUNNER=sandbox` uses the existing Claude CLI subscription as a text-only
planner; the trusted controller runs commands in a real macOS sandbox. It is a
separate opt-in backend, not a widening of the MCP-only workers below. Read
`docs/SANDBOX_EXECUTOR.txt` for staging, checkpoints, limits and recovery. Do not
enable it on live work or change schedules unless explicitly requested.

## Wiring

Native: `automation/install.sh` installs the scheduler for the current OS —
launchd on macOS (`automation/com.taskassistant.daily.plist`, 15:00 local),
a systemd user timer or crontab entry on Linux. All of them run
`automation/daily_run.sh` -> `automation/daily_ritual.py`; the runner reuses a
running tracker or starts a temporary one for the duration and stops it after.
Install or change the scheduler only for an explicit scheduling request,
using the existing installation. Debugging a missed run does not authorize
a new/duplicate job or enabling the opt-in work loop.

Docker: the `ritual` service in `docker-compose.yml` runs
`automation/scheduler.py`, which sleeps until `RITUAL_TIME` (env, local to
`TZ`) daily and executes the same daily_ritual.py against the `tracker`
service. Self-hosting guide: `docs/SELF_HOSTING.md`.

## Safety model (enforced in code, not the prompt)

- The ritual never writes to the board.
- The agent gets no shell, repo, or web access — only the MCP tools.
- `work_loop._dispatch` rejects `update_task(status="done")`: only the human
  closes tasks. The agent's terminal state is `waiting_review`.
- `WATCH_WORK_MAX_TASKS` caps claims per kick; over budget, the claim tool
  refuses, so an unattended run cannot run away.
- These rails have unit tests (`tests/test_work_loop.py`) that use no API key —
  keep them green when touching the loop.

## Common changes

- **Schedule/time**: the `StartCalendarInterval` in the plist; re-run
  `install.sh`. For twice-daily, add a second `<dict>` under a
  `StartCalendarInterval` array.
- **What the agent may do**: edit `SYSTEM_PROMPT` in `automation/work_loop.py`,
  but keep the never-close-tasks and claim-budget rails in `_dispatch`.
- **Digest content/order**: `build_situation` / `render_digest`; both are pure
  and covered by `tests/test_daily_ritual.py`.
- **Model/cost**: `DAILY_RITUAL_MODEL` (default `claude-sonnet-5`; board
  meta-work does not need a bigger tier).

## Debugging a missed or wrong run

- Check `automation/logs/run-<date>.log` and `launchd.err.log`.
- Confirm the job: `launchctl print gui/$(id -u)/com.taskassistant.daily`.
- Reproduce by hand: `automation/daily_run.sh --no-notify` (local digest only) or
  `.venv/bin/python automation/daily_ritual.py --no-notify` against a running
  tracker. Without `--no-notify` a manual run really does send Telegram.
- No digest usually means the tracker was unreachable (API key or URL) — the
  script logs which.

Full runbook: `automation/README.md`. Ship changes via `ship-release`.
