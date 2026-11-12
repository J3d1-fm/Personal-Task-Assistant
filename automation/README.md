# Daily task ritual

Runs once a day (15:00 local by default) to check the board and move work
forward without you starting it. Deploy shapes: launchd on macOS, systemd/cron
on Linux (both via `install.sh`), or the self-scheduling `ritual` service in
`docker-compose.yml` (`scheduler.py`, time set by `RITUAL_TIME`) — see
`docs/SELF_HOSTING.md` for the standalone deployment.

**The ritual is a digest and nothing else.** `daily_ritual.py` reads the board
and writes `logs/digest-<date>.md` — overdue, waiting-your-review, blocked,
unassigned-to-triage, due-soon, and the agent queue. It never changes the
board, so you always get a report even if nothing else runs. It does not work
the tasks: see "Where execution lives" below.

## Prerequisites

- The venv is set up (`install.command` or `python3 -m venv .venv &&
  .venv/bin/pip install -r requirements.txt`).
- A `.env` with at least `TASK_TRACKER_API_KEY` (Local Mode's key). The ritual
  reads the board with it.

## Install the schedule

```bash
automation/install.sh          # render + load the 15:00 launchd job
automation/install.sh --remove # unload + delete it
```

`install.sh` is run by you on purpose — it schedules an agent that acts on your
behalf. Confirm it works end to end once before trusting it unattended:

```bash
automation/daily_run.sh --no-work        # digest only, watch the output
launchctl kickstart -k gui/$(id -u)/com.taskassistant.daily   # fire the real job now
```

The digest is written to `automation/logs/digest-<date>.md`; run logs are next
to it. `daily_run.sh` reuses your running tracker if it finds one, otherwise it
starts a temporary instance for the run and stops it afterward.

## Where execution lives (decision, 2026-11-12, 0.22.1)

**Agent execution lives in the hourly agent runner and the Claude dispatch
pass, not in the daily ritual.** Concretely: the Pult wake pass (every 15
minutes and on signal) routes and works tracker tasks per
`CLAUDE_DISPATCH.txt` (0.22.0), Codex runs its own heartbeat per
`AUTONOMY_RUNBOOK.txt`, and acceptance goes through an independent reviewer.
The ritual's job is to tell the human what the board looks like once a day.

Why the in-ritual work loop was removed instead of switched on: it had been
gated on `DAILY_RITUAL_WORK`, that variable was never set in any `.env`, and
all 81 run logs from 2026-08-07 to 2026-11-12 printed "_Рабочий цикл агента в
этот раз не запускался._" — a promise of an executor that did not exist. A
second executor started at 15:00 next to the hourly runner would mostly race
it for the same claims, so the branch and the misleading digest line are gone
(0.22.1). `daily_ritual.py` still accepts `--no-work` and `--max-tasks` and
ignores them, so older documented invocations and `RITUAL_ARGS` do not break.

The work-loop machinery itself stays in the repo — it is still reachable from
the watch loop (`WATCH_WORK=1`, also off by default) and from the sandbox
executor (`WORK_RUNNER=sandbox`, see docs/SANDBOX_EXECUTOR.txt): backend
selection in `work_runner.py`, the API loop in `work_loop.py`, the headless
Claude Code loop in `claude_work.py`. Its rails are unchanged: only the
`task_assistant_*` MCP tools (no shell, repo or web), `waiting_review` at most
— never `done`, that stays the human's call (enforced in
`work_loop._dispatch`) — a claim budget per run, and a mandatory hand-off
report on every finished task (`finish_task` appends it to the description as
a dated `(work)` note, and the watch loop's review announcement leads with
it). If the ritual should ever execute again, add the branch back
deliberately, with a plan for how it and the hourly runner share claims.

## Telegram delivery: the digest comes to you

Everything above also works with no Telegram at all — the digest then only
lands in `logs/`. To have the assistant deliver it, add to `.env`:

