from datetime import datetime, timedelta, timezone

import pytest

from app.schemas import AgentVerification, TaskCreate, TaskUpdate
from app.store import TaskReportConflictError
from tests.test_firestore_task_store import _firestore_store


def verification(task, **changes):
    return {
        "expected_updated_at": task["updated_at"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "reviewer": "independent-review-session",
        "category": "local_artifact",
        "independent_review": True,
        "all_requirements_met": True,
        "human_approval_required": False,
        "remaining_work": "",
        "checks": [{"criterion": "Requested document contains all required sections",
                    "source": "/outputs/report.txt", "observed": "Opened the file and verified every requested section", "passed": True}],
        "report": "Independently opened the result and matched all requirements to the original request.",
        **changes,
    }


def submit(client, headers, task, **changes):
    return client.post(f"/api/agent/tasks/{task['id']}/verify", headers=headers, json=verification(task, **changes))


def test_verify_closes_once_with_audit(client, api_headers, make_task):
    task = make_task(assignee="codex", status="waiting_review", description="Original request")
    result = submit(client, api_headers, task)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "done"
    assert result.json()["completed_at"]
    assert result.json()["description"].startswith("Original request\n\n")
    assert "independent-review-session" in result.json()["description"]
    assert submit(client, api_headers, task).status_code == 409


@pytest.mark.parametrize("status,assignee", [("in_progress", "codex"), ("backlog", "codex"), ("blocked", "codex"), ("done", "codex"), ("waiting_review", "me")])
def test_verifier_cannot_claim_reopen_or_take_human_work(client, api_headers, make_task, status, assignee):
    task = make_task(status=status, assignee=assignee)
    assert submit(client, api_headers, task).status_code == 409


def test_verification_loses_to_concurrent_edit(client, api_headers, make_task, monkeypatch):
    from app.db import SessionLocal
    from app.store import SqliteTaskStore
    task = make_task(status="waiting_review", assignee="codex")
    original = SqliteTaskStore.verify_task

    def edit(store, task_id, payload):
        with SessionLocal() as other:
            SqliteTaskStore(other).update_task(task_id, TaskUpdate(description="Additional requirement"))
        return original(store, task_id, payload)

    monkeypatch.setattr(SqliteTaskStore, "verify_task", edit)
    assert submit(client, api_headers, task).status_code == 409
    current = client.get(f"/api/tasks/{task['id']}", headers=api_headers).json()
    assert current["status"] == "waiting_review"
    assert current["description"] == "Additional requirement"


@pytest.mark.parametrize("changes", [
    {"checks": []}, {"remaining_work": "send the draft"}, {"human_approval_required": True},
    {"independent_review": False}, {"all_requirements_met": False}, {"category": "payment"},
    {"report": " " * 40}, {"checked_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()},
    {"checked_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
])
def test_incomplete_or_stale_attestation_rejected(client, api_headers, make_task, changes):
    task = make_task(status="waiting_review", assignee="codex")
    assert submit(client, api_headers, task, **changes).status_code == 422


def test_verification_auth_and_missing_task(client, api_headers, make_task):
    task = make_task(status="waiting_review", assignee="codex")
    assert submit(client, {}, task).status_code == 401
    task["id"] = 999999
    assert submit(client, api_headers, task).status_code == 404


def test_firestore_verification_cas_and_audit(monkeypatch):
    store, _ = _firestore_store(monkeypatch)
    task = store.create_task(TaskCreate(title="Review artifact", status="waiting_review", assignee="codex"))
    payload = AgentVerification(**verification(task.model_dump(mode="json")))
    result = store.verify_task(task.id, payload)
    assert result.status == "done"
    assert "verified_completion" in result.description
    with pytest.raises(TaskReportConflictError):
        store.verify_task(task.id, payload)


def test_firestore_verification_preserves_concurrent_human_change(monkeypatch):
    store, client = _firestore_store(monkeypatch)
    task = store.create_task(TaskCreate(title="Review artifact", status="waiting_review", assignee="codex"))
    payload = AgentVerification(**verification(task.model_dump(mode="json")))
    client.before_transaction = lambda: store.update_task(task.id, TaskUpdate(description="New requirement"))
    with pytest.raises(TaskReportConflictError):
        store.verify_task(task.id, payload)
    assert store.get_task(task.id).description == "New requirement"
    assert store.get_task(task.id).status == "waiting_review"


def test_no_source_deadline_is_not_invented(client, api_headers, make_task):
    assert make_task(due_at=None)["due_at"] is None
    assert make_task()["due_at"] is not None  # preserve old clients
    response = client.post("/api/agent/ingest/context", headers=api_headers, json={
        "origin": "email", "tasks": [{"title": "No deadline in source", "due_at": None}, {"title": "Legacy estimate"}],
    })
    assert response.status_code == 200
    assert response.json()["created"][0]["due_at"] is None
    assert response.json()["created"][1]["due_at"] is not None


def test_sandbox_proposal_requires_human_acceptance(client, api_headers, make_task):
    task = make_task(assignee="codex", status="waiting_review", description="sandbox-review:synthetic-run\nPrepared solution")
    assert submit(client, api_headers, task).status_code == 409
    current = client.get(f"/api/tasks/{task['id']}", headers=api_headers).json()
    assert current["status"] == "waiting_review"
    # The normal human acceptance path remains available.
    result = client.patch(f"/api/tasks/{task['id']}", headers=api_headers, json={"status": "done"})
    assert result.status_code == 200 and result.json()["status"] == "done"


def test_firestore_sandbox_proposal_requires_human_acceptance(monkeypatch):
    store, _ = _firestore_store(monkeypatch)
    task = store.create_task(TaskCreate(title="Sandbox output", status="waiting_review", assignee="codex",
                                       description="sandbox-review:synthetic-run"))
    payload = AgentVerification(**verification(task.model_dump(mode="json")))
    with pytest.raises(TaskReportConflictError, match="human quality"):
        store.verify_task(task.id, payload)
    assert store.get_task(task.id).status == "waiting_review"
