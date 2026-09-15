"""Conversation identity, quiet-window and delivery regressions; synthetic chats only."""

import json
from copy import deepcopy

import pytest
from test_telegram_business import _business_config, _business_message, _config, _fresh_state
from test_telegram_business import telegram_business as b


def _candidate(anchor=1, evidence=None, related=None, title="Оплатить «бэту»"):
    return dict(
        source_message_id=anchor,
        source_message_ids=evidence or [anchor],
        existing_source_message_id=related,
        kind="request",
        title=title,
        details="После поступления средств; перевод Нине.",
        confidence=0.9,
        due=None,
    )


def _buffer(state, mid, text, out=False):
    b.handle_business_update(
        _config(), state, {"business_message": _business_message(777, mid, text, sender_id=99 if out else 777)}
    )


def _run(state, candidates):
    return b._analyze_chat(_config(), state, "777", run_analysis=lambda *_: json.dumps({"candidates": candidates}))


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def telegram(config, method, payload, **kwargs):
        seen.append((method, payload))
        return {"message_id": 555}

    monkeypatch.setattr(b, "_telegram_call", telegram)
    monkeypatch.setattr(b, "_ledger_should_process", lambda *a: True)
    monkeypatch.setattr(b, "_ledger_record", lambda *a, **k: None)
    return seen


def test_grouped_request_promise_has_one_card_and_all_quotes(calls):
    state = _fresh_state()
    _buffer(state, 1, "Оплати «бэту» после поступления средств")
    _buffer(state, 2, "Да, первым делом переведу Нине", True)
    _buffer(state, 3, "Она как раз вернулась", True)
    result = _run(state, [_candidate(evidence=[1, 2, 3]), _candidate(2)])
    assert result["candidates"] == 1
    assert len(calls) == 1
    assert all(text in calls[0][1]["text"] for text in ["поступления", "Нине", "вернулась"])
    assert state["candidates"]["777:1"]["source_message_ids"] == [1, 2, 3]


def test_independent_actions_keep_two_cards(calls):
    state = _fresh_state()
    _buffer(state, 1, "Оплати сервер")
    _buffer(state, 2, "Ещё надо отправить отчёт")
    assert _run(state, [_candidate(), _candidate(2, title="Отправить отчёт")])["candidates"] == 2


def test_later_clarification_updates_pending_card_and_survives_reload(calls):
    state = _fresh_state()
    _buffer(state, 1, "Оплати «бэту»")
    _run(state, [_candidate()])
    state = json.loads(json.dumps(state))
    _buffer(state, 2, "Это лицензия BetaKit", True)
    _run(state, [_candidate(2, related=1, title="Оплатить лицензию BetaKit")])
    assert [method for method, _ in calls] == ["sendMessage", "editMessageText"]
    assert set(state["candidates"]) == {"777:1"}
    assert state["candidates"]["777:1"]["source_message_ids"] == [1, 2]
    assert calls[-1][1]["chat_id"] == "99"
    assert "cand:take:777:1" in str(calls[-1][1]["reply_markup"])


@pytest.mark.parametrize("status", ["accepted", "ignored", "seen"])
def test_resolved_intent_acknowledgement_creates_no_second_card(calls, status):
    state = _fresh_state()
    _buffer(state, 1, "Отправь отчёт")
    _run(state, [_candidate(title="Отправить отчёт")])
    candidate = state["candidates"].pop("777:1")
    b._remember_intent(state, candidate, status, 42 if status == "accepted" else None)
    _buffer(state, 2, "Хорошо, отправлю вечером", True)
    result = _run(state, [_candidate(2, related=1, title="Отправить отчёт")])
    assert result["candidates"] == 0
    assert len(calls) == 1
    assert b._recent_intents(state, "777")[0]["status"] == status


def test_unknown_prior_intent_reference_retries_instead_of_losing_window(calls):
    state = _fresh_state()
    _buffer(state, 1, "Оплати сервер")
    _run(state, [_candidate(related=987)])
    assert not calls
    assert state["chats"]["777"]["analyzed_through"] == 0