```bash
TELEGRAM_BOT_TOKEN=...            # the same bot the polling adapter uses
TELEGRAM_NOTIFY_CHAT_ID=123456789 # your chat with the bot
# ASSISTANT_LANG=ru               # everything the assistant says: digest,
                                  # voice, reminders, buttons (default en)
# optional spoken digest (macOS only — uses `say` + `afconvert`):
# TELEGRAM_DIGEST_VOICE=1
# TELEGRAM_DIGEST_VOICE_NAME=Samantha  # explicit voice; with ASSISTANT_LANG=ru
                                       # the default is Milena, auto-upgrading
                                       # to "Milena (Enhanced)" once downloaded
                                       # (Settings -> Accessibility -> Spoken Content)
# TELEGRAM_DIGEST_VOICE_RATE=170       # words per minute
# Neural voice (preferred when set — much nicer than `say`):
# PIPER_BIN=/path/to/piper             # local Piper TTS install
# PIPER_MODEL=/path/to/ru_RU-irina-medium.onnx
```

The digest audio file is deleted right after successful delivery — no audio
accumulates in `logs/`.

The review-button presses come back through the Telegram polling adapter —
run it supervised so the buttons always work:

```bash
automation/install.sh --telegram            # launchd KeepAlive / systemd
automation/install.sh --telegram --remove
```

The ritual then sends the digest text (and, with voice on, a short spoken
summary as an audio note) after writing the file. Delivery failures are logged
and never break the ritual; `--no-notify` skips delivery for a manual run.
Message text is chunked under Telegram's 4096-char limit; the bot token is
redacted from all logged errors.

## Watch loop: reflexes between rituals

`watch.py` polls the board (default every 30s) and reacts to what a
once-a-day pulse is too slow for:

- **Due reminders** → pushed to Telegram, then `reminder_last_sent_at` is
  stamped so the tracker's debounce holds. No Telegram configured → nothing
  is stamped, nothing is silently swallowed.
