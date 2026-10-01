"""Source-bound explanations; all conversations below are synthetic."""

from copy import deepcopy

import pytest
from test_business_conversation import _buffer, _candidate, _run, calls  # noqa: F401
from test_telegram_business import _fresh_state
from test_telegram_business import telegram_business as b

from automation.business_digest import render_list, validate_items


def sources():
    return [
        {"id": 1, "text": "Оплати пакет «Сигма»", "out": False},
        {"id": 2, "text": "Сначала переведу Артёму", "out": True},
        {"id": 3, "text": "Он сегодня вернулся", "out": True},
    ]


def candidate(**updates):
    item = {**_candidate(evidence=[1, 2, 3], title="Оплатить пакет «Сигма»"), **updates}
    assert b._bind_action_author(item, sources(), None) is True
    return item


def test_legacy_prose_is_replaced_by_literal_action():
    item = candidate(details="Перевести Артёму, так как он вернулся")
    assert b.ground_candidate_details(item, sources())
    assert item["details"] == '#1: «Оплати пакет «Сигма»»'
    assert item["detail_quotes"] == [{"message_id": 1, "quote": sources()[0]["text"]}]


def test_two_verified_excerpts_have_no_invented_causal_glue():
    item = candidate(detail_quotes=[{"message_id": m["id"], "quote": m["text"]} for m in sources()[:2]])
    assert b.ground_candidate_details(item, sources())
    assert item["details"] == '#1: «Оплати пакет «Сигма»»\n#2: «Сначала переведу Артёму»'
    assert len(item["details"]) < 150


@pytest.mark.parametrize("quotes", [
    [{"message_id": 1, "quote": "Оплати пакет «Сигма», так как он вернулся"}],
    [{"message_id": 1, "quote": "Сначала переведу Артёму"}],  # Text from the wrong ID.
    [{"message_id": 999, "quote": "Оплати пакет «Сигма»"}],
    [{"message_id": 1, "quote": "оплати пакет сигма"}],  # No case/punctuation rewriting.
    [{"message_id": 1, "quote": "Оплати Сигма"}],  # No joining disjoint fragments.
    [{"message_id": 1, "quote": sources()[0]["text"]}] * 2,
    "invalid",
])
def test_false_or_unanchored_quotes_fail_closed(quotes):
    item = candidate(detail_quotes=quotes)
    assert not b.ground_candidate_details(item, sources())
    assert item["details"] == ""


def test_quote_cannot_cite_unselected_context():
    item = candidate(source_message_ids=[1], detail_quotes=[
        {"message_id": 1, "quote": sources()[0]["text"]},
        {"message_id": 2, "quote": sources()[1]["text"]},
    ])
    assert not b.ground_candidate_details(item, sources())


def test_clarification_automatically_includes_code_bound_original_action():
    item = candidate(detail_quotes=[{"message_id": 2, "quote": sources()[1]["text"]}])
    assert b.ground_candidate_details(item, sources())
    assert item["detail_quotes"] == [{"message_id": m["id"], "quote": m["text"]} for m in sources()[:2]]
    item = candidate(detail_quotes=[{"message_id": m["id"], "quote": m["text"]} for m in sources()[1:]])
    assert not b.ground_candidate_details(item, sources())  # No room for the required action.


def test_whitespace_only_normalization_and_code_bound_evicted_action():
    item = candidate(detail_quotes=[{"message_id": 1, "quote": "Оплати\nпакет «Сигма»"}])
    assert b.ground_candidate_details(item, [])  # Saved code-bound action_text survives eviction.
    assert "Оплати пакет «Сигма»" in item["details"]


def test_explicit_term_definition_and_cause_remain_literal():
    messages = sources()[:1] + [{"id": 4, "text": "«Сигма» — годовой доступ; оплата нужна, потому что доступ истёк"}]
    item = candidate(source_message_ids=[1, 4], detail_quotes=[
        {"message_id": m["id"], "quote": m["text"]} for m in messages
    ])
    assert b.ground_candidate_details(item, messages)
    assert "годовой доступ; оплата нужна, потому что доступ истёк" in item["details"]


def test_digest_uses_same_source_gate_and_keeps_proposal_boundary():
    window = {"previously_reported": [], "chats": {"777": {
        "title": "Synthetic", "messages": sources(), "new_message_ids": [1, 2, 3],
    }}}
    item = candidate(chat_id="777", details="Перевести, поскольку он вернулся")
    accepted = validate_items(window, [item])
    rendered = render_list("synthetic", accepted)
    assert "поскольку" not in rendered and '#1: «Оплати' in rendered
    assert "В трекер пока не добавлены." in rendered
    forged = deepcopy(item)
    forged["detail_quotes"] = [{"message_id": 1, "quote": "Оплати, так как он вернулся"}]
    with pytest.raises(ValueError, match="Detail quotes"):
        validate_items(window, [forged])


def test_realtime_does_not_send_or_acknowledge_forged_quote(calls):  # noqa: F811
    state = _fresh_state()
    for item in sources():
        _buffer(state, item["id"], item["text"], item["out"])
    item = candidate(detail_quotes=[{"message_id": 1, "quote": "Оплати, так как он вернулся"}])
    result = _run(state, [item], review=lambda *_: pytest.fail("Invalid sources cannot reach review"))
    assert not calls and result["candidates"] == 0
    assert state["chats"]["777"]["analyzed_through"] == 0
    assert state["chats"]["777"]["failures"] == 1


def test_realtime_card_and_saved_confirmation_use_grounded_details(calls):  # noqa: F811
    state = _fresh_state()
    for item in sources():
        _buffer(state, item["id"], item["text"], item["out"])
    assert _run(state, [candidate(details="Перевести, так как он вернулся")])["candidates"] == 1
    saved = state["candidates"]["777:1"]
    assert "так как" not in calls[0][1]["text"]
    assert "так как" not in b._task_description(saved, "ru")
    assert "reply_markup" in calls[0][1]  # Owner confirmation is still required.
