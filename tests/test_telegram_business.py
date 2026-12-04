import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))

import telegram_business  # noqa: E402
import telegram_polling_adapter as telegram_adapter  # noqa: E402
from telegram_business import BusinessConfig  # noqa: E402
from telegram_polling_adapter import AdapterConfig  # noqa: E402


def _business_config(**overrides) -> BusinessConfig:
    values = {
        "notify_chat_id": "99",
        "state_path": Path(".adapter_state/test_business.json"),
        "analyze_lull": 60.0,
        "analyze_max_wait": 600.0,
        "context_messages": 5,
        "buffer_limit": 6,
        "text_limit": 300,
        "max_candidates": 3,
        "claude_bin": None,
        "model": None,
        "analyze_timeout": 30.0,
        "voice_max_seconds": 60,
        "attachments_dir": Path(".adapter_state/test_attachments"),
        "attachment_max_mb": 20,
        "min_confidence": 0.6,
        "ignore_chat_ids": frozenset(),
    }
    values.update(overrides)
    return BusinessConfig(**values)


def _config(**overrides) -> AdapterConfig:
    values = {
        "telegram_bot_token": "123456:SECRET-TOKEN",
        "task_tracker_url": "http://127.0.0.1:8000",
        "task_tracker_api_key": "key",
        "allowed_chat_ids": {99},
        "allow_all_chats": False,
        "state_path": Path(".adapter_state/test.json"),
        "poll_timeout": 1,
        "poll_interval": 0.1,
        "source_id": "telegram:test",
        "source_name": "Test Telegram",
        "health_report_interval": 300,
        "max_retry_interval": 300,
        "dry_run": False,
        "once": True,
        "business": _business_config(),
    }
    values.update(overrides)
    return AdapterConfig(**values)


def _fresh_state() -> dict:
    return {
        "version": 1,
        "connections": {"conn-1": {"user_id": 99, "is_enabled": True}},
        "chats": {},
        "candidates": {},
    }


def _allow_review(_config, prompt):
    proposed = json.loads(prompt.split("PROPOSED CARDS (unverified model hypotheses):\n")[1].split("\nEND OF DATA.")[0])
    return json.dumps(
        {
            "reviews": [
                {
                    "source_message_id": item["source_message_id"],
                    "decision": "keep",
                    "evidence_message_ids": [item.get("action_message_id") or item["source_message_id"]],
                    "reason": "Unanswered synthetic request",
                }
                for item in proposed
            ]
        }
    )


def _business_message(chat_id: int, message_id: int, text: str, *, sender_id: int | None = None) -> dict:
    return {
        "business_connection_id": "conn-1",
        "message_id": message_id,
        "chat": {"id": chat_id, "type": "private", "first_name": "Ivan", "last_name": "Petrov"},
        "from": {"id": sender_id if sender_id is not None else chat_id},
        "text": text,
    }


@pytest.fixture(autouse=True)
def _clean_lang(monkeypatch):
    monkeypatch.delenv("ASSISTANT_LANG", raising=False)


@pytest.fixture
def telegram_calls(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_call(config, method, payload, **kwargs):
        calls.append((method, payload))
        if method == "sendMessage":
            return {"message_id": 555, "chat": {"id": 99}}
        return {"value": True}

    monkeypatch.setattr(telegram_business, "_telegram_call", fake_call)
    return calls


class _TrackerCalls(list):
    """Recorded (path, payload) pairs plus per-path canned responses."""

    def __init__(self):
        super().__init__()
        self.responses = {
            "/api/agent/ingestion/check": {"items": [{"should_process": True}]},
            "/api/agent/ingestion/decisions": {},
            "/api/agent/ingest/context": {"created": [{"id": 42}], "duplicates": []},
        }


@pytest.fixture
def tracker_calls(monkeypatch):
    calls = _TrackerCalls()

    def fake_call(config, method, path, payload):
        calls.append((path, payload))
        return dict(calls.responses[path])

    monkeypatch.setattr(telegram_business, "_tracker_call", fake_call)
    return calls


def test_business_config_disabled_by_default(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BUSINESS_TASKS", raising=False)
    assert telegram_business.load_business_config() is None


def test_business_config_requires_notify_chat(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BUSINESS_TASKS", "1")
    monkeypatch.delenv("TELEGRAM_NOTIFY_CHAT_ID", raising=False)
    with pytest.raises(SystemExit):
        telegram_business.load_business_config()


def test_business_config_reads_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BUSINESS_TASKS", "true")
    monkeypatch.setenv("TELEGRAM_NOTIFY_CHAT_ID", "77")
    monkeypatch.setenv("BUSINESS_IGNORE_CHAT_IDS", "5, 6")
    config = telegram_business.load_business_config()
    assert config is not None
    assert config.notify_chat_id == "77"
    assert config.ignore_chat_ids == frozenset({5, 6})


def test_is_business_update():
    assert telegram_business.is_business_update({"business_message": {}})
    assert telegram_business.is_business_update({"deleted_business_messages": {}})
    assert not telegram_business.is_business_update({"message": {}})


def test_buffer_records_direction():
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "привет")})
    telegram_business.handle_business_update(
        config, state, {"business_message": _business_message(777, 2, "ок, сделаю", sender_id=99)}
    )
    chat = state["chats"]["777"]
    assert chat["title"] == "Ivan Petrov"
    assert [(m["id"], m["out"]) for m in chat["messages"]] == [(1, False), (2, True)]
    assert telegram_business.consume_dirty(state) is True


