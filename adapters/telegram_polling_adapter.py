#!/usr/bin/env python3
"""Reference Telegram polling adapter for Personal Task Assistant.

The adapter intentionally uses a simple prefix grammar instead of an LLM. This
keeps the reference path cheap, deterministic, and safe for non-technical users.
More advanced users can replace parse_tasks_from_text with their own AI parser.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as datetime_time
from pathlib import Path
from typing import Any

import requests
import telegram_business

TASK_PREFIX_RE = re.compile(
    r"^\s*(?:(p[1-5])\s+)?(codex|agent|ai|me|human|review|blocked|todo)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
DUE_RE = re.compile(r"\b(?:dd|due):(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
TELEGRAM_TOKEN_URL_RE = re.compile(r"(https://api\.telegram\.org/bot)[^/\s]+")

# Inline-button actions on review requests sent by automation/notify.py. The
# button press is the human's decision arriving through Telegram — this is the
# one path in the adapter that may close a task, and it acts only on explicit
# callback data from an allowed chat. Confirmation texts follow ASSISTANT_LANG;
# the callback_data protocol never changes.
CALLBACK_ACTION_RE = re.compile(r"^task:(done|rework|block):(\d+)$")
CALLBACK_ACTIONS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "done": (
        {"status": "done"},
        {"en": "✅ Approved — task closed.", "ru": "✅ Принято — задача закрыта."},
    ),
    "rework": (
        {"status": "in_progress"},
        {"en": "🔁 Sent back to in progress.", "ru": "🔁 Возвращена в работу."},
    ),
    "block": (
        {"status": "blocked"},
        {"en": "✋ Blocked — add the reason in the tracker.", "ru": "✋ Заблокирована — причину добавь в трекере."},
    ),
}
CALLBACK_MESSAGES: dict[str, dict[str, str]] = {
    "unsupported": {"en": "Unsupported action.", "ru": "Неизвестное действие."},
    "failed": {"en": "Failed to update #{task_id} — see adapter logs.", "ru": "Не получилось обновить #{task_id} — смотри логи адаптера."},
}

# Replying to one of the bot's own messages (a reminder, a review request, a
# digest line mentioning "#N") addresses that task directly: the first word
# picks the action, the whole reply is appended to the task as a dated note.
# Like the buttons, this is the human's decision from an allowed chat —
# command traffic, never ingest.
REPLY_TASK_RE = re.compile(r"#(\d+)")
REPLY_ACTION_WORDS: dict[str, set[str]] = {
    "done": {
        "закрыто", "закрыта", "закрыт", "закрыты", "закрой", "готово", "готов",
        "сделано", "сделал", "сделали", "выполнено", "done", "closed", "close",
    },
    "rework": {
        "доработать", "доработай", "доработка", "переделай", "переделать",
        "вернуть", "верни", "rework", "redo",
    },
    "block": {"блок", "заблокировано", "заблокирована", "заблокируй", "block", "blocked"},
}
REPLY_STATUS = {"done": "done", "rework": "in_progress", "block": "blocked"}
REPLY_MESSAGES: dict[str, dict[str, str]] = {
    "done": {"en": "✅ #{task_id} closed, note saved.", "ru": "✅ #{task_id} закрыта, комментарий сохранён."},
    "rework": {"en": "🔁 #{task_id} back to in progress, note saved.", "ru": "🔁 #{task_id} возвращена в работу, комментарий сохранён."},
    "block": {"en": "✋ #{task_id} blocked, note saved.", "ru": "✋ #{task_id} заблокирована, комментарий сохранён."},
    "comment": {"en": "💬 Note added to #{task_id}.", "ru": "💬 Комментарий добавлен к #{task_id}."},
    "not_found": {"en": "Task #{task_id} not found.", "ru": "Задача #{task_id} не найдена."},
    "empty": {"en": "Empty reply — nothing saved.", "ru": "Пустой ответ — ничего не сохранил."},
    "voice_stub": {
        "en": "Voice transcription is not available on this machine ({reason}).",
        "ru": "Расшифровка голосовых на этой машине недоступна ({reason}).",
    },
    "voice_failed": {
        "en": "Could not transcribe that voice message — try again or type it.",
        "ru": "Не смог расшифровать голосовое — попробуй ещё раз или напиши текстом.",
    },
    "voice_too_long": {
        "en": "Voice message is too long ({duration}s, max {limit}s).",
        "ru": "Голосовое слишком длинное ({duration}с, максимум {limit}с).",
    },
    "voice_created": {
        "en": "🎙 «{transcript}»\n\n📝 Created #{task_id}: {title}",
        "ru": "🎙 «{transcript}»\n\n📝 Создал #{task_id}: {title}",
    },
}

VOICE_MAX_SECONDS = int(os.getenv("VOICE_MAX_SECONDS", "600"))
ADAPTER_ROOT = Path(__file__).resolve().parents[1]

# Free-form voice/text that ASKS about the board is answered, not turned into
# a task. Deliberately narrow: a question word plus an explicit task number,
# or a question word plus a board/summary word.
QUERY_WORDS_RE = re.compile(
    r"\b(какая|какой|каком|которая|что|статус|расскажи|покажи|ответь|скажи|what|status|tell)\b",
    re.IGNORECASE,
)
QUERY_TASK_NUM_RE = re.compile(r"(?:задач\w*(?:\s+под)?|таск\w*|номер\w*|№|#)\s*(\d+)", re.IGNORECASE)
SUMMARY_WORDS_RE = re.compile(r"\b(сводк\w*|дайджест\w*|доск\w*|саммари|summary|board)\b", re.IGNORECASE)

STATUS_SPOKEN = {
    "ru": {
        "backlog": "в бэклоге",
        "in_progress": "в работе",
        "waiting_review": "ждёт твоего ревью",
        "blocked": "заблокирована",
        "done": "закрыта",
        "cancelled": "отменена",
    },
    "en": {
        "backlog": "in the backlog",
        "in_progress": "in progress",
        "waiting_review": "waiting for your review",
        "blocked": "blocked",
        "done": "done",
        "cancelled": "cancelled",
    },
}
ASSIGNEE_SPOKEN = {
    "ru": {"me": "владелец — ты", "codex": "владелец — агент", "unassigned": "без владельца"},
    "en": {"me": "owned by you", "codex": "owned by the agent", "unassigned": "unassigned"},
}


def detect_voice_intent(transcript: str) -> tuple[str, int | None]:
    """-> ("task_query", N) | ("summary", None) | ("create", None)."""
    if QUERY_WORDS_RE.search(transcript):
        match = QUERY_TASK_NUM_RE.search(transcript)
        if match:
            return "task_query", int(match.group(1))
        if SUMMARY_WORDS_RE.search(transcript):
            return "summary", None
    return "create", None


def compose_task_answer(task: dict[str, Any], lang: str) -> str:
    status = STATUS_SPOKEN[lang].get(str(task.get("status")), str(task.get("status")))
    assignee = ASSIGNEE_SPOKEN[lang].get(str(task.get("assignee")), str(task.get("assignee")))
    due = (task.get("due_at") or "")[:10]
    if lang == "ru":
        parts = [
            f"Задача {task['id']}: «{task['title']}».",
            f"Статус: {status}, {assignee}, приоритет P{task['priority']}.",
            f"Срок: {due}." if due else "Срок не задан.",
        ]
    else:
        parts = [
            f"Task {task['id']}: “{task['title']}”.",
            f"Status: {status}, {assignee}, priority P{task['priority']}.",
            f"Due {due}." if due else "No due date.",
        ]
    return " ".join(parts)


def compose_summary_answer(summary: dict[str, Any], lang: str) -> str:
    if lang == "ru":
        return (
            f"На доске {summary.get('active', 0)} активных задач. "
            f"Просрочено: {summary.get('overdue', 0)}. На ревью: {summary.get('review', 0)}. "
            f"Заблокировано: {summary.get('blocked', 0)}. Готово для агента: {summary.get('codex_ready', 0)}."
        )
    return (
        f"The board has {summary.get('active', 0)} active tasks. "
        f"Overdue: {summary.get('overdue', 0)}. In review: {summary.get('review', 0)}. "
        f"Blocked: {summary.get('blocked', 0)}. Agent-ready: {summary.get('codex_ready', 0)}."
    )


def transcript_log_path(now: datetime | None = None) -> Path:
    """Weekly transcript file: voice-transcripts-<monday>_<sunday>.txt."""
    current = (now or datetime.now(timezone.utc)).astimezone()
    monday = current.date() - timedelta(days=current.weekday())
    sunday = monday + timedelta(days=6)
    directory = Path(os.getenv("VOICE_TRANSCRIPT_DIR", "") or ADAPTER_ROOT / "automation" / "logs")
    return directory / f"voice-transcripts-{monday.isoformat()}_{sunday.isoformat()}.txt"


def log_transcript(outcome: str, transcript: str, now: datetime | None = None) -> None:
    """Append the transcript to the weekly log; the audio itself never
    persists (temp dirs only), the text is the only trace kept."""
    current = (now or datetime.now(timezone.utc)).astimezone()
    path = transcript_log_path(current)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{current.strftime('%Y-%m-%d %H:%M')}] {outcome}: {transcript}\n")
    except OSError as exc:
        print(f"transcript log failed: {exc}", file=sys.stderr)


def send_voice_answer(config: AdapterConfig, message: dict[str, Any], text: str, *, spoken: str | None = None) -> None:
    """Text answer plus, when local TTS is available, a voice-bubble answer.
    `spoken` narrows what is voiced (e.g. the answer without the echo)."""
    send_reply(config, message, text)
    import tempfile

    import speech_to_text

    if not speech_to_text.tts_available():
        return
    with tempfile.TemporaryDirectory(prefix="pta-answer-") as workdir:
        ogg = speech_to_text.synthesize_voice(spoken or text, Path(workdir) / "answer.ogg", lang=assistant_lang())
        if ogg is None:
            return
        try:
            with ogg.open("rb") as handle:
                response = requests.post(
                    f"https://api.telegram.org/bot{config.telegram_bot_token}/sendVoice",
                    data={"chat_id": message["chat"]["id"], "reply_to_message_id": message.get("message_id")},
                    files={"voice": ("answer.ogg", handle, "audio/ogg")},
                    timeout=60,
                )
            if not response.ok:
                print(f"sendVoice failed with HTTP {response.status_code}", file=sys.stderr)
        except (requests.RequestException, OSError) as exc:
            print(f"sendVoice failed: {sanitize_error(exc, config)}", file=sys.stderr)


def assistant_lang() -> str:
    return "ru" if os.getenv("ASSISTANT_LANG", "").strip().lower().startswith("ru") else "en"


def parse_reply_command(message: dict[str, Any], bot_id: int) -> tuple[int, str] | None:
    """Reply to a bot message mentioning '#N' -> (task_id, reply text)."""
    replied = message.get("reply_to_message") or {}
    author = replied.get("from") or {}
    if int(author.get("id") or 0) != bot_id:
        return None
    match = REPLY_TASK_RE.search(str(replied.get("text") or replied.get("caption") or ""))
    if not match:
        return None
    return int(match.group(1)), str(message.get("text") or "").strip()


def classify_reply_action(text: str) -> str:
    words = re.split(r"[\s,.:;!()—-]+", text.strip().lower())
    first = words[0] if words and words[0] else ""
    for action, stems in REPLY_ACTION_WORDS.items():
        if first in stems:
            return action
    return "comment"


@dataclass(frozen=True)
class AdapterConfig:
    telegram_bot_token: str
    task_tracker_url: str
    task_tracker_api_key: str
    allowed_chat_ids: set[int]
    allow_all_chats: bool
    state_path: Path
    poll_timeout: int
    poll_interval: float
    source_id: str
    source_name: str
    health_report_interval: float
    max_retry_interval: float
    dry_run: bool
    once: bool
    bot_id: int = 0
    business: telegram_business.BusinessConfig | None = None


@dataclass
class RunMetrics:
    items_checked: int = 0
    candidates: int = 0
    created: int = 0
    duplicates: int = 0
    ignored: int = 0
    suppressed: int = 0

    def add(self, other: RunMetrics) -> None:
        self.items_checked += other.items_checked
        self.candidates += other.candidates
        self.created += other.created
        self.duplicates += other.duplicates
        self.ignored += other.ignored
        self.suppressed += other.suppressed

    def as_dict(self) -> dict[str, int]:
        return {
            "items_checked": self.items_checked,
            "candidates": self.candidates,
            "created": self.created,
            "duplicates": self.duplicates,
            "ignored": self.ignored,
            "suppressed": self.suppressed,
        }


class SourceReadError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        health_status: str,
        error_code: str,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.health_status = health_status
        self.error_code = error_code
        self.retry_after = retry_after


class TrackerRequestError(RuntimeError):
    pass


def load_config(argv: list[str] | None = None) -> AdapterConfig:
    parser = argparse.ArgumentParser(description="Poll Telegram and create Personal Task Assistant tasks.")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--dry-run", action="store_true", help="print payloads without writing tasks")
    parser.add_argument(
        "--state-path",
        default=os.getenv("TELEGRAM_ADAPTER_STATE", ".adapter_state/telegram_polling_state.json"),
        help="path for Telegram update offset state",
    )
    args = parser.parse_args(argv)

    token = required_env("TELEGRAM_BOT_TOKEN")
    tracker_url = os.getenv("TASK_TRACKER_URL", "http://127.0.0.1:8000").rstrip("/")
    tracker_key = required_env("TASK_TRACKER_API_KEY")
    allowed_chat_ids = parse_allowed_chat_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
    allow_all_chats = parse_bool_env("TELEGRAM_ALLOW_ALL_CHATS")
    if allowed_chat_ids and allow_all_chats:
        raise SystemExit("Set either TELEGRAM_ALLOWED_CHAT_IDS or TELEGRAM_ALLOW_ALL_CHATS, not both")
    if not allowed_chat_ids and not allow_all_chats:
        raise SystemExit(
            "TELEGRAM_ALLOWED_CHAT_IDS must be set. To intentionally accept every chat, set "
            "TELEGRAM_ALLOW_ALL_CHATS=true."
        )
    default_source_id = telegram_source_id(token)
    return AdapterConfig(
        telegram_bot_token=token,
        task_tracker_url=tracker_url,
        task_tracker_api_key=tracker_key,
        allowed_chat_ids=allowed_chat_ids,
        allow_all_chats=allow_all_chats,
        state_path=Path(args.state_path),
        poll_timeout=int(os.getenv("TELEGRAM_POLL_TIMEOUT", "25")),
        poll_interval=float(os.getenv("TELEGRAM_POLL_INTERVAL", "2")),
        source_id=os.getenv("TELEGRAM_SOURCE_ID", default_source_id).strip() or default_source_id,
        source_name=os.getenv("TELEGRAM_SOURCE_NAME", "Telegram Bot").strip() or "Telegram Bot",
        health_report_interval=max(30.0, float(os.getenv("TELEGRAM_HEALTH_REPORT_INTERVAL", "300"))),
        max_retry_interval=max(1.0, float(os.getenv("TELEGRAM_MAX_RETRY_INTERVAL", "300"))),
        dry_run=args.dry_run,
        once=args.once,
        bot_id=int(default_source_id.rsplit(":", 1)[1]),
        business=telegram_business.load_business_config(),
    )


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value or value == "change-me":
        raise SystemExit(f"{name} must be set")
    return value


def telegram_source_id(token: str) -> str:
    bot_id, separator, _ = token.partition(":")
    if not separator or not bot_id.isdigit():
        raise SystemExit("TELEGRAM_BOT_TOKEN must use the standard <bot_id>:<secret> format")
    return f"telegram:bot:{bot_id}"


def parse_allowed_chat_ids(raw_value: str) -> set[int]:
    values = {item.strip() for item in raw_value.split(",") if item.strip()}
    if not values:
        return set()
    try:
        return {int(item) for item in values}
    except ValueError as exc:
        raise SystemExit("TELEGRAM_ALLOWED_CHAT_IDS must contain comma-separated numeric chat ids") from exc


def parse_bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    raise SystemExit(f"{name} must be true or false")


def read_offset(path: Path) -> int | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    offset = data.get("offset")
    return int(offset) if offset is not None else None


def write_offset(path: Path, offset: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump({"offset": offset, "updated_at": datetime.now(timezone.utc).isoformat()}, handle, indent=2)
        handle.write("\n")


def get_updates(config: AdapterConfig, offset: int | None) -> list[dict[str, Any]]:
    allowed_updates = ["message", "edited_message", "callback_query"]
    if config.business is not None:
        allowed_updates.extend(telegram_business.BUSINESS_UPDATE_TYPES)
    params: dict[str, Any] = {
        "timeout": config.poll_timeout,
        "allowed_updates": json.dumps(allowed_updates),
    }
    if offset is not None:
        params["offset"] = offset
    try:
        response = requests.get(
            f"https://api.telegram.org/bot{config.telegram_bot_token}/getUpdates",
            params=params,
            timeout=config.poll_timeout + 10,
        )
    except requests.RequestException as exc:
        raise SourceReadError(
            f"Telegram getUpdates request failed: {sanitize_error(exc, config)}",
            health_status="unavailable",
            error_code="telegram_request_failed",
        ) from None
    if not response.ok:
        detail = sanitize_error(response.text[:300], config)
        health_status = "failed"
        retry_after = None
        if response.status_code in {401, 403, 404}:
            health_status = "reauth_required"
        elif response.status_code == 429:
            health_status = "rate_limited"
            try:
                retry_after = float((response.json().get("parameters") or {}).get("retry_after") or 0) or None
            except (TypeError, ValueError):
                retry_after = None
        raise SourceReadError(
            f"Telegram getUpdates failed with HTTP {response.status_code}: {detail}",
            health_status=health_status,
            error_code=f"telegram_http_{response.status_code}",
            retry_after=retry_after,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise SourceReadError(
            "Telegram getUpdates returned invalid JSON",
            health_status="failed",
            error_code="telegram_invalid_json",
        ) from exc
    if not payload.get("ok"):
        raise SourceReadError(
            f"Telegram getUpdates failed: {sanitize_error(payload, config)}",
            health_status="failed",
            error_code="telegram_api_error",
        )
    return list(payload.get("result", []))


def sanitize_error(value: object, config: AdapterConfig) -> str:
    text = str(value)
    text = text.replace(config.telegram_bot_token, "<redacted>")
    return TELEGRAM_TOKEN_URL_RE.sub(r"\1<redacted>", text)


def is_allowed_chat(config: AdapterConfig, message: dict[str, Any]) -> bool:
    chat_id = int(message.get("chat", {}).get("id", 0))
    return config.allow_all_chats or chat_id in config.allowed_chat_ids


def parse_tasks_from_text(text: str) -> list[dict[str, Any]]:
    tasks = []
    for line in text.splitlines():
        match = TASK_PREFIX_RE.match(line)
        if not match:
            continue
        priority_token, prefix, title = match.groups()
        due_at = extract_due_at(title)
        clean_title = DUE_RE.sub("", title).strip(" -")
        if not clean_title:
            continue
        tasks.append(
            {
                "title": clean_title[:240],
                "description": f"Extracted from Telegram prefix `{prefix.lower()}:`.",
                "status": status_for_prefix(prefix),
                "assignee": assignee_for_prefix(prefix),
                "priority": priority_for_prefix(prefix, priority_token),
                **({"due_at": due_at} if due_at else {}),
            }
        )
    return tasks


def extract_due_at(text: str) -> str | None:
    match = DUE_RE.search(text)
    if not match:
        return None
    try:
        date_value = datetime.strptime(match.group(1), "%Y-%m-%d").date()
    except ValueError:
        return None
    due_at = datetime.combine(date_value, datetime_time(hour=18), tzinfo=timezone.utc)
    return due_at.isoformat().replace("+00:00", "Z")


def assignee_for_prefix(prefix: str) -> str:
    normalized = prefix.lower()
    if normalized in {"codex", "agent", "ai"}:
        return "codex"
    if normalized in {"me", "human", "review"}:
        return "me"
    return "unassigned"


def status_for_prefix(prefix: str) -> str:
    normalized = prefix.lower()
    if normalized == "review":
        return "waiting_review"
    if normalized == "blocked":
        return "blocked"
    return "backlog"


def priority_for_prefix(prefix: str, explicit_priority: str | None) -> int:
    if explicit_priority:
        return int(explicit_priority[1])
    normalized = prefix.lower()
    if normalized in {"codex", "agent", "ai", "me", "human", "review"}:
        return 2
    return 3


def build_source_url(message: dict[str, Any]) -> str | None:
    chat = message.get("chat", {})
    username = chat.get("username")
    message_id = message.get("message_id")
    if username and message_id:
        return f"https://t.me/{username}/{message_id}"
    return None


def build_ingest_payload(
    message: dict[str, Any],
    tasks: list[dict[str, Any]],
    *,
    source_id: str = "telegram",
) -> dict[str, Any]:
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_title = chat.get("title") or chat.get("username") or chat.get("first_name") or chat_id
    text = message.get("text") or ""
    message_id = message.get("message_id")
    source_namespace = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]
    occurrences: dict[str, int] = {}
    normalized_tasks = []
    for task in tasks:
        identity = hashlib.sha256(
            json.dumps(task, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        occurrence = occurrences.get(identity, 0)
        occurrences[identity] = occurrence + 1
        normalized_tasks.append(
            {
                **task,
                "description": f"{task['description']} Telegram message {message_id}.",
                "external_id": f"telegram:{source_namespace}:{chat_id}:{message_id}:{identity}:{occurrence}",
            }
        )
    return {
        "origin": "telegram",
        "source_name": f"Telegram {chat_title}",
        "source_url": build_source_url(message),
        "source_context": text,
        "tasks": normalized_tasks,
    }


def _tracker_request(config: AdapterConfig, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        response = requests.request(
            method,
            f"{config.task_tracker_url}{path}",
            headers={
                "Authorization": f"Bearer {config.task_tracker_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=20,
        )
    except requests.RequestException as exc:
        raise TrackerRequestError(f"Task Assistant request to {path} failed: {exc}") from None
    if not response.ok:
        raise TrackerRequestError(
            f"Task Assistant request to {path} failed with HTTP {response.status_code}: {response.text[:300]}"
        )
    try:
        return dict(response.json())
    except ValueError as exc:
        raise TrackerRequestError(f"Task Assistant request to {path} returned invalid JSON") from exc


def tracker_post(config: AdapterConfig, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _tracker_request(config, "POST", path, payload)


def tracker_patch(config: AdapterConfig, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _tracker_request(config, "PATCH", path, payload)


def tracker_get(config: AdapterConfig, path: str) -> dict[str, Any]:
    return _tracker_request(config, "GET", path, None)


def post_to_task_assistant(config: AdapterConfig, payload: dict[str, Any]) -> dict[str, Any]:
    if config.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return {"created": [], "duplicates": []}
    result = tracker_post(config, "/api/agent/ingest/context", payload)
    print(f"created {len(result.get('created', []))} task(s) from {payload['source_name']}")
    return result


def source_item_identity(message: dict[str, Any]) -> tuple[str, str]:
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    text = "\n".join(line.rstrip() for line in str(message.get("text") or "").strip().splitlines())
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"telegram:{chat_id}:{message_id}", fingerprint


def should_process_item(config: AdapterConfig, source_item_id: str, content_fingerprint: str) -> bool:
    result = tracker_post(
        config,
        "/api/agent/ingestion/check",
        {
            "source_id": config.source_id,
            "items": [
                {
                    "source_item_id": source_item_id,
                    "content_fingerprint": content_fingerprint,
                }
            ],
        },
    )
    items = result.get("items") or []
    if len(items) != 1:
        raise TrackerRequestError("Task Assistant ingestion check returned an unexpected item count")
    return bool(items[0].get("should_process"))


def record_decision(
    config: AdapterConfig,
    *,
    source_item_id: str,
    content_fingerprint: str,
    decision: str,
    reason: str,
    task_id: int | None = None,
) -> None:
    tracker_post(
        config,
        "/api/agent/ingestion/decisions",
        {
            "source_id": config.source_id,
            "source_item_id": source_item_id,
            "content_fingerprint": content_fingerprint,
            "decision": decision,
            "reason": reason,
            "task_id": task_id,
            "decided_by": "adapter",
        },
    )


def report_source_health(
    config: AdapterConfig,
    *,
    status: str,
    metrics: RunMetrics,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    tracker_post(
        config,
        "/api/agent/sources/report",
        {
            "source_id": config.source_id,
            "source_name": config.source_name,
            "adapter_type": "telegram_polling",
            "status": status,
            "error_code": error_code,
            "error_message": error_message,
            **metrics.as_dict(),
        },
    )


def telegram_post(config: AdapterConfig, method: str, payload: dict[str, Any]) -> bool:
    """Call the Telegram Bot API; sanitized failure never crashes the loop."""
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{config.telegram_bot_token}/{method}",
            json=payload,
            timeout=20,
        )
    except requests.RequestException as exc:
        print(f"telegram {method} failed: {sanitize_error(exc, config)}", file=sys.stderr)
        return False
    if not response.ok:
        detail = sanitize_error(response.text[:300], config)
        print(f"telegram {method} failed with HTTP {response.status_code}: {detail}", file=sys.stderr)
        return False
    return True


def parse_callback_action(data: str) -> tuple[str, int] | None:
    match = CALLBACK_ACTION_RE.match(data or "")
    if not match:
        return None
    return match.group(1), int(match.group(2))


def handle_callback(config: AdapterConfig, callback: dict[str, Any]) -> None:
    message = callback.get("message") or {}
    if not message or not is_allowed_chat(config, message):
        return
    lang = assistant_lang()
    parsed = parse_callback_action(str(callback.get("data") or ""))
    answer: dict[str, Any] = {"callback_query_id": callback.get("id")}
    if parsed is None:
        telegram_post(config, "answerCallbackQuery", {**answer, "text": CALLBACK_MESSAGES["unsupported"][lang]})
        return
    action, task_id = parsed
    payload, confirmations = CALLBACK_ACTIONS[action]
    confirmation = confirmations[lang]
    if config.dry_run:
        print(f"dry-run: would PATCH /api/tasks/{task_id} with {json.dumps(payload)}")
        return
    try:
        tracker_patch(config, f"/api/tasks/{task_id}", payload)
    except TrackerRequestError as exc:
        print(f"callback for task {task_id} failed: {exc}", file=sys.stderr)
        telegram_post(
            config,
            "answerCallbackQuery",
            {**answer, "text": CALLBACK_MESSAGES["failed"][lang].format(task_id=task_id), "show_alert": True},
        )
        return
    telegram_post(config, "answerCallbackQuery", {**answer, "text": f"#{task_id}: {confirmation}"})
    original_text = str(message.get("text") or "")
    if original_text and message.get("message_id"):
        telegram_post(
            config,
            "editMessageText",
            {
                "chat_id": message["chat"]["id"],
                "message_id": message["message_id"],
                "text": f"{original_text}\n\n{confirmation}",
            },
        )


def send_reply(config: AdapterConfig, message: dict[str, Any], text: str) -> None:
    telegram_post(
        config,
        "sendMessage",
        {
            "chat_id": message["chat"]["id"],
            "text": text,
            "reply_to_message_id": message.get("message_id"),
        },
    )


def handle_reply_command(
    config: AdapterConfig, message: dict[str, Any], task_id: int, text: str, *, echo: bool = False
) -> None:
    lang = assistant_lang()
    if not text:
        send_reply(config, message, REPLY_MESSAGES["empty"][lang])
        return
    action = classify_reply_action(text)
    if config.dry_run:
        print(f"dry-run: reply command {action} for task {task_id}: {text[:80]}")
        return
    try:
        task = tracker_get(config, f"/api/tasks/{task_id}")
    except TrackerRequestError as exc:
        if "404" in str(exc):
            send_reply(config, message, REPLY_MESSAGES["not_found"][lang].format(task_id=task_id))
        else:
            print(f"reply command for task {task_id} failed: {exc}", file=sys.stderr)
        return
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    note = f"— {stamp} (Telegram): {text}"
    description = (task.get("description") or "").rstrip()
    updates: dict[str, Any] = {"description": f"{description}\n\n{note}" if description else note}
    if action in REPLY_STATUS:
        updates["status"] = REPLY_STATUS[action]
    try:
        tracker_patch(config, f"/api/tasks/{task_id}", updates)
    except TrackerRequestError as exc:
        print(f"reply command for task {task_id} failed: {exc}", file=sys.stderr)
        send_reply(config, message, CALLBACK_MESSAGES["failed"][lang].format(task_id=task_id))
        return
    confirmation = REPLY_MESSAGES[action][lang].format(task_id=task_id)
    if echo:
        confirmation = f"🎙 «{text}»\n\n{confirmation}"
    send_reply(config, message, confirmation)


def telegram_file_path(config: AdapterConfig, file_id: str) -> str | None:
    try:
        response = requests.get(
            f"https://api.telegram.org/bot{config.telegram_bot_token}/getFile",
            params={"file_id": file_id},
            timeout=30,
        )
        payload = response.json()
        if response.ok and payload.get("ok"):
            return str(payload["result"]["file_path"])
        print(f"getFile failed: {sanitize_error(payload, config)}", file=sys.stderr)
    except (requests.RequestException, ValueError, KeyError) as exc:
        print(f"getFile failed: {sanitize_error(exc, config)}", file=sys.stderr)
    return None


def download_telegram_file(config: AdapterConfig, file_path: str, destination: Path) -> bool:
    try:
        response = requests.get(
            f"https://api.telegram.org/file/bot{config.telegram_bot_token}/{file_path}",
            timeout=60,
        )
        if not response.ok:
            print(f"file download failed with HTTP {response.status_code}", file=sys.stderr)
            return False
        destination.write_bytes(response.content)
        return True
    except (requests.RequestException, OSError) as exc:
        print(f"file download failed: {sanitize_error(exc, config)}", file=sys.stderr)
        return False


def voice_task_title(transcript: str, limit: int = 120) -> str:
    text = " ".join(transcript.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",.;:—-")
    return f"{cut}…"


def handle_voice_message(config: AdapterConfig, message: dict[str, Any]) -> None:
    import tempfile

    import speech_to_text

    lang = assistant_lang()
    media = message.get("voice") or message.get("video_note") or {}
    duration = int(media.get("duration") or 0)
    if duration > VOICE_MAX_SECONDS:
        send_reply(
            config,
            message,
            REPLY_MESSAGES["voice_too_long"][lang].format(duration=duration, limit=VOICE_MAX_SECONDS),
        )
        return
    ok, reason = speech_to_text.available()
    if not ok:
        send_reply(config, message, REPLY_MESSAGES["voice_stub"][lang].format(reason=reason))
        return
    file_path = telegram_file_path(config, str(media.get("file_id") or ""))
    if file_path is None:
        send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
        return
    with tempfile.TemporaryDirectory(prefix="pta-voice-") as workdir:
        audio = Path(workdir) / (Path(file_path).name or "voice.oga")
        if not download_telegram_file(config, file_path, audio):
            send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
            return
        transcript = speech_to_text.transcribe(audio, lang="ru" if lang == "ru" else None)
    if not transcript:
        send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
        return

    reply_command = parse_reply_command(message, config.bot_id)
    if reply_command is not None:
        log_transcript(f"reply #{reply_command[0]}", transcript)
        handle_reply_command(config, message, reply_command[0], transcript, echo=True)
        return

    intent, task_number = detect_voice_intent(transcript)
    if intent == "task_query":
        log_transcript(f"query #{task_number}", transcript)
        try:
            task = tracker_get(config, f"/api/tasks/{task_number}")
        except TrackerRequestError as exc:
            if "404" in str(exc):
                send_reply(config, message, REPLY_MESSAGES["not_found"][lang].format(task_id=task_number))
            else:
                print(f"voice query for task {task_number} failed: {exc}", file=sys.stderr)
                send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
            return
        answer = compose_task_answer(task, lang)
        send_voice_answer(config, message, f"🎙 «{transcript}»\n\n{answer}", spoken=answer)
        return
    if intent == "summary":
        log_transcript("query summary", transcript)
        try:
            summary = tracker_get(config, "/api/agent/queue/summary")
        except TrackerRequestError as exc:
            print(f"voice summary query failed: {exc}", file=sys.stderr)
            send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
            return
        answer = compose_summary_answer(summary, lang)
        send_voice_answer(config, message, f"🎙 «{transcript}»\n\n{answer}", spoken=answer)
        return

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    title = voice_task_title(transcript)
    try:
        task = tracker_post(
            config,
            "/api/agent/tasks",
            {
                "title": title,
                "description": f"{transcript}\n\n— {stamp} (Telegram, голосовое)"
                if lang == "ru"
                else f"{transcript}\n\n— {stamp} (Telegram, voice note)",
                "origin": "telegram",
                "source_name": config.source_name,
            },
        )
    except TrackerRequestError as exc:
        print(f"voice task creation failed: {exc}", file=sys.stderr)
        send_reply(config, message, REPLY_MESSAGES["voice_failed"][lang])
        return
    log_transcript(f"created #{task.get('id')}", transcript)
    send_reply(
        config,
        message,
        REPLY_MESSAGES["voice_created"][lang].format(
            transcript=transcript, task_id=task.get("id"), title=title
        ),
    )


def _merge_business_counts(metrics: RunMetrics, counts: dict[str, int] | None) -> None:
    for field in ("items_checked", "candidates", "created", "duplicates", "ignored", "suppressed"):
        setattr(metrics, field, getattr(metrics, field) + int((counts or {}).get(field, 0)))


def _business_active(config: AdapterConfig, business_state: dict[str, Any] | None) -> bool:
    return config.business is not None and business_state is not None and not config.dry_run


def process_update(
    config: AdapterConfig, update: dict[str, Any], business_state: dict[str, Any] | None = None
) -> RunMetrics:
    metrics = RunMetrics()
    if telegram_business.is_business_update(update):
        if _business_active(config, business_state):
            try:
                _merge_business_counts(
                    metrics, telegram_business.handle_business_update(config, business_state, update)
                )
            except telegram_business.business_journal.JournalWriteError:
                # Do not acknowledge a Business update that is absent from the
                # durable journal. The supervisor restarts with the old offset.
                raise
            except Exception as exc:  # the business side-channel must never break polling
                print(f"business update failed: {sanitize_error(exc, config)}", file=sys.stderr)
        return metrics
    callback = update.get("callback_query")
    if callback is not None:
        if str(callback.get("data") or "").startswith("cand:"):
            message = callback.get("message") or {}
            if _business_active(config, business_state) and message and is_allowed_chat(config, message):
                try:
                    _merge_business_counts(
                        metrics, telegram_business.handle_business_callback(config, business_state, callback)
                    )
                except Exception as exc:  # same guard: candidate cards must not kill the loop
                    print(f"business callback failed: {sanitize_error(exc, config)}", file=sys.stderr)
            return metrics
        handle_callback(config, callback)
        return metrics
    message = update.get("message") or update.get("edited_message") or {}
    if not message or not is_allowed_chat(config, message):
        return metrics
    # Command traffic short-circuits before the ingest/ledger path. Voice is
    # checked first: a voice reply has no text, so the reply branch would
    # otherwise swallow it as an empty command before transcription.
    if message.get("voice") or message.get("video_note"):
        if not config.dry_run:
            handle_voice_message(config, message)
        return metrics
    reply_command = parse_reply_command(message, config.bot_id)
    if reply_command is not None:
        handle_reply_command(config, message, *reply_command)
        return metrics
    metrics.items_checked = 1
    text = message.get("text") or ""
    source_item_id, content_fingerprint = source_item_identity(message)
    if not config.dry_run and not should_process_item(config, source_item_id, content_fingerprint):
        metrics.suppressed = 1
        return metrics
    tasks = parse_tasks_from_text(text)
    metrics.candidates = len(tasks)
    if config.dry_run:
        if tasks:
            post_to_task_assistant(config, build_ingest_payload(message, tasks, source_id=config.source_id))
        return metrics
    if not tasks:
        record_decision(
            config,
            source_item_id=source_item_id,
            content_fingerprint=content_fingerprint,
            decision="ignored",
            reason="No supported task prefix produced an actionable task",
        )
        metrics.ignored = 1
        return metrics
    result = post_to_task_assistant(config, build_ingest_payload(message, tasks, source_id=config.source_id))
    created = list(result.get("created") or [])
    duplicates = list(result.get("duplicates") or [])
    metrics.created = len(created)
    metrics.duplicates = len(duplicates)
    decision = "created" if created else "duplicate"
    task_records = created or duplicates
    record_decision(
        config,
        source_item_id=source_item_id,
        content_fingerprint=content_fingerprint,
        decision=decision,
        reason=f"Normalized {len(tasks)} candidate(s): {len(created)} created, {len(duplicates)} duplicate",
        task_id=task_records[0].get("id") if task_records else None,
    )
    return metrics


def main() -> int:
    config = load_config()
    business_state: dict[str, Any] | None = None
    if config.business is not None and not config.dry_run:
        business_state = telegram_business.load_state(config.business.state_path)
        if config.business.analysis_mode == "collect_only":
            telegram_business.initialize_journal(config, business_state)
    offset = read_offset(config.state_path)
    pending_metrics = RunMetrics()
    last_health_report_at = 0.0
    retry_delay = max(1.0, config.poll_interval)
    while True:
        try:
            updates = get_updates(config, offset)
        except SourceReadError as exc:
            if not config.dry_run:
                try:
                    report_source_health(
                        config,
                        status=exc.health_status,
                        metrics=pending_metrics,
                        error_code=exc.error_code,
                        error_message=sanitize_error(exc, config)[:2000],
                    )
                except TrackerRequestError as report_error:
                    print(f"health report failed: {report_error}", file=sys.stderr)
            if config.once or exc.health_status not in {"unavailable", "rate_limited", "failed"}:
                raise
            delay = (
                max(1.0, exc.retry_after)
                if exc.retry_after is not None
                else min(config.max_retry_interval, max(1.0, retry_delay))
            )
            time.sleep(delay)
            retry_delay = min(config.max_retry_interval, retry_delay * 2)
            continue
        retry_delay = max(1.0, config.poll_interval)
        for update in updates:
            pending_metrics.add(process_update(config, update, business_state))
            offset = int(update["update_id"]) + 1
            if not config.dry_run:
                write_offset(config.state_path, offset)
        if business_state is not None:
            try:
                _merge_business_counts(pending_metrics, telegram_business.tick(config, business_state))
            except Exception as exc:  # analysis is best-effort; polling must survive
                print(f"business tick failed: {sanitize_error(exc, config)}", file=sys.stderr)
            if telegram_business.consume_dirty(business_state):
                telegram_business.save_state(config.business.state_path, business_state)
        now = time.monotonic()
        if not config.dry_run and (config.once or now - last_health_report_at >= config.health_report_interval):
            report_source_health(config, status="healthy", metrics=pending_metrics)
            pending_metrics = RunMetrics()
            last_health_report_at = now
        if config.once:
            return 0
        time.sleep(config.poll_interval)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except RuntimeError as exc:
        print(f"adapter error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
