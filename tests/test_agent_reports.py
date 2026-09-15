import pytest

REPORT = "WHAT: repaired connection. HOW: fixed the supported API path. VERIFY: tests passed. REMAINS: human review."


def send_report(client, headers, task_id, **fields):
    return client.post(f"/api/agent/tasks/{task_id}/report", headers=headers, json={"report": REPORT, **fields})


def test_report_appends_current_context_and_finishes_once(client, api_headers, make_task):
    task = make_task(assignee="codex", status="in_progress", description="Human context")
    result = send_report(client, api_headers, task["id"])
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "waiting_review"
    assert result.json()["description"].startswith("Human context\n\n— ")
    assert result.json()["description"].endswith(REPORT)
    assert send_report(client, api_headers, task["id"]).status_code == 409
    assert client.get(f"/api/tasks/{task['id']}", headers=api_headers).json()["description"].count(REPORT) == 1


@pytest.mark.parametrize("status,assignee", [("done", "codex"), ("cancelled", "codex"), ("backlog", "codex"), ("in_progress", "me")])
def test_report_never_reopens_or_steals_task(client, api_headers, make_task, status, assignee):
    task = make_task(status=status, assignee=assignee, description="Human decision")
    assert send_report(client, api_headers, task["id"]).status_code == 409
    current = client.get(f"/api/tasks/{task['id']}", headers=api_headers).json()
    assert current["status"] == status
    assert current["description"] == "Human decision"


def test_report_handles_concurrent_human_close_after_route_read(client, api_headers, make_task, monkeypatch):
    from app.db import SessionLocal
    from app.schemas import TaskUpdate
    from app.store import SqliteTaskStore
    task = make_task(status="in_progress", assignee="codex")
    original = SqliteTaskStore.report_task

    def concurrent_close(store, task_id, payload):
        with SessionLocal() as other:
            SqliteTaskStore(other).update_task(task_id, TaskUpdate(status="done", description="Human note: accepted."))
        return original(store, task_id, payload)

    monkeypatch.setattr(SqliteTaskStore, "report_task", concurrent_close)
    assert send_report(client, api_headers, task["id"]).status_code == 409
    current = client.get(f"/api/tasks/{task['id']}", headers=api_headers).json()
    assert current["status"] == "done"
    assert current["description"] == "Human note: accepted."


def test_report_requires_auth_valid_content_and_supported_status(client, api_headers, make_task):
    task = make_task(status="in_progress", assignee="codex")
    assert send_report(client, {}, task["id"]).status_code == 401
    assert send_report(client, api_headers, task["id"], status="done").status_code == 422
    assert send_report(client, api_headers, task["id"], report=" " * 30).status_code == 422
    assert send_report(client, api_headers, 9999999).status_code == 404
    assert send_report(client, api_headers, task["id"], status="blocked").json()["status"] == "blocked"