def test_buffer_ignores_configured_chats_and_groups():
    config = _config(business=_business_config(ignore_chat_ids=frozenset({777})))
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "hi")})
    group = _business_message(888, 1, "hi")
    group["chat"]["type"] = "group"
    telegram_business.handle_business_update(config, state, {"business_message": group})
    assert state["chats"] == {}


def test_edited_message_respects_watermark():
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 5, "old")})
    state["chats"]["777"]["analyzed_through"] = 5
    telegram_business.handle_business_update(
        config, state, {"edited_business_message": _business_message(777, 5, "new")}
    )
    assert state["chats"]["777"]["messages"][0]["text"] == "old"
    telegram_business.handle_business_update(
        config, state, {"edited_business_message": _business_message(777, 6, "fresh")}
    )
    assert [m["id"] for m in state["chats"]["777"]["messages"]] == [5, 6]


def test_buffer_trims_to_limit():
    config = _config()
    state = _fresh_state()
    for message_id in range(1, 9):
        telegram_business.handle_business_update(
            config, state, {"business_message": _business_message(777, message_id, f"msg {message_id}")}
        )
    messages = state["chats"]["777"]["messages"]
    assert len(messages) == 6
    assert messages[0]["id"] == 3


def test_deleted_messages_dropped():
    config = _config()
    state = _fresh_state()
    for message_id in (1, 2, 3):
        telegram_business.handle_business_update(
            config, state, {"business_message": _business_message(777, message_id, f"msg {message_id}")}
        )
    telegram_business.handle_business_update(
        config,
        state,
        {
            "deleted_business_messages": {
                "business_connection_id": "conn-1",
                "chat": {"id": 777, "type": "private"},
                "message_ids": [1, 3],
            }
        },
    )
    assert [m["id"] for m in state["chats"]["777"]["messages"]] == [2]


def test_media_markers_without_stt():
    config = _config()
    state = _fresh_state()
    photo = _business_message(777, 1, "")
    photo.pop("text")
    photo["photo"] = [{"file_id": "x"}]
    photo["caption"] = "чек за оборудование"
    telegram_business.handle_business_update(config, state, {"business_message": photo})
    assert state["chats"]["777"]["messages"][0]["text"] == "[photo] чек за оборудование"


def test_connection_notification_warns_about_rights(telegram_calls):
    config = _config()
    state = _fresh_state()
    connection = {
        "id": "conn-1",
        "user": {"id": 99, "first_name": "Phil"},
        "is_enabled": True,
        "rights": {"can_reply": True, "can_read_messages": True, "can_delete_all_messages": False},
    }
    telegram_business.handle_business_update(config, state, {"business_connection": connection})
    assert state["connections"]["conn-1"]["is_enabled"] is True
    assert state["connections"]["conn-1"]["extra_rights"] == ["can_read_messages", "can_reply"]
    assert len(telegram_calls) == 1
    method, payload = telegram_calls[0]
    assert method == "sendMessage"
    assert payload["chat_id"] == "99"
    assert "can_reply" in payload["text"]


