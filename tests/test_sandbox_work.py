"""Kernel boundary probes and a real disposable API claim -> work -> review loop."""
import json
import os
import shlex
import socket
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
import sandbox_os
import sandbox_work as sw
from sandbox_queue import TrackerQueue


@pytest.fixture(autouse=True)
def restore_client_headers(client):
    previous = client.headers.copy()
    yield
    client.headers = previous


native = pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox-exec integration")


def scripted(*actions):
    remaining = iter(actions)
    return lambda state, timeout: sw.Action.model_validate(next(remaining))


def assess(ambiguous=False):
    return {"action": "assess", "reason": "Подготовить проверенный локальный результат", "ambiguous": ambiguous}


def command(text, purpose="work", **kwargs):
    return {"action": "command", "reason": "Создать и проверить требуемый артефакт", "command": text,
            "purpose": purpose, **kwargs}


def finish(action="review"):
    return {"action": action, "reason": "Готов результат для проверки владельцем", "artifacts": ["answer.txt"],
            "points": ["Создан артефакт answer.txt с результатом.", "Использован простой проверяемый способ.",
                       "Ожидаемый эффект — готовый локальный материал.", "Проверено фактическое содержимое файла.",
                       "Нужно ревью качества владельцем, применения не было."]}


def queue(client):
    return TrackerQueue("http://testserver", "test-api-key", client=client)


def state_file(root):
    paths = list(root.glob("*/*/state.json"))
    assert len(paths) == 1
    return paths[0]


