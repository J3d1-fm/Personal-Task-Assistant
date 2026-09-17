"""Daily collector/snapshot/one-list delivery; no real Telegram or LLM calls."""

from dataclasses import replace
from datetime import datetime

import pytest
from test_telegram_business import _business_config, _business_message, _config, _fresh_state

from automation import business_digest as d

b = d.business
j = d.journal


@pytest.fixture
def config(tmp_path):
    business = _business_config(state_path=tmp_path / "business.json", analysis_mode="collect_only")
    config = _config(business=business)
    b.save_state(business.state_path, _fresh_state())
    return config


def collect(config, mid=1, text="Пришли отчёт", *, out=False, now=100):
    state = b.load_state(config.business.state_path)
    b._buffer_message(config, state, _business_message(777, mid, text, sender_id=99 if out else 777), edited=False, now=now)
    b.save_state(config.business.state_path, state)
    return state


def root(config):
    return j.journal_path(config.business.state_path).parent


def evening(day=17, hour=18):
    return datetime(2026, 9, day, hour, tzinfo=d.TZ)


def report(window="2026-09-17", mid=1):
    return {"window_id": window, "items": [{
        "chat_id": "777", "title": "Прислать отчёт", "details": "До завтра", "kind": "request",
        "action_message_id": mid, "source_message_ids": [mid], "state": "open", "remaining_action": "Прислать отчёт",
    }]}


def test_collect_only_never_runs_model_or_sends_cards(config, monkeypatch):
    monkeypatch.setattr(b, "_run_claude", lambda *a: pytest.fail("No daytime model"))
    monkeypatch.setattr(b, "_telegram_call", lambda *a: pytest.fail("No daytime cards"))
    state = collect(config)
    assert b.tick(config, state, now=10**12) == {"items_checked": 0, "candidates": 0, "suppressed": 0}
    assert j.read_events(config.business.state_path, 0, 200)[0][0]["message"]["out"] is False


def test_journal_retains_day_beyond_rolling_buffer(config):
    for mid in range(1, 18):
        collect(config, mid)
    assert len(b.load_state(config.business.state_path)["chats"]["777"]["messages"]) == 6
    assert len(j.read_events(config.business.state_path, 0, 200)[0]) == 17


def test_journal_failure_is_not_swallowed_or_acknowledged(config, monkeypatch):
    def fail(*a, **k):
        raise j.JournalWriteError("disk full")
    monkeypatch.setattr(j, "append_event", fail)
    with pytest.raises(j.JournalWriteError):
        d.adapter.process_update(config, {"business_message": _business_message(777, 1, "request")}, _fresh_state())


def test_partial_journal_tail_is_repaired_before_redelivery(config):
    collect(config)
    path = j.journal_path(config.business.state_path)
    with path.open("ab") as h:
        h.write(b'{"interrupted":')
    collect(config, 2)
    events, offset = j.read_events(config.business.state_path, 0, 200)
    assert len(events) == 2 and offset == path.stat().st_size
    assert path.stat().st_mode & 0o777 == 0o600


def test_cutoff_uses_dubai_and_includes_exact_1800():
    assert d.latest_cutoff(evening(hour=17)) == evening(16)
    assert d.latest_cutoff(evening()) == evening()


def test_snapshot_is_stable_while_collector_appends(config):
    collect(config, now=evening().timestamp() - 1)
    first = d.prepare(config, root(config), now=evening())
    collect(config, 2, now=evening().timestamp() + 1)
    second = d.prepare(config, root(config), now=evening(hour=19))
    assert first == second and first["new_messages"] == 1
    d.submit(config, root(config), {"window_id": first["window_id"], "items": []})
    assert d.prepare(config, root(config), now=evening(18))["new_messages"] == 1


def test_unsent_old_snapshot_includes_later_answers_on_catchup(config):
    collect(config, now=evening().timestamp() - 1)
    d.prepare(config, root(config), now=evening())
    collect(config, 2, "Уже отправил", out=True, now=evening().timestamp() + 60)
    current = d.prepare(config, root(config), now=evening(18))
    assert current["window_id"] == "2026-09-18" and current["new_messages"] == 2
    assert d.read_json(root(config) / "2026-09-17/window.json")["status"] == "superseded"


def test_edit_and_delete_reconcile_before_analysis(config):
    collect(config)
    collect(config, text="Не нужен отчёт")
    collect(config, 2, "Привет")
    j.append_event(config.business.state_path, {
        "type": "delete", "chat_id": "777", "business_connection_id": "conn-1", "message_ids": [2],
    }, now=101)
    d.prepare(config, root(config), now=evening())
    chat = d.read_json(root(config) / "2026-09-17/chat-777.json")
    assert len(chat["messages"]) == 1 and chat["messages"][0]["text"] == "Не нужен отчёт"


def test_empty_day_is_quiet_and_not_reprocessed(config):
    collect(config)
    d.prepare(config, root(config), now=evening())
    result = d.submit(config, root(config), {"window_id": "2026-09-17", "items": []},
                      sender=lambda *a: pytest.fail("Nothing actionable means no notification"))
    assert result["status"] == "empty"
    assert d.prepare(config, root(config), now=evening())["status"] == "already_completed"


def test_send_one_list_and_checkpoint_without_touching_poller(config):
    collect(config)
    collect(config, 2, "Ещё пришли документ")
    before = config.business.state_path.read_bytes()
    d.prepare(config, root(config), now=evening())
    data = report()
    data["items"] += report(mid=2)["items"]
    calls = []
    result = d.submit(config, root(config), data, sender=lambda c, text, run: calls.append(text) or {"message_id": 500})
    assert result["count"] == 2 and len(calls) == 1 and "1." in calls[0] and "2." in calls[0]
    assert config.business.state_path.read_bytes() == before
    assert d.prepare(config, root(config), now=evening())["status"] == "already_completed"


