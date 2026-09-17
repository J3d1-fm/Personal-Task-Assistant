"""Conversation identity, quiet-window and delivery regressions; synthetic chats only."""

import json
from copy import deepcopy

import pytest
from test_telegram_business import _allow_review, _business_config, _business_message, _config, _fresh_state
from test_telegram_business import telegram_business as b

_save_state = b.save_state


def _candidate(anchor=1, evidence=None, related=None, title="Оплатить «бэту»"):
    return dict(
        source_message_id=anchor,
        source_message_ids=evidence or [anchor],
        existing_source_message_id=related,
        state="open",
        remaining_action=title,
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


def _run(state, candidates, review=_allow_review):
    return b._analyze_chat(
        _config(),
        state,
        "777",
        run_analysis=lambda *_: json.dumps({"candidates": candidates}),
        run_review=review,
    )


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def telegram(config, method, payload, **kwargs):
        seen.append((method, payload))
        return {"message_id": 555}

    monkeypatch.setattr(b, "_telegram_call", telegram)
    monkeypatch.setattr(b, "_ledger_should_process", lambda *a: True)
    monkeypatch.setattr(b, "_ledger_record", lambda *a, **k: None)
    monkeypatch.setattr(b, "save_state", lambda *a: None)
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


@pytest.mark.parametrize("with_prior_chatter", [False, True])
def test_outgoing_request_cannot_become_owner_task_even_if_model_says_keep(calls, with_prior_chatter):
    state = _fresh_state()
    if with_prior_chatter:
        _buffer(state, 1, "Доброе утро")
        _run(state, [])
    _buffer(state, 2, "Сможешь оплатить лицензию и вернуть мне расходы?", True)
    result = _run(state, [_candidate(2)], review=lambda *_: pytest.fail("Direction mismatch needs no LLM review"))
    assert not calls and result["suppressed"] == 1
    assert state["chats"]["777"]["analyzed_through"] == 2


def test_incoming_contact_promise_cannot_be_owner_commitment(calls):
    state = _fresh_state()
    _buffer(state, 1, "Я сам оплачу лицензию")
    assert _run(state, [{**_candidate(), "kind": "self_commitment"}])["candidates"] == 0
    assert not calls


def test_explicit_owner_commitment_still_delivered(calls):
    state = _fresh_state()
    _buffer(state, 1, "Я сам оплачу лицензию завтра", True)
    assert _run(state, [{**_candidate(), "kind": "self_commitment"}])["candidates"] == 1
    card = state["candidates"]["777:1"]
    assert card["action_message_id"] == 1 and card["action_out"] is True


def test_action_author_is_distinct_from_current_acknowledgement(calls):
    state = _fresh_state()
    _buffer(state, 1, "Скинь отчёт завтра")
    _buffer(state, 2, "Хорошо", True)
    candidate = {**_candidate(2, evidence=[1, 2]), "action_message_id": 1}
    assert _run(state, [candidate])["candidates"] == 1
    assert state["candidates"]["777:2"]["action_out"] is False


def test_model_cannot_borrow_unrelated_context_author(calls):
    state = _fresh_state()
    _buffer(state, 1, "Привет")
    _run(state, [])
    _buffer(state, 2, "Оплати, пожалуйста", True)
    _run(state, [{**_candidate(2), "action_message_id": 1}])
    assert not calls
    assert state["chats"]["777"]["analyzed_through"] == 1


def test_clarification_keeps_verified_origin_after_buffer_eviction(calls):
    state = _fresh_state()
    _buffer(state, 1, "Скинь отчёт")
    _run(state, [_candidate()])
    state["chats"]["777"]["messages"] = []
    state = json.loads(json.dumps(state))
    _buffer(state, 2, "Это отчёт Gamma", True)
    _run(state, [_candidate(2, related=1, title="Отчёт Gamma")])
    assert [method for method, _ in calls] == ["sendMessage", "editMessageText"]
    assert state["candidates"]["777:1"]["action_message_id"] == 1


def test_invalid_direction_on_update_preserves_existing_card(calls):
    state = _fresh_state()
    _buffer(state, 1, "Скинь отчёт")
    _run(state, [_candidate()])
    previous = deepcopy(state["candidates"])
    _buffer(state, 2, "А ты пришли фото", True)
    _run(state, [{**_candidate(2, related=1), "action_message_id": 2}])
    assert state["candidates"] == previous
    assert len(calls) == 1 and state["chats"]["777"]["analyzed_through"] == 1


@pytest.mark.parametrize("sender", [None, 12345])
def test_missing_or_unknown_sender_never_becomes_owner(calls, sender):
    state = _fresh_state()
    message = _business_message(777, 1, "Я пришлю отчёт")
    message["from"] = {"id": sender} if sender else {}
    b.handle_business_update(_config(), state, {"business_message": message})
    assert state["chats"]["777"]["messages"][0]["out"] is None
    _run(state, [{**_candidate(), "kind": "self_commitment"}])
    assert not calls and state["chats"]["777"]["analyzed_through"] == 0


def test_forwarded_request_does_not_establish_owner_commitment(calls):
    state = _fresh_state()
    message = _business_message(777, 1, "Я оплачу сегодня", sender_id=99)
    message["forward_origin"] = {"type": "hidden_user", "sender_user_name": "Somebody"}
    b.handle_business_update(_config(), state, {"business_message": message})
    _run(state, [{**_candidate(), "kind": "self_commitment"}])
    assert not calls


def test_review_keep_must_reference_actual_action(calls):
    state = _fresh_state()
    _buffer(state, 1, "Отправь отчёт")
    _buffer(state, 2, "Хорошо", True)
    _run(state, [_candidate(evidence=[1, 2])], review=lambda *_: json.dumps({"reviews": [_review(1, "keep", [2])]}))
    assert not calls and state["chats"]["777"]["analyzed_through"] == 0


@pytest.mark.parametrize("status", ["accepted", "ignored", "seen", "resolved"])
def test_legacy_nonpending_followup_cannot_stall_independent_request(calls, status):
    state = _fresh_state()
    _buffer(state, 2, "Хорошо, помню", True)
    chat = state["chats"]["777"]
    chat["intents"] = {"1": {"source_message_id": 1, "source_message_ids": [1], "status": status}}
    _buffer(state, 3, "Ещё пришли отчёт")
    result = _run(state, [_candidate(2, related=1), _candidate(3, title="Прислать отчёт")])
    assert result["candidates"] == 1 and set(state["candidates"]) == {"777:3"}
    assert chat["analyzed_through"] == 3 and chat["intents"]["1"]["status"] == status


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


@pytest.mark.parametrize("resolution", ["fulfilled", "cancelled"])
def test_already_resolved_request_never_sends_a_card(calls, resolution):
    state = _fresh_state()
    _buffer(state, 1, "Какой код ошибки?")
    _buffer(state, 2, "Timeout", True)
    result = _run(state, [{**_candidate(evidence=[1, 2]), "state": resolution, "remaining_action": ""}])
    assert not calls
    assert result["candidates"] == 0
    assert state["chats"]["777"]["analyzed_through"] == 2
    assert state["chats"]["777"]["intents"]["1"]["status"] == "resolved"


def test_later_completion_retires_pending_card_and_old_button(calls, monkeypatch):
    state = _fresh_state()
    _buffer(state, 1, "Пришли код ошибки")
    _run(state, [_candidate(title="Прислать код ошибки")])
    old = deepcopy(state["candidates"]["777:1"])
    _buffer(state, 2, "Timeout", True)
    resolved = {**_candidate(2, related=1), "state": "fulfilled", "remaining_action": ""}
    assert _run(state, [resolved])["candidates"] == 0
    assert set(state["candidates"]) == set()
    assert calls[-1][0] == "editMessageText"
    assert calls[-1][1]["chat_id"] == "99"
    assert calls[-1][1]["reply_markup"] == {"inline_keyboard": []}
    state = json.loads(json.dumps(state))
    assert b._recent_intents(state, "777")[0]["status"] == "resolved"
    monkeypatch.setattr(b, "_ingest_candidate", lambda *a: pytest.fail("Resolved card cannot create a task"))
    b.handle_business_callback(
        _config(),
        state,
        {
            "id": "stale",
            "from": {"id": 99},
            "data": f"cand:take:777:1:{old['revision']}",
            "message": {"message_id": 555, "chat": {"id": 99}, "text": b.build_candidate_card(old, "en")},
        },
    )


@pytest.mark.parametrize("failure", ["ledger", "edit"])
def test_retirement_failure_preserves_pending_window_for_retry(calls, monkeypatch, failure):
    state = _fresh_state()
    _buffer(state, 1, "Пришли код ошибки")
    _run(state, [_candidate()])
    _buffer(state, 2, "Timeout", True)
    if failure == "ledger":

        def fail(*args, **kwargs):
            raise b.BusinessTrackerError("temporary")

        monkeypatch.setattr(b, "_ledger_record", fail)
    else:
        monkeypatch.setattr(b, "_telegram_call", lambda *a, **k: None)
    _run(state, [{**_candidate(2, related=1), "state": "fulfilled", "remaining_action": ""}])
    assert "777:1" in state["candidates"]
    assert state["chats"]["777"]["analyzed_through"] == 1


@pytest.mark.parametrize("patch", [{"state": "open", "remaining_action": ""}, {"state": "fulfilled"}, {"state": None}])
def test_unassessed_or_contradictory_completion_state_is_not_delivered(calls, patch):
    state = _fresh_state()
    _buffer(state, 1, "Пришли код ошибки")
    _run(state, [{**_candidate(), **patch}])
    assert not calls
    assert state["chats"]["777"]["analyzed_through"] == 0


def test_completion_of_accepted_task_does_not_change_tracker(calls, monkeypatch):
    state = _fresh_state()
    _buffer(state, 1, "Пришли отчёт")
    _run(state, [_candidate()])
    accepted = state["candidates"].pop("777:1")
    b._remember_intent(state, accepted, "accepted", 42)
    monkeypatch.setattr(b, "_tracker_call", lambda *a, **k: pytest.fail("Must not auto-close an accepted task"))
    _buffer(state, 2, "Отправил", True)
    _run(state, [{**_candidate(2, related=1), "state": "fulfilled", "remaining_action": ""}])
    assert len(calls) == 1
    assert b._recent_intents(state, "777")[0]["status"] == "accepted"


def test_failed_retirement_is_durable_and_blocks_old_button(calls, monkeypatch, tmp_path):
    state = _fresh_state()
    _buffer(state, 1, "Пришли код ошибки")
    _run(state, [_candidate()])
    old = deepcopy(state["candidates"]["777:1"])
    _buffer(state, 2, "Timeout", True)
    config = _config(business=_business_config(state_path=tmp_path / "state.json"))
    monkeypatch.setattr(b, "save_state", _save_state)
    monkeypatch.setattr(b, "_telegram_call", lambda *a, **k: None)
    resolved = {**_candidate(2, related=1), "state": "fulfilled", "remaining_action": ""}
    b._analyze_chat(config, state, "777", run_analysis=lambda *_: json.dumps({"candidates": [resolved]}))
    reloaded = b.load_state(config.business.state_path)
    assert reloaded["candidates"]["777:1"]["retiring"] is True
    monkeypatch.setattr(b, "_ingest_candidate", lambda *a: pytest.fail("Retiring card cannot create task"))
    b.handle_business_callback(
        config,
        reloaded,
        {
            "id": "stale",
            "from": {"id": 99},
            "data": f"cand:take:777:1:{old['revision']}",
            "message": {"message_id": 555, "chat": {"id": 99}, "text": b.build_candidate_card(old, "en")},
        },
    )
    monkeypatch.setattr(b, "_telegram_call", lambda *a, **k: {})
    b._analyze_chat(config, reloaded, "777", run_analysis=lambda *_: '{"candidates": []}')
    assert "777:1" not in reloaded["candidates"]
    assert reloaded["chats"]["777"]["analyzed_through"] == 2


def test_legacy_pending_retirement_uses_quote_fingerprint(calls, monkeypatch):
    import hashlib

    state = _fresh_state()
    _buffer(state, 1, "Пришли код ошибки")
    _run(state, [_candidate()])
    card = state["candidates"]["777:1"]
    card.pop("fingerprint")
    recorded = []
    monkeypatch.setattr(b, "_ledger_record", lambda *a, **k: recorded.append(a[2]))
    assert b._retire_candidate_card(_config(), state, card)
    assert recorded == [hashlib.sha256(card["quote"].encode()).hexdigest()]


@pytest.mark.parametrize(
    "description,expected", [("Bad Request: message is not modified", {}), ("message not found", None)]
)
def test_only_identical_telegram_edit_is_retry_success(monkeypatch, description, expected):
    from types import SimpleNamespace

    monkeypatch.setattr(
        b.requests,
        "post",
        lambda *a, **k: SimpleNamespace(
            status_code=400,
            ok=False,
            text="",
            json=lambda: {"ok": False, "description": description},
        ),
    )
    assert b._telegram_call(_config(), "editMessageText", {"chat_id": "99", "message_id": 123}) == expected


def _review(anchor=1, decision="discard", evidence=None):
    return {
        "source_message_id": anchor,
        "decision": decision,
        "evidence_message_ids": evidence or [anchor],
        "reason": "Owner already answered",
    }


def test_review_rejects_invented_remaining_action_before_delivery(calls):
    state = _fresh_state()
    _buffer(state, 1, "Пробуем новый формат?")
    _buffer(state, 2, "Можно попробовать, не уверен в результате", True)
    _buffer(state, 3, "Понимаю, только тест покажет")
    result = _run(
        state,
        [_candidate(evidence=[1, 2, 3], title="Решить ещё раз")],
        review=lambda *_: json.dumps({"reviews": [_review(evidence=[2, 3])]}),
    )
    assert not calls
    assert result["candidates"] == 0
    assert state["chats"]["777"]["analyzed_through"] == 3


def test_review_rejection_withdraws_related_pending_card(calls):
    state = _fresh_state()
    _buffer(state, 1, "Пробуем новый формат?")
    _run(state, [_candidate()])
    _buffer(state, 2, "Можно попробовать", True)
    _run(state, [_candidate(2, related=1)], review=lambda *_: json.dumps({"reviews": [_review(2)]}))
    assert [method for method, _ in calls] == ["sendMessage", "editMessageText"]
    assert not state["candidates"]


@pytest.mark.parametrize(
    "response",
    [
        None,
        "not json",
        '{"reviews": []}',
        json.dumps({"reviews": [_review(), _review()]}),
        json.dumps({"reviews": [_review(987)]}),
        json.dumps({"reviews": [_review(evidence=[987])]}),
        json.dumps({"reviews": [{**_review(), "decision": "maybe"}]}),
    ],
)
def test_incomplete_review_does_not_deliver_or_acknowledge_window(calls, response):
    state = _fresh_state()
    _buffer(state, 1, "Пришли договор")
    _run(state, [_candidate()], review=lambda *_: response)
    assert not calls
    assert state["chats"]["777"]["analyzed_through"] == 0
    _run(state, [_candidate()])
    assert len(calls) == 1


def test_one_review_per_positive_batch_keeps_independent_open_action(calls):
    state = _fresh_state()
    _buffer(state, 1, "Вопрос уже отвечен")
    _buffer(state, 2, "Пришли договор")
    reviews = []

    def review(_config, prompt):
        reviews.append(prompt)
        return json.dumps({"reviews": [_review(), _review(2, "keep")]})

    result = _run(state, [_candidate(), _candidate(2)], review=review)
    assert result["candidates"] == 1
    assert len(reviews) == 1
    assert set(state["candidates"]) == {"777:2"}


def test_empty_or_fulfilled_extraction_does_not_call_reviewer(calls):
    state = _fresh_state()
    _buffer(state, 1, "Вопрос уже отвечен")
    _run(state, [], review=lambda *_: pytest.fail("No positive batch to review"))
    _buffer(state, 2, "Другой вопрос тоже уже отвечен")
    _run(
        state,
        [{**_candidate(2), "state": "fulfilled", "remaining_action": ""}],
        review=lambda *_: pytest.fail("No open candidates to review"),
    )
    assert not calls