- **Tasks entering `waiting_review`** → announced with inline ✅ Done /
  🔁 Rework / ✋ Block buttons. Presses come back through the polling adapter
  (the bot's single `getUpdates` consumer) and update the task over the API.
  The ✅ button is the human deciding — agents themselves still cannot close
  tasks.
- **New agent-ready backlog** (opt-in `WATCH_WORK=1`) → kicks the same work
  loop, so a task assigned to the agent would be picked up within one interval.
  Off by default and not in use: execution runs through the hourly agent runner
  (see "Where execution lives"). The backend follows `WORK_RUNNER` (local
  Claude Code, the Anthropic API, or the sandbox executor); all work-loop rails
  apply unchanged; `WATCH_WORK_MAX_TASKS` caps each kick.

```bash
automation/install.sh --watch            # launchd KeepAlive (macOS) / systemd
automation/install.sh --watch --remove
# or by hand, against a running tracker:
.venv/bin/python automation/watch.py --once
```

The loop presumes a running tracker (`run-local.command` or Docker) and
tolerates outages of both the tracker and Telegram: it logs and retries the
next tick. Announced-review state lives in `automation/.watch_state.json`.
Env knobs: `WATCH_INTERVAL` (seconds, min 5), `WATCH_STATE` (state path).

## Files

| File | Role |
| --- | --- |
| `daily_ritual.py` | Deterministic driver: health check, situation, digest, spoken script (no execution) |
| `work_loop.py` | Agent loop over the Anthropic API (WORK_RUNNER=api) — watch loop / sandbox only |
| `claude_work.py` | Agent loop through headless Claude Code — subscription, no API key |
| `work_runner.py` | Backend selector (`WORK_RUNNER`) used by the watch loop and the sandbox executor |
| `notify.py` | Outbound Telegram: chunked messages, voice notes, review buttons |
| `watch.py` | Reflex loop: reminders, review requests, agent trigger |
| `daily_run.sh` | Scheduler entrypoint: tracker lifecycle + logging |
| `watch_run.sh` | KeepAlive entrypoint for the watch loop (env + venv) |
| `scheduler.py` | In-container daily scheduler (docker-compose `ritual` service) |
| `com.taskassistant.daily.plist` | launchd job (15:00 local, macOS) |
| `com.taskassistant.watch.plist` | launchd KeepAlive job for the watch loop (macOS) |
| `install.sh` | Install/remove the schedules: launchd, systemd user units, or cron |
| `logs/` | Dated digests, voice notes, and run logs (gitignored) |

## Change the time

Edit `StartCalendarInterval` in `com.taskassistant.daily.plist` and re-run
`install.sh`. For twice a day, make it an array of `<dict>` entries (e.g. 09:00
and 18:00).

Tests: `tests/test_daily_ritual.py` (digest + spoken script + delivery),
`tests/test_work_loop.py` (API-loop safety rails), `tests/test_work_runner.py`
(backend selection + headless isolation flags), `tests/test_notify.py`
(chunking, buttons, redaction), `tests/test_watch.py` (reminder stamping,
review announcements, work gating) — all offline, no API keys needed.


## Telegram evening task list (0.19.0)

This is separate from the board ritual above. The existing Business poller runs
with `BUSINESS_ANALYSIS_MODE=collect_only`; a Codex heartbeat at18:00 Asia/Dubai
follows `BUSINESS_DAILY_AGENT.txt`. It calls:

```bash
.venv/bin/python automation/business_digest.py prepare
# Agent reads the returned private manifest/conversations, deduplicates against
# tracker tasks including done, and writes its source-grounded report.json.
.venv/bin/python automation/business_digest.py submit --report /absolute/private/report.json
.venv/bin/python automation/business_digest.py status
```

The helper itself has no model calls. One list is sent only when remaining owner
actions exist; no tracker tasks are automatically added. Full-day messages live
in a private append-only journal, independently of the short live chat buffer.
Edits/deletions are folded before analysis. Data after18:00 stays for the next day;
missed unsent windows catch up with later context. Delivery is receipt/checkpoint
based; uncertain sends require manual readback and are never blindly retried.
No second getUpdates consumer, Telethon scanner, daytime cards or work-chat writes.
Schedule through Codex automation tools; exclude Telegram from other inbox imports.

Since0.20.1, reports provide `detail_quotes` with one or two source excerpts of
at most180 characters each, including the actual action message. `validate_items`
verifies the exact selected source text and renders message IDs plus quotes.
Free-form `details` is discarded; older reports fall back to a quote of the action.
Invalid explicit quotes stop before sending. Follow `BUSINESS_DAILY_AGENT.txt`
for the schema; semantic relevance and title correctness still need agent review.

## Full Codex execution and independent closure (0.20.0)

The existing desktop Codex heartbeat follows AUTONOMY_RUNBOOK.txt, using its
actual project tools. TASK_INTAKE_RUBRIC.txt is shared with Gmail/Slack import
and Telegram daily candidate review. Keep the MCP-only worker's tool restriction.
Only a separate reviewer plus parent validation may submit a fresh JSON report
through verify_completion.py. Failed or subjective reviews remain open; only
codex-owned waiting_review cards can auto-close. No new schedule or daemon is
needed. The operating schedule remains daily13:00 Dubai with at most3 claims
and5 reviews per sweep. See docs/API.md for the protected closure contract.

## Preparation and human review

`SANDBOX_WORK_POLICY.txt` is the shared policy with Pult (`AUTOPILOT_POLICY.txt`).
Both daily worker backends receive it through `system_prompt()`. Full project
workers read it through AGENTS and AUTONOMY_RUNBOOK. Unknown project scope uses
the conservative non-personal ambiguity rule. Prepared solutions require human
quality review and a 5–8 point handoff; existing claim and run limits still apply.
This is an execution policy, not a newly implemented OS sandbox launcher. The
MCP-only workers still have no shell/repo/web tools; missing capabilities must
be reported truthfully. Pult still admits only its existing safe/approved tasks.

## macOS sandbox executor (0.21.0, opt-in)

`WORK_RUNNER=sandbox` uses the existing Claude subscription as a text-only planner
and executes commands through a deny-by-default OS sandbox. It preserves each
claim's workspace and checkpoints, stages explicit approved inputs, and hands
verified artifacts to human review. No schedule or production queue is enabled
by installing the code. `sandbox_work.py --probe` checks isolation without a model
or queue access. Full setup, limits, Pult transport and recovery:
[Sandbox executor](../docs/SANDBOX_EXECUTOR.txt).
