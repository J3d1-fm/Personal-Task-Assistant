"""Existing queue transports for the sandbox worker; never exposed to commands."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import httpx


class TrackerQueue:
    kind = "tracker"

    def __init__(self, url: str, api_key: str, client=None):
        self.identity = "tracker:" + url.rstrip("/")
        self.client = client or httpx.Client(
            base_url=url.rstrip("/"), headers={"Authorization": f"Bearer {api_key}"}, timeout=20,
        )

    def preflight(self):
        paths = self.client.get("/openapi.json").raise_for_status().json()["paths"]
        for route in ("/api/agent/claim", "/api/agent/tasks/{task_id}/report", "/api/tasks/{task_id}"):
            if route not in paths:
                raise RuntimeError(f"Missing contract route: {route}; no claims made")

    def claim(self):
        response = self.client.post("/api/agent/claim")
        if response.status_code == 404 and response.json().get("detail") == "No claimable task":
            return None
        return response.raise_for_status().json()

    def get(self, task):
        return self.client.get(f"/api/tasks/{task['id']}").raise_for_status().json()

    def owned(self, task):
        return task.get("status") == "in_progress" and task.get("assignee") == "codex"

    def report(self, task, status, report, report_path):
        return self.client.post(
            f"/api/agent/tasks/{task['id']}/report", json={"status": status, "report": report},
        ).raise_for_status().json()

    def delivered(self, task, status, marker):
        return task.get("status") == status and marker in (task.get("description") or "")


class PultQueue:
    kind = "pult"
    agent = "pta-sandbox"

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self.identity = "pult:" + str(self.root)

    def call(self, tool, **params):
        # Use the existing CLI so autopilot caps, approval and ownership stay in Pult.
        env = {k: v for k, v in os.environ.items() if k in {"HOME", "PATH", "LANG", "TMPDIR"}}
        result = subprocess.run(
            [str(self.root / "mcp/pult.sh"), tool, "-", "--compact"],
            input=json.dumps(params), text=True, capture_output=True, timeout=60, env=env,
        )
        if result.returncode:
            raise RuntimeError(f"Pult {tool}: {result.stderr[:350]}")
        return json.loads(result.stdout)

    def preflight(self):
        self.call("overview")

    def claim(self):
        tasks = self.call("queue", who="claude")["tasks"]
        if not tasks:
            return None
        return self.call("claim", id=tasks[0]["id"], agent=self.agent)["item"]

    def get(self, task):
        project = self.call("project", id=task["project"])
        if any(item["id"] == task["id"] for item in project["agents"]):
            current = self.call("task", id=task["id"])
            if current.get("state") == "returned":
                current["receipt_log"] = project["log"]
            return current
        return {"id": task["id"], "state": "absent", "receipt_log": project["log"],
                "review_exists": any(item["id"] == self.review_id(task) for item in project["you"])}

    def owned(self, task):
        return task.get("state") == "running" and task.get("answer", {}).get("by") == self.agent

    def review_id(self, task):
        return task["project"] + "-sandbox-" + hashlib.sha256(str(task["id"]).encode()).hexdigest()[:16]

    def report(self, task, status, report, report_path):
        review_id = self.review_id(task)
        # Read project once to deduplicate; do not treat arbitrary CLI failures as absence.
        project = self.call("project", id=task["project"])
        existing = {item["id"] for item in project["you"]}
        if review_id not in existing:
            self.call(
                "ask", project=task["project"], kind="you", key=review_id[len(task["project"]) + 1:],
                title="Проверить результат задачи в sandbox" if status == "waiting_review" else "Разобрать блокер задачи в sandbox",
                text=f"Материалы и отчёт: {report_path}. Проверь качество, шаги и необходимое решение. Подготовка не означает применение.",
                why="Требуется решение владельца", priority=2,
            )
        # Only a neutral reference goes to Pult, never arbitrary private task content.
        return self.call(
            "report", id=task["id"], agent=self.agent,
            status="applied" if status == "waiting_review" else "parked",
            result=f"Sandbox: {'готово к ревью' if status == 'waiting_review' else 'блокер'}. Ревью: {review_id}",
            log=f"{report.splitlines()[0]}: {status}; review={review_id}",
        )

    def delivered(self, task, status, marker):
        expected = "applied" if status == "waiting_review" else "parked"
        if expected == "applied":
            return (task.get("state") == "absent" and task.get("review_exists")
                    and any(marker in entry["text"] for entry in task.get("receipt_log", [])))
        return (task.get("answer", {}).get("status") == expected
                and any(marker in entry["text"] for entry in task.get("receipt_log", [])))