def test_parse_candidates_validates_everything():
    raw = (
        "```json\n"
        + json.dumps(
            {
                "candidates": [
                    {"source_message_id": 5, "kind": "request", "title": "Отправить отчёт", "confidence": 0.9},
                    {"source_message_id": 5, "kind": "request", "title": "Дубль", "confidence": 0.9},
                    {"source_message_id": 6, "kind": "chatter", "title": "Не тот вид", "confidence": 0.9},
                    {"source_message_id": 7, "kind": "request", "title": "Слабый", "confidence": 0.2},
                    {"source_message_id": 99, "kind": "request", "title": "Чужой id", "confidence": 0.9},
                    {
                        "source_message_id": 8,
                        "kind": "self_commitment",
                        "title": "Оплатить хостинг",
                        "due": "2026-09-01",
                        "confidence": 0.8,
                    },
                    {
                        "source_message_id": 9,
                        "kind": "request",
                        "title": "Кривая дата",
                        "due": "завтра",
                        "confidence": 0.8,
                    },
                ]
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    result = telegram_business.parse_candidates(raw, {5, 6, 7, 8, 9})
    assert [(c["source_message_id"], c["kind"], c["due"]) for c in result] == [
        (5, "request", None),
        (8, "self_commitment", "2026-09-01"),
        (9, "request", None),
    ]
    assert telegram_business.parse_candidates("не json", {1}) == []
    assert telegram_business.parse_candidates("", {1}) == []


def test_tick_waits_for_lull():
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "привет")})

    def engine(config, prompt):  # pragma: no cover - must not run
        raise AssertionError("analysis must wait for the lull")

    now = state["chats"]["777"]["last_activity"]
    counts = telegram_business.tick(config, state, now=now + 10, run_analysis=engine)
    assert counts == {"items_checked": 0, "candidates": 0, "suppressed": 0}


def test_tick_analyzes_and_sends_card(telegram_calls, tracker_calls):
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(
        config, state, {"business_message": _business_message(777, 1, "Привет! Скинь договор до пятницы")}
    )
    prompts: list[str] = []

    def engine(config, prompt):
        prompts.append(prompt)
        return json.dumps(
            {
                "candidates": [
                    {
                        "source_message_id": 1,
                        "kind": "request",
                        "title": "Скинуть договор",
                        "state": "open",
                        "remaining_action": "Скинуть договор",
                        "details": "Иван ждёт договор до пятницы.",
                        "due": None,
                        "confidence": 0.9,
                    }
                ]
            },
            ensure_ascii=False,
        )

    now = state["chats"]["777"]["last_activity"]
    counts = telegram_business.tick(config, state, now=now + 120, run_analysis=engine, run_review=_allow_review)
    assert counts["candidates"] == 1
    assert counts["items_checked"] == 1
    assert len(prompts) == 1
    assert "Скинь договор" in prompts[0]
    chat = state["chats"]["777"]
    assert chat["analyzed_through"] == 1
    assert chat["suggested"] == [1]
    card = state["candidates"]["777:1"]
    assert card["card_message_id"] == 555
    assert card["quote"] == "Привет! Скинь договор до пятницы"
    sent = [payload for method, payload in telegram_calls if method == "sendMessage"]
    assert len(sent) == 1
    assert "Скинуть договор" in sent[0]["text"]
    assert sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("cand:take:777:1:")
    ledger_paths = [path for path, _ in tracker_calls]
    assert ledger_paths == ["/api/agent/ingestion/check", "/api/agent/ingestion/decisions"]
    decision = tracker_calls[1][1]
    assert decision["decision"] == "needs_review"
    assert decision["source_item_id"] == "telegram:business:777:1"


def test_tick_suppressed_by_ledger(telegram_calls, tracker_calls):
    tracker_calls.responses["/api/agent/ingestion/check"] = {"items": [{"should_process": False}]}
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "напомни")})

    def engine(config, prompt):
        return json.dumps(
            {
                "candidates": [
                    {
                        "source_message_id": 1,
                        "kind": "request",
                        "title": "Напомнить",
                        "confidence": 0.9,
                        "state": "open",
                        "remaining_action": "Напомнить",
                    }
                ]
            }
        )

    now = state["chats"]["777"]["last_activity"]
    counts = telegram_business.tick(config, state, now=now + 120, run_analysis=engine, run_review=_allow_review)
    assert counts == {"items_checked": 1, "candidates": 0, "suppressed": 1}
    assert state["candidates"] == {}
    assert state["chats"]["777"]["suggested"] == [1]
    assert [method for method, _ in telegram_calls] == []