@pytest.mark.parametrize("failure", ["ledger", "send"])
def test_delivery_failure_retries_without_duplicate_successful_sibling(calls, monkeypatch, failure):
    state = _fresh_state()
    _buffer(state, 1, "Оплати сервер")
    _buffer(state, 2, "Отправь отчёт")
    telegram = b._telegram_call
    if failure == "ledger":

        def ledger(config, item, *args):
            if item.endswith(":2"):
                raise b.BusinessTrackerError("temporary")
            return True

        monkeypatch.setattr(b, "_ledger_should_process", ledger)
    else:
        monkeypatch.setattr(
            b,
            "_telegram_call",
            lambda c, m, p, **kw: None if "Отправить отчёт" in p.get("text", "") else telegram(c, m, p),
        )
    candidates = [_candidate(), _candidate(2, title="Отправить отчёт")]
    _run(state, candidates)
    assert state["chats"]["777"]["analyzed_through"] == 0
    assert len(calls) == 1
    state = json.loads(json.dumps(state))
    monkeypatch.setattr(b, "_ledger_should_process", lambda *a: True)
    monkeypatch.setattr(b, "_telegram_call", telegram)
    _run(state, candidates)
    assert len(calls) == 2
    assert state["chats"]["777"]["analyzed_through"] == 2


def test_failed_edit_keeps_original_and_retries(calls, monkeypatch):
    state = _fresh_state()
    _buffer(state, 1, "Оплати сервер")
    _run(state, [_candidate()])
    original = deepcopy(state["candidates"]["777:1"])
    _buffer(state, 2, "Лицензия BetaKit", True)
    monkeypatch.setattr(b, "_telegram_call", lambda *a, **k: None)
    _run(state, [_candidate(2, related=1, title="Оплатить BetaKit")])
    assert state["chats"]["777"]["analyzed_through"] == 1
    assert state["candidates"]["777:1"] == original


def test_max_wait_cannot_interrupt_active_conversation(monkeypatch):
    state = _fresh_state()
    _buffer(state, 1, "Надо обсудить договор")
    chat = state["chats"]["777"]
    start = chat["last_activity"]
    chat["messages"][0]["buffered_at"] = start - 4000
    config = _config(business=_business_config(analyze_lull=600, analyze_max_wait=3600))
    invoked = []

    def engine(*args):
        invoked.append(args)
        return '{"candidates": []}'

    b.tick(config, state, now=start + 30, run_analysis=engine)
    assert not invoked
    b.tick(config, state, now=start + 121, run_analysis=engine)
    assert len(invoked) == 1