def test_outgoing_request_and_unknown_action_cannot_send(config):
    collect(config, out=True)
    d.prepare(config, root(config), now=evening())
    with pytest.raises(ValueError, match="author"):
        d.submit(config, root(config), report())
    assert d.read_json(root(config) / "2026-09-17/window.json")["status"] == "prepared"


def test_uncertain_send_never_blindly_retries(config):
    collect(config)
    d.prepare(config, root(config), now=evening())
    with pytest.raises(RuntimeError, match="uncertain"):
        d.submit(config, root(config), report(), sender=lambda *a: None)
    with pytest.raises(RuntimeError, match="uncertain"):
        d.submit(config, root(config), report(), sender=lambda *a: pytest.fail("No resend"))
    assert d.read_json(root(config) / "checkpoint.json").get("offset", 0) == 0


def test_known_delivery_after_checkpoint_crash_is_not_resent(config, monkeypatch):
    collect(config)
    d.prepare(config, root(config), now=evening())
    original = d.finish_checkpoint
    monkeypatch.setattr(d, "finish_checkpoint", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        d.submit(config, root(config), report(), sender=lambda *a: {"message_id": 500})
    monkeypatch.setattr(d, "finish_checkpoint", original)
    assert d.prepare(config, root(config), now=evening())["status"] == "already_completed"


def test_revoked_connection_blocks_delivery(config):
    collect(config)
    d.prepare(config, root(config), now=evening())
    state = b.load_state(config.business.state_path)
    state["connections"]["conn-1"]["is_enabled"] = False
    b.save_state(config.business.state_path, state)
    with pytest.raises(RuntimeError, match="connection changed"):
        d.submit(config, root(config), report())


def test_bootstrap_preserves_context_without_relisting_old_cards(config):
    state = collect(config)
    j.journal_path(config.business.state_path).unlink()
    state["chats"]["777"]["analyzed_through"] = 1
    state["chats"]["777"]["intents"] = {"1": {"source_message_id": 1, "title": "Old card", "status": "pending"}}
    b.initialize_journal(config, state)
    events, _ = j.read_events(config.business.state_path, 0, 10**12)
    assert d.fold_events({}, events)["777"]["new_message_ids"] == []


def test_long_list_uses_one_document_not_multiple_messages(config, tmp_path, monkeypatch):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(d.requests, "post", lambda url, **kw: calls.append(kw) or SimpleNamespace(
        ok=True, json=lambda: {"ok": True, "result": {"message_id": 500}}))
    monkeypatch.setattr(b, "_telegram_call", lambda *a: pytest.fail("No chunked messages"))
    assert d.send_list(config, "A" * 5000, tmp_path)["message_id"] == 500
    assert len(calls) == 1 and calls[0]["data"]["chat_id"] == "99"


def test_collector_configuration_rejects_typo(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BUSINESS_TASKS", "1")
    monkeypatch.setenv("TELEGRAM_NOTIFY_CHAT_ID", "99")
    monkeypatch.setenv("BUSINESS_ANALYSIS_MODE", "collet")
    with pytest.raises(SystemExit, match="BUSINESS_ANALYSIS_MODE"):
        b.load_business_config()


def test_ignorelisted_chat_never_enters_journal(config):
    config = replace(config, business=replace(config.business, ignore_chat_ids=frozenset({777})))
    collect(config)
    assert not j.journal_path(config.business.state_path).exists()


@pytest.mark.parametrize("media", ["text", "photo", "voice"])
def test_collection_preserves_completion_beyond_old_text_limit(config, monkeypatch, media):
    text = "Контекст " * 500 + "Уже сделано, больше ничего не нужно"
    message = _business_message(777, 1, text if media == "text" else "")
    message["reply_to_message"] = {"message_id": 0 + 42, "text": text}
    if media == "photo":
        message.update(photo=[{}], caption=text)
    if media == "voice":
        message["voice"] = {"file_id": "test"}
        monkeypatch.setattr(b, "_transcribe_voice", lambda *a: text)
    b._buffer_message(config, _fresh_state(), message, edited=False, now=100)
    recorded = j.read_events(config.business.state_path, 0, 200)[0][0]["message"]
    assert recorded["text"].endswith(text) and recorded["reply_text"] == text


@pytest.mark.parametrize("tail", [b"", b'{"type":"baseline","chats":'])
def test_interrupted_bootstrap_recovers_once(config, tail):
    path = j.journal_path(config.business.state_path)
    path.parent.mkdir()
    path.write_bytes(tail)
    state = _fresh_state()
    state["chats"]["777"] = {"messages": [{"id": 1, "text": "Earlier context", "out": False}],
                              "business_connection_id": "conn-1", "analyzed_through": 1}
    b.initialize_journal(config, state)
    b.initialize_journal(config, state)
    events, _ = j.read_events(config.business.state_path, 0, 10**12)
    assert len(events) == 1 and events[0]["type"] == "baseline"
    assert events[0]["chats"]["777"]["messages"][0]["text"] == "Earlier context"


@pytest.mark.parametrize("failed_fsync", [1, 2])
def test_durability_failure_prevents_delivery(config, monkeypatch, failed_fsync):
    collect(config)
    d.prepare(config, root(config), now=evening())
    calls = 0

    def fail_fsync(fd):
        nonlocal calls
        calls += 1
        if calls == failed_fsync:
            raise OSError("Cannot persist delivery status")

    monkeypatch.setattr(d.os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="persist"):
        d.submit(config, root(config), report(), sender=lambda *a: pytest.fail("No send without durable state"))