def test_analysis_failure_retries_without_discarding_messages():
    config = _config()
    state = _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "hi")})

    def engine(config, prompt):
        return None

    chat = state["chats"]["777"]
    now = chat["last_activity"]
    for expected_failures in (1, 2, 3, 4):
        telegram_business.tick(config, state, now=now + 1000 * expected_failures, run_analysis=engine)
        assert chat["analyzed_through"] == 0
        assert chat["failures"] == expected_failures
    assert chat["retry_at"] > now


def test_callback_take_creates_task(telegram_calls, tracker_calls):
    config = _config()
    state = _fresh_state()
    state["candidates"]["777:5"] = {
        "source_message_id": 5,
        "kind": "request",
        "title": "Скинуть договор",
        "details": "Иван ждёт договор.",
        "due": "2026-08-29",
        "chat_id": "777",
        "chat_title": "Ivan Petrov",
        "quote": "Скинь договор до пятницы",
        "card_message_id": 555,
        "created_at": "2026-08-24T10:00:00+00:00",
    }
    callback = {
        "id": "cb-1",
        "from": {"id": 99},
        "data": "cand:take:777:5",
        "message": {
            "message_id": 555,
            "chat": {"id": 99},
            "text": telegram_business.build_candidate_card(state["candidates"]["777:5"], "en"),
        },
    }
    counts = telegram_business.handle_business_callback(config, state, callback)
    assert counts["created"] == 1
    assert state["candidates"] == {}
    ingest_payload = dict(tracker_calls)["/api/agent/ingest/context"]
    task = ingest_payload["tasks"][0]
    assert task["title"] == "Скинуть договор"
    assert task["assignee"] == "me"
    assert task["due_at"] == "2026-08-29T18:00:00Z"
    assert task["external_id"].startswith("telegram:")
    assert ":business:777:5:" in task["external_id"]
    decision = dict(tracker_calls)["/api/agent/ingestion/decisions"]
    assert decision["decision"] == "created"
    assert decision["decided_by"] == "human"
    assert decision["task_id"] == 42
    edits = [payload for method, payload in telegram_calls if method == "editMessageText"]
    assert len(edits) == 1
    assert "#42" in edits[0]["text"]


def test_callback_skip_records_ignored(telegram_calls, tracker_calls):
    config = _config()
    state = _fresh_state()
    state["candidates"]["777:5"] = {
        "source_message_id": 5,
        "kind": "request",
        "title": "Скинуть договор",
        "chat_id": "777",
        "chat_title": "Ivan Petrov",
        "quote": "Скинь договор",
        "card_message_id": 555,
        "created_at": "2026-08-24T10:00:00+00:00",
    }
    callback = {
        "id": "cb-1",
        "from": {"id": 99},
        "data": "cand:skip:777:5",
        "message": {
            "message_id": 555,
            "chat": {"id": 99},
            "text": telegram_business.build_candidate_card(state["candidates"]["777:5"], "en"),
        },
    }
    counts = telegram_business.handle_business_callback(config, state, callback)
    assert counts["ignored"] == 1
    assert state["candidates"] == {}
    decision = dict(tracker_calls)["/api/agent/ingestion/decisions"]
    assert decision["decision"] == "ignored"
    assert decision["decided_by"] == "human"
    paths = [path for path, _ in tracker_calls]
    assert "/api/agent/ingest/context" not in paths


def test_callback_stale_candidate(telegram_calls, tracker_calls):
    config = _config()
    state = _fresh_state()
    callback = {
        "id": "cb-1",
        "from": {"id": 99},
        "data": "cand:take:777:5",
        "message": {
            "message_id": 5,
            "chat": {"id": 99},
            "text": "Old card",
        },
    }
    counts = telegram_business.handle_business_callback(config, state, callback)
    assert counts == {"created": 0, "duplicates": 0, "ignored": 0}
    assert tracker_calls == []
    assert [method for method, _ in telegram_calls] == ["answerCallbackQuery"]