def test_default_ten_minute_lull(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BUSINESS_TASKS", "1")
    monkeypatch.setenv("TELEGRAM_NOTIFY_CHAT_ID", "99")
    monkeypatch.delenv("BUSINESS_ANALYZE_LULL", raising=False)
    assert b.load_business_config().analyze_lull == 600


def test_reply_relation_is_kept_in_prompt():
    state = _fresh_state()
    message = _business_message(777, 2, "Ок, сделаю", sender_id=99)
    message["reply_to_message"] = {"message_id": 1, "text": "Отправь отчёт"}
    b.handle_business_update(_config(), state, {"business_message": message})
    line = b._transcript_line(state["chats"]["777"]["messages"][0], "ru")
    assert "reply_to=#1: Отправь отчёт" in line


def test_candidate_identity_stable_after_clarification_and_clock_change(monkeypatch):
    payloads = []
    monkeypatch.setattr(b, "_tracker_call", lambda c, m, p, data: payloads.append(data) or {"created": [{"id": 42}]})
    candidate = {**_candidate(), "chat_id": "777", "chat_title": "Contact", "quote": "Original"}
    b._ingest_candidate(_config(), candidate)
    b._ingest_candidate(_config(), {**candidate, "title": "Уточнённое название", "details": "Уточнение"})
    assert payloads[0]["tasks"][0]["external_id"] == payloads[1]["tasks"][0]["external_id"]


def test_malformed_model_output_keeps_window():
    state = _fresh_state()
    _buffer(state, 1, "Отправь отчёт")
    b._analyze_chat(_config(), state, "777", run_analysis=lambda *_: "not json")
    assert state["chats"]["777"]["analyzed_through"] == 0


def test_overflow_delivered_next_tick_without_losing_fourth_intent(calls):
    state = _fresh_state()
    for mid in range(1, 5):
        _buffer(state, mid, f"Independent request {mid}")
    candidates = [_candidate(mid, title=f"Independent task {mid}") for mid in range(1, 5)]
    _run(state, candidates)
    assert len(calls) == 3
    assert state["chats"]["777"]["analyzed_through"] == 0
    _run(state, candidates)
    assert sum(method == "sendMessage" for method, _ in calls) == 4
    assert state["chats"]["777"]["analyzed_through"] == 4


def test_unknown_source_id_in_valid_json_keeps_window(calls):
    state = _fresh_state()
    _buffer(state, 1, "Отправь отчёт")
    _run(state, [_candidate(987)])
    assert state["chats"]["777"]["analyzed_through"] == 0
    assert not calls


def test_retry_changed_anchor_matches_existing_evidence(calls, monkeypatch):
    state = _fresh_state()
    for mid in [1, 2, 3]:
        _buffer(state, mid, f"Message {mid}")
    original_call = b._telegram_call
    monkeypatch.setattr(
        b, "_telegram_call", lambda c, m, p, **kw: None if "Sibling" in p.get("text", "") else original_call(c, m, p)
    )
    _run(state, [_candidate(1, evidence=[1, 2]), _candidate(3, title="Sibling")])
    monkeypatch.setattr(b, "_telegram_call", original_call)
    _run(state, [_candidate(2), _candidate(3, title="Sibling")])
    assert sum(method == "sendMessage" for method, _ in calls) == 2
    assert set(state["candidates"]) == {"777:1", "777:3"}


@pytest.mark.parametrize("change", ["text", "message_id"])
def test_stale_confirmation_does_not_create_task(calls, monkeypatch, change):
    state = _fresh_state()
    _buffer(state, 1, "Original request")
    _run(state, [_candidate()])
    card = state["candidates"]["777:1"]
    callback = {
        "id": "callback",
        "from": {"id": 99},
        "data": "cand:take:777:1",
        "message": {"message_id": 555, "chat": {"id": 99}, "text": b.build_candidate_card(card, "en")},
    }
    callback["message"][change] = "Old text" if change == "text" else 999

    def ingest(*args):
        raise AssertionError("Stale card must not create a task")

    monkeypatch.setattr(b, "_ingest_candidate", ingest)
    assert b.handle_business_callback(_config(), state, callback)["created"] == 0
    assert "777:1" in state["candidates"]


def test_old_button_hash_cannot_approve_new_card_text(calls, monkeypatch):
    state = _fresh_state()
    _buffer(state, 1, "Original request")
    _run(state, [_candidate()])
    old_callback = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    _buffer(state, 2, "Clarification", True)
    _run(state, [_candidate(2, related=1, title="Changed title")])
    current = state["candidates"]["777:1"]
    callback = {
        "id": "cb",
        "from": {"id": 99},
        "data": old_callback,
        "message": {"message_id": 555, "chat": {"id": 99}, "text": b.build_candidate_card(current, "en")},
    }

    def ingest(*args):
        raise AssertionError("The old button cannot approve the changed text")

    monkeypatch.setattr(b, "_ingest_candidate", ingest)
    assert b.handle_business_callback(_config(), state, callback)["created"] == 0


def test_malformed_existing_reference_does_not_advance_window(calls):
    state = _fresh_state()
    _buffer(state, 1, "Отправь отчёт")
    _run(state, [_candidate(related="invalid-reference")])
    assert state["chats"]["777"]["analyzed_through"] == 0
    assert not calls