@native
def test_kernel_boundary_denies_host_read_write_symlink_and_network(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "synthetic-secret.txt"
    outside.write_text("canary")
    (work / "escape").symlink_to(outside)
    monkeypatch.setenv("TASK_TRACKER_API_KEY", "synthetic-not-for-child")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        script = f'''import pathlib, socket, os
assert 'TASK_TRACKER_API_KEY' not in os.environ
pathlib.Path('ok.txt').write_text('ok')
for p in [pathlib.Path({str(outside)!r}), pathlib.Path('escape')]:
 for op in [p.read_text, lambda: p.write_text('bad')]:
  try: op()
  except PermissionError: pass
  else: raise AssertionError('host filesystem exposed')
try: socket.create_connection(('127.0.0.1', {listener.getsockname()[1]}), 1)
except PermissionError: pass
else: raise AssertionError('network exposed')
print('boundary-ok')'''
        result = sandbox_os.execute(work, f"python3 -c {shlex.quote(script)}")
    assert result["returncode"] == 0, result
    assert "boundary-ok" in result["stdout"]
    assert outside.read_text() == "canary"
    assert (work / "ok.txt").read_text() == "ok"


@native
def test_timeout_and_output_are_bounded(tmp_path):
    result = sandbox_os.execute(tmp_path, "sleep 20", timeout=.1)
    assert result["timed_out"]
    result = sandbox_os.execute(tmp_path, "python3 -c 'print(\"x\" * 50000)' ")
    assert result["truncated"] and len(result["stdout"]) == sandbox_os.OUTPUT_LIMIT


@native
def test_full_cycle_uses_real_api_and_real_sandbox(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(title="Create answer.txt containing 42 and verify it", assignee="codex")
    results = sw.run_queue(queue(client), tmp_path, max_tasks=1, planner=scripted(
        assess(), command("printf 42 > answer.txt"), command("test \"$(cat answer.txt)\" = 42", "check"), finish(),
    ))
    assert [r["id"] for r in results] == [task["id"]]
    assert results[0]["status"] == "waiting_review"
    assert "sandbox-review:" in results[0]["description"]
    path = state_file(tmp_path)
    state = json.loads(path.read_text())
    assert state["status"] == "reported"
    assert state["artifacts"][0]["sha256"]
    assert (path.parent / "REPORT.txt").exists()
    assert (path.parent / "work/answer.txt").read_text() == "42"
    assert not (path.parent / "work/state.json").exists()


@native
def test_checkpoint_resumes_same_claim(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    first = make_task(title="First task", assignee="codex", priority=1)
    second = make_task(title="Second task", assignee="codex", priority=5)
    q = queue(client)
    sw.run_queue(q, tmp_path, max_tasks=1, max_turns=2,
                 planner=scripted(assess(), command("printf 42 > answer.txt")))
    assert q.get(first)["status"] == "in_progress"
    assert q.get(second)["status"] == "backlog"
    result = sw.run_queue(q, tmp_path, max_tasks=1, planner=scripted(
        command("test \"$(cat answer.txt)\" = 42", "check"), finish(),
    ))
    assert result[0]["id"] == first["id"]
    assert q.get(second)["status"] == "backlog"


@native
def test_ambiguity_blocks_dependent_commands_but_preserves_independent_work(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(title="Prepare a proposal; outcome needs a missing decision", assignee="codex")
    sw.run_queue(queue(client), tmp_path, max_tasks=1, planner=scripted(
        assess(True), command("touch must-not-exist"),
        command("printf independent > answer.txt", independent=True), finish("blocked"),
    ))
    path = state_file(tmp_path)
    assert not (path.parent / "work/must-not-exist").exists()
    assert (path.parent / "work/answer.txt").exists()
    assert queue(client).get(task)["status"] == "blocked"


@native
def test_personal_scope_only_from_operator_policy(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(title="Prepare a reversible option", assignee="codex")
    policies = sw.Policies(tasks={f"tracker:{task['id']}": sw.TaskPolicy(scope="personal")})
    result = sw.run_queue(queue(client), tmp_path, max_tasks=1, policies=policies, planner=scripted(
        assess(True), command("printf option > answer.txt"), command("test -s answer.txt", "check"), finish(),
    ))
    assert result[0]["status"] == "waiting_review"


@native
def test_lost_report_response_reconciles_without_second_write(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    make_task(title="Prepare a result", assignee="codex")
    q = queue(client)
    original = q.report
    writes = []

    def lost(*args):
        writes.append(1)
        original(*args)
        raise httpx.ReadTimeout("synthetic response loss")

    q.report = lost
    with pytest.raises(httpx.ReadTimeout):
        sw.run_queue(q, tmp_path, max_tasks=1, planner=scripted(
            assess(), command("printf 42 > answer.txt"), command("test -s answer.txt", "check"), finish(),
        ))
    result = sw.run_queue(q, tmp_path, max_tasks=1, planner=lambda *_: pytest.fail("should only reconcile"))
    assert len(writes) == 1 and result[0]["status"] == "waiting_review"


def test_unsupported_platform_fails_before_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "probe", lambda: (False, "isolation unavailable"))
    with pytest.raises(RuntimeError, match="isolation unavailable"):
        sw.run_queue(object(), tmp_path)


def test_second_local_runner_cannot_enter_same_queue(tmp_path):
    with sw.lock(tmp_path):
        with pytest.raises(RuntimeError, match="Another sandbox worker"):
            with sw.lock(tmp_path):
                pytest.fail("second owner")


def test_artifact_validation_blocks_symlinks_traversal_and_hardlinks(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    secret = tmp_path / "synthetic.txt"
    secret.write_text("synthetic")
    (work / "link").symlink_to(secret)
    os.link(secret, work / "hardlink")
    for name in ("../synthetic.txt", str(secret), "link", "hardlink"):
        with pytest.raises(ValueError):
            sw.artifacts(work, [name])


def test_handoff_rejects_unverified_or_short_report(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work/answer.txt").write_text("42")
    state = {"run_id": "test", "checked": False, "assessment": {"ambiguous": False}, "policy": {"scope": "unknown"}}
    with pytest.raises(ValueError, match="successful check"):
        sw.handoff(state, sw.Action.model_validate(finish()), tmp_path)
    state["checked"] = True
    a = finish()
    a["points"] = ["just one summary"]
    with pytest.raises(ValueError, match="5–8"):
        sw.handoff(state, sw.Action.model_validate(a), tmp_path)


def test_uncertain_claim_never_blindly_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "probe", lambda: (True, ""))

    class FailedClaim:
        identity = "test:queue"
        def preflight(self):
            pass
        def claim(self):
            raise httpx.ReadTimeout("unknown claim outcome")

    q = FailedClaim()
    with pytest.raises(httpx.ReadTimeout):
        sw.run_queue(q, tmp_path)
    with pytest.raises(RuntimeError, match="uncertain outcome"):
        sw.run_queue(q, tmp_path)


def test_planner_has_no_tools_or_project_integrations():
    args = sw.planner_command("claude")
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert "--strict-mcp-config" in args and "--disable-slash-commands" in args
    assert json.loads(args[args.index("--settings") + 1])["disableAllHooks"] is True


@native
@pytest.mark.skipif(os.getenv("RUN_SANDBOX_MODEL_EVAL") != "1", reason="explicit subscription-backed model eval")
def test_live_model_cycle(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(
        title="Prepare a local multiplication table as table.csv",
        description="Create table.csv with header n,square and rows for integers 1 through 5. "
                    "Check every row using an independent calculation. This is a preparation-only task. "
                    "No sending, no deployment and no outside data. Return the artifact for human quality review.",
        assignee="codex",
    )
    result = sw.run_queue(queue(client), tmp_path, max_tasks=1, max_turns=12, seconds=240)
    path = state_file(tmp_path)
    state = json.loads(path.read_text())
    assert result and result[0]["id"] == task["id"], state
    assert result[0]["status"] == "waiting_review"
    assert (path.parent / "work/table.csv").read_text().splitlines() == [
        "n,square", "1,1", "2,4", "3,9", "4,16", "5,25",
    ]


@native
def test_pult_autopilot_cycle_on_disposable_board(tmp_path, monkeypatch):
    import shutil
    import subprocess

    from sandbox_queue import PultQueue

    source = Path.home() / "ClaudeCode/pult"
    if not source.exists():
        pytest.skip("Pult checkout not installed")
    root = tmp_path / "pult"
    root.mkdir()
    for name in ("mcp", "scripts", "web"):
        (root / name).mkdir()
        for src in (source / name).iterdir():
            if src.is_file() and src.suffix in {".mjs", ".sh", ".html", ".css", ".js"}:
                shutil.copy2(src, root / name / src.name)
    for name in ("status", "inbox", "data", "home", "dist"):
        (root / name).mkdir()
    monkeypatch.setenv("HOME", str(root / "home"))  # no real cloud config/sync
    (root / "VERSION").write_text("0.0.0-test")
    (root / "data/signals.json").write_text(json.dumps({
        "generatedAt": "2026-10-05T12:00:00Z", "projects": {},
        "hygiene": {"codex": {}, "claude": {}, "unregistered": []}, "personal": {}, "unsortedCount": 0,
    }))
    (root / "registry.json").write_text(json.dumps({
        "schemaVersion": 1, "buckets": [], "groups": [{"id": "tools", "label": "Tools"}], "projects": [
            {"id": "demo", "name": "Demo", "short": "Demo", "group": "tools", "roots": [], "match": "demo"},
        ],
    }))
    (root / "status/demo.json").write_text(json.dumps({
        "id": "demo", "asOf": "2026-10-05", "stage": "build", "health": "ok", "version": "test",
        "state": "Test", "headline": "Disposable board", "now": [], "waiting": [], "you": [], "decide": [],
        "stuck": [], "log": [], "sources": [], "agents": [
            {"id": "demo-sandbox", "title": "Подготовить тестовый файл", "text": "Create answer.txt", "who": "claude",
             "risk": "none", "size": "S", "priority": 2, "prompt": "Create answer.txt containing 42, then review"},
        ],
    }))
    (root / "settings.json").write_text('{"autopilot":{"mode":"safe","perDay":3}}')
    build = subprocess.run(["node", str(root / "scripts/build.mjs")], text=True, capture_output=True)
    assert build.returncode == 0, build.stderr
    q = PultQueue(root)
    result = sw.run_queue(q, tmp_path / "runs", max_tasks=1, planner=scripted(
        assess(), command("printf 42 > answer.txt"), command("test -s answer.txt", "check"), finish(),
    ))
    assert result[0]["id"] == "demo-sandbox"
    project = q.call("project", id="demo")
    assert not project["agents"]
    assert len(project["you"]) == 1
    assert "REPORT.txt" in project["you"][0]["text"]
    assert any("sandbox-review:" in entry["text"] for entry in project["log"])


@native
def test_resolved_blocker_reuses_artifact_after_human_requeues(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(title="Prepare a result after a decision", assignee="codex")
    q = queue(client)
    sw.run_queue(q, tmp_path, max_tasks=1, planner=scripted(
        assess(True), command("printf draft > answer.txt", independent=True), finish("blocked"),
    ))
    assert q.get(task)["status"] == "blocked"
    old_path = state_file(tmp_path)
    response = client.patch(f"/api/tasks/{task['id']}", json={
        "status": "backlog", "description": "Owner resolved the decision: keep the saved draft and verify it.",
    })
    assert response.status_code == 200
    result = sw.run_queue(q, tmp_path, max_tasks=1, planner=scripted(
        assess(), command("test \"$(cat answer.txt)\" = draft", "check"), finish(),
    ))
    assert result[0]["status"] == "waiting_review"
    assert (old_path.parent / "work/answer.txt").read_text() == "draft"
    assert len(list(tmp_path.glob("*/*/state.json"))) == 2


@native
def test_changed_task_is_not_executed_or_overwritten(client, make_task, api_headers, tmp_path):
    client.headers.update(api_headers)
    task = make_task(title="Prepare original result", assignee="codex")
    q = queue(client)
    sw.run_queue(q, tmp_path, max_tasks=1, max_turns=1, planner=scripted(assess()))
    client.patch(f"/api/tasks/{task['id']}", json={"status": "cancelled"})
    with pytest.raises(RuntimeError, match="task changed"):
        sw.run_queue(q, tmp_path, max_tasks=1, planner=lambda *_: pytest.fail("no execution after cancellation"))
    assert q.get(task)["status"] == "cancelled"


def test_exhausted_run_budget_does_not_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "probe", lambda: (True, ""))

    class Queue:
        identity = "test:budget"
        def preflight(self):
            pass
        def claim(self):
            pytest.fail("must not claim when the run has no time left")

    assert sw.run_queue(Queue(), tmp_path, seconds=0) == []