def test_prompt_builder_marks_directions_and_sections(monkeypatch):
    monkeypatch.setenv("ASSISTANT_LANG", "ru")
    context = [{"id": 1, "out": False, "text": "старое сообщение"}]
    pending = [{"id": 2, "out": True, "text": "ок, отправлю вечером"}]
    prompt = telegram_business.build_analysis_prompt(
        "Ivan Petrov", context, pending, suggested=[9], lang="ru", min_confidence=0.6, today="2026-08-24"
    )
    assert '"Ivan Petrov"' in prompt
    assert "#1 CONTACT -> OWNER: старое сообщение" in prompt
    assert "#2 OWNER -> CONTACT: ок, отправлю вечером" in prompt
    assert "[9]" in prompt
    assert "2026-08-24" in prompt
    assert prompt.index("CONTEXT (") < prompt.index("NEW MESSAGES (")


def test_state_roundtrip(tmp_path):
    path = tmp_path / "business.json"
    state = telegram_business.load_state(path)
    state["chats"]["777"] = {"title": "Ivan", "messages": [], "analyzed_through": 0}
    telegram_business.mark_dirty(state)
    assert telegram_business.consume_dirty(state) is True
    assert telegram_business.consume_dirty(state) is False
    telegram_business.save_state(path, state)
    restored = telegram_business.load_state(path)
    assert restored["chats"]["777"]["title"] == "Ivan"
    assert "_dirty" not in restored


def test_process_update_routes_business(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(
        telegram_business, "handle_business_update", lambda config, state, update: seen.append(update) or {"created": 1}
    )
    config = _config()
    state = _fresh_state()
    update = {"update_id": 1, "business_message": _business_message(777, 1, "hi")}
    metrics = telegram_adapter.process_update(config, update, state)
    assert len(seen) == 1
    assert metrics.created == 1


def test_process_update_skips_business_in_dry_run(monkeypatch):
    def explode(config, state, update):  # pragma: no cover - must not run
        raise AssertionError("business handler must not run in dry-run")

    monkeypatch.setattr(telegram_business, "handle_business_update", explode)
    config = _config(dry_run=True)
    update = {"update_id": 1, "business_message": _business_message(777, 1, "hi")}
    metrics = telegram_adapter.process_update(config, update, _fresh_state())
    assert metrics.items_checked == 0
    metrics = telegram_adapter.process_update(_config(), update, None)
    assert metrics.items_checked == 0


def test_process_update_routes_candidate_callbacks(monkeypatch):
    routed: list[str] = []
    monkeypatch.setattr(
        telegram_business,
        "handle_business_callback",
        lambda config, state, callback: routed.append(str(callback["data"])) or {"ignored": 1},
    )
    monkeypatch.setattr(
        telegram_adapter, "handle_callback", lambda config, callback: routed.append("legacy:" + str(callback["data"]))
    )
    config = _config()
    state = _fresh_state()
    candidate_update = {
        "update_id": 1,
        "callback_query": {"id": "cb", "data": "cand:skip:777:5", "message": {"chat": {"id": 99}, "message_id": 1}},
    }
    metrics = telegram_adapter.process_update(config, candidate_update, state)
    assert metrics.ignored == 1
    legacy_update = {
        "update_id": 2,
        "callback_query": {"id": "cb", "data": "task:done:5", "message": {"chat": {"id": 99}, "message_id": 1}},
    }
    telegram_adapter.process_update(config, legacy_update, state)
    assert routed == ["cand:skip:777:5", "legacy:task:done:5"]


def test_foreign_connection_is_not_saved_or_announced(telegram_calls):
    state = _fresh_state()
    original = json.loads(json.dumps(state))
    telegram_business.handle_business_update(
        _config(),
        state,
        {
            "business_connection": {
                "id": "foreign",
                "user": {"id": 123},
                "is_enabled": True,
            }
        },
    )
    assert state == original
    assert telegram_calls == []


@pytest.mark.parametrize(
    "connection",
    [
        None,
        {"user_id": 123, "is_enabled": True},
        {"user_id": 99, "is_enabled": False},
        {"user_id": 99, "is_enabled": True, "extra_rights": ["can_reply"]},
    ],
)
@pytest.mark.parametrize("kind", ["business_message", "edited_business_message", "deleted_business_messages"])
def test_unknown_foreign_disabled_updates_do_not_touch_buffers(connection, kind):
    config, state = _config(), _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "original")})
    if connection is None:
        state["connections"].clear()
    else:
        state["connections"]["conn-1"] = connection
    original = json.loads(json.dumps(state))
    message = _business_message(777, 1, "changed")
    message["message_ids"] = [1]
    telegram_business.handle_business_update(config, state, {kind: message})
    assert state == original


@pytest.mark.parametrize("connected", [False, None])
def test_tick_does_not_analyze_disconnected_or_legacy_buffers(connected):
    config, state = _config(), _fresh_state()
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 1, "pending")})
    if connected is None:
        state["chats"]["777"].pop("business_connection_id")
    else:
        state["connections"]["conn-1"]["is_enabled"] = False

    def forbidden(*args):
        pytest.fail("Unverified conversation reached the model")

    now = state["chats"]["777"]["last_activity"] + 300
    counts = telegram_business.tick(config, state, now=now, run_analysis=forbidden)
    assert counts["items_checked"] == 0


def test_claude_builtin_tools_are_disabled(monkeypatch):
    from types import SimpleNamespace

    commands = []
    monkeypatch.setattr(telegram_business.os, "access", lambda *args: True)

    def run(command, **kwargs):
        commands.append(command)
        assert kwargs["stdin"] == telegram_business.subprocess.DEVNULL
        assert json.loads(Path(command[command.index("--mcp-config") + 1]).read_text()) == {"mcpServers": {}}
        return SimpleNamespace(returncode=0, stdout='{"result":"{\\"candidates\\": []}"}', stderr="")

    monkeypatch.setattr(telegram_business.subprocess, "run", run)
    config = _config(business=_business_config(claude_bin="/fake/claude"))
    assert telegram_business._run_claude(config, "synthetic") == '{"candidates": []}'
    assert commands[0][commands[0].index("--tools") + 1] == ""
    assert "--strict-mcp-config" in commands[0]


def test_state_file_permissions_are_private(tmp_path):
    import stat

    path = tmp_path / "private" / "business.json"
    telegram_business.save_state(path, _fresh_state())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("sender,chat", [(123, 99), (99, 123), (None, 99)])
def test_foreign_callback_cannot_import_or_send(sender, chat, telegram_calls, tracker_calls):
    state = _fresh_state()
    state["candidates"]["777:5"] = {"title": "private candidate"}
    callback = {"id": "cb", "from": {"id": sender}, "data": "cand:take:777:5", "message": {"chat": {"id": chat}}}
    telegram_business.handle_business_callback(_config(), state, callback)
    assert telegram_calls == tracker_calls == []
    assert "777:5" in state["candidates"]


def test_new_message_cannot_reactivate_a_legacy_or_old_connection_buffer():
    config, state = _config(), _fresh_state()
    state["chats"]["777"] = {
        "title": "legacy",
        "messages": [{"id": 1, "text": "old private content", "buffered_at": 1}],
        "analyzed_through": 0,
        "last_activity": 1,
        "suggested": [],
        "failures": 2,
    }
    telegram_business.handle_business_update(config, state, {"business_message": _business_message(777, 2, "new")})
    assert [m["text"] for m in state["chats"]["777"]["messages"]] == ["new"]
    assert state["chats"]["777"]["failures"] == 0


def _auto_engine(config, prompt):
    return json.dumps(
        {
            "candidates": [
                {
                    "source_message_id": 1,
                    "kind": "request",
                    "title": "Скинуть договор",
                    "state": "open",
                    "remaining_action": "Скинуть договор",
                    "details": "Иван ждёт договор до пятницы.",
                    "due": None,
                    "confidence": 0.9,
                }
            ]
        },
        ensure_ascii=False,
    )


def test_auto_create_makes_unassigned_task_without_button(telegram_calls, tracker_calls):
    config = _config(business=_business_config(auto_create=True))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config, state, {"business_message": _business_message(777, 1, "Привет! Скинь договор до пятницы")}
    )
    now = state["chats"]["777"]["last_activity"]
    counts = telegram_business.tick(config, state, now=now + 120, run_analysis=_auto_engine, run_review=_allow_review)
    assert counts["candidates"] == 1
    assert state["candidates"] == {}
    assert state["chats"]["777"]["analyzed_through"] == 1
    assert state["chats"]["777"]["intents"]["1"]["status"] == "accepted"
    assert state["chats"]["777"]["intents"]["1"]["task_id"] == 42
    task = dict(tracker_calls)["/api/agent/ingest/context"]["tasks"][0]
    assert task["assignee"] == "unassigned"
    decision = dict(tracker_calls)["/api/agent/ingestion/decisions"]
    assert decision["decision"] == "created"
    assert decision["decided_by"] == "adapter"
    sent = [payload for method, payload in telegram_calls if method == "sendMessage"]
    assert len(sent) == 1
    assert "#42" in sent[0]["text"]
    assert "Скинуть договор" in sent[0]["text"]
    buttons = sent[0]["reply_markup"]["inline_keyboard"]
    assert buttons == [[{"text": "🙈 Not a task", "callback_data": "cand:undo:42"}]]
    assert state["auto_tasks"]["42"]["item_id"] == "telegram:business:777:1"


def test_auto_create_tracker_failure_keeps_window(telegram_calls, tracker_calls):
    tracker_calls.responses["/api/agent/ingest/context"] = {"created": [], "duplicates": []}
    config = _config(business=_business_config(auto_create=True))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config, state, {"business_message": _business_message(777, 1, "Скинь договор")}
    )
    now = state["chats"]["777"]["last_activity"]
    telegram_business.tick(config, state, now=now + 120, run_analysis=_auto_engine, run_review=_allow_review)
    assert int(state["chats"]["777"].get("analyzed_through") or 0) == 0
    assert not [m for m, _ in telegram_calls if m == "sendMessage"]


def test_undo_cancels_auto_task(telegram_calls, tracker_calls):
    tracker_calls.responses["/api/tasks/42"] = {"id": 42, "status": "cancelled"}
    config = _config(business=_business_config(auto_create=True))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config, state, {"business_message": _business_message(777, 1, "Скинь договор")}
    )
    now = state["chats"]["777"]["last_activity"]
    telegram_business.tick(config, state, now=now + 120, run_analysis=_auto_engine, run_review=_allow_review)
    tracker_calls.clear()
    callback = {
        "id": "cb-9",
        "from": {"id": 99},
        "data": "cand:undo:42",
        "message": {"message_id": 555, "chat": {"id": 99}, "text": "📥 New task #42"},
    }
    counts = telegram_business.handle_business_callback(config, state, callback)
    assert counts["ignored"] == 1
    assert tracker_calls[0] == ("/api/tasks/42", {"status": "cancelled"})
    decision = dict(tracker_calls)["/api/agent/ingestion/decisions"]
    assert decision["decision"] == "ignored" and decision["decided_by"] == "human"
    assert state["auto_tasks"] == {}
    assert state["chats"]["777"]["intents"]["1"]["status"] == "ignored"
    # A second press is stale and touches nothing.
    tracker_calls.clear()
    telegram_business.handle_business_callback(config, state, callback)
    assert tracker_calls == []


def test_undo_from_foreign_user_is_ignored(telegram_calls, tracker_calls):
    config = _config(business=_business_config(auto_create=True))
    state = _fresh_state()
    state["auto_tasks"] = {"42": {"item_id": "x", "fingerprint": "f", "chat_id": "777", "source_message_id": 1}}
    callback = {"id": "cb", "from": {"id": 5}, "data": "cand:undo:42", "message": {"chat": {"id": 99}}}
    telegram_business.handle_business_callback(config, state, callback)
    assert tracker_calls == [] and "42" in state["auto_tasks"]


# --- attachments --------------------------------------------------------------


def _document_message(chat_id: int, message_id: int, *, name: str, caption: str, size: int = 2048) -> dict:
    return {
        "business_connection_id": "conn-1",
        "message_id": message_id,
        "chat": {"id": chat_id, "type": "private", "first_name": "Ivan", "last_name": "Petrov"},
        "from": {"id": chat_id},
        "caption": caption,
        "document": {"file_id": "AgACdoc", "file_name": name, "file_size": size},
    }


@pytest.fixture
def file_downloads(monkeypatch, telegram_calls):
    """Stub the file half of the Bot API: getFile plus the file download URL."""
    requested: list[str] = []

    class _Response:
        ok = True
        content = b"%PDF-1.4 fake deck\n"

    def fake_get(url, **_kwargs):
        requested.append(url)
        return _Response()

    def fake_call(config, method, payload, **kwargs):
        telegram_calls.append((method, payload))
        if method == "getFile":
            return {"file_path": "documents/file_1.pdf"}
        if method == "sendMessage":
            return {"message_id": 555, "chat": {"id": 99}}
        return {"value": True}

    monkeypatch.setattr(telegram_business, "_telegram_call", fake_call)
    monkeypatch.setattr(telegram_business.requests, "get", fake_get)
    return requested


def test_document_is_saved_and_its_path_reaches_the_task(
    tmp_path, monkeypatch, telegram_calls, tracker_calls, file_downloads
):
    business = _business_config(auto_create=True, attachments_dir=tmp_path / "attachments")
    config = _config(business=business)
    state = _fresh_state()
    telegram_business.handle_business_update(
        config,
        state,
        {"business_message": _document_message(777, 1, name="Investor Deck v14.pdf", caption="Посмотри дек")},
    )

    record = state["chats"]["777"]["messages"][0]
    saved = Path(record["attachment"]["path"])
    assert saved.read_bytes().startswith(b"%PDF")
    assert saved.parent == tmp_path / "attachments" / "777"
    assert saved.name == "1-Investor_Deck_v14.pdf"
    # file_id stays in the buffer so the same file can be fetched again by hand.
    assert record["attachment"]["file_id"] == "AgACdoc"
    assert "getFile" in [method for method, _payload in telegram_calls]

    now = state["chats"]["777"]["last_activity"]
    telegram_business.tick(config, state, now=now + 120, run_analysis=_auto_engine, run_review=_allow_review)
    task = dict(tracker_calls)["/api/agent/ingest/context"]["tasks"][0]
    assert str(saved) in task["description"]
    card = [payload for method, payload in telegram_calls if method == "sendMessage"][0]
    assert str(saved) in card["text"]


def test_oversized_document_keeps_file_id_without_downloading(telegram_calls, file_downloads):
    config = _config(business=_business_config(attachment_max_mb=1))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config,
        state,
        {
            "business_message": _document_message(
                777, 1, name="huge.pdf", caption="вот", size=5 * 1024 * 1024
            )
        },
    )
    attachment = state["chats"]["777"]["messages"][0]["attachment"]
    assert attachment["skipped"] == "too_large"
    assert "path" not in attachment
    assert attachment["file_id"] == "AgACdoc"
    assert file_downloads == []
    assert "getFile" not in [method for method, _payload in telegram_calls]


def test_executable_extension_is_not_written_to_disk(tmp_path, telegram_calls, file_downloads):
    config = _config(business=_business_config(attachments_dir=tmp_path / "attachments"))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config,
        state,
        {"business_message": _document_message(777, 1, name="installer.command", caption="запусти")},
    )
    attachment = state["chats"]["777"]["messages"][0]["attachment"]
    assert attachment["skipped"] == "extension_not_allowed"
    assert not (tmp_path / "attachments").exists()
    assert file_downloads == []


def test_largest_photo_size_is_the_one_saved(tmp_path, telegram_calls, file_downloads):
    config = _config(business=_business_config(attachments_dir=tmp_path / "attachments"))
    state = _fresh_state()
    message = _business_message(777, 1, "")
    message.pop("text")
    message["caption"] = "посмотри афишу"
    message["photo"] = [
        {"file_id": "thumb", "file_size": 900},
        {"file_id": "full", "file_size": 90000},
    ]
    telegram_business.handle_business_update(config, state, {"business_message": message})
    attachment = state["chats"]["777"]["messages"][0]["attachment"]
    assert attachment["file_id"] == "full"
    assert Path(attachment["path"]).name == "1-photo.jpg"


def test_attachment_path_never_leaks_into_the_analyzed_text(tmp_path, telegram_calls, file_downloads):
    config = _config(business=_business_config(attachments_dir=tmp_path / "attachments"))
    state = _fresh_state()
    telegram_business.handle_business_update(
        config,
        state,
        {"business_message": _document_message(777, 1, name="deck.pdf", caption="Посмотри дек")},
    )
    record = state["chats"]["777"]["messages"][0]
    assert record["text"] == "[file deck.pdf] Посмотри дек"
    assert str(tmp_path) not in record["text"]
