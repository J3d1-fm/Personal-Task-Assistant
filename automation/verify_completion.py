#!/usr/bin/env python3
"""Submit a fresh independent verification through the canonical tracker helper."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.schemas import AgentVerification  # noqa: E402

HELPER = Path("/Users/phil/CodexProjects/Personal Projects Codex/scripts/tracker.sh")


def submit(task_id: int, report: Path) -> dict:
    if task_id < 1:
        raise ValueError("Positive task ID required")
    payload = AgentVerification.model_validate_json(report.read_text())
    result = subprocess.run(
        [str(HELPER), "api", "POST", f"/api/agent/tasks/{task_id}/verify", payload.model_dump_json()],
        capture_output=True, text=True, timeout=65,
    )
    if result.returncode:
        # Never retry a write: its server-side outcome may be unknown.
        raise RuntimeError("Verification submission failed or is uncertain. Read the task before retrying. " + result.stderr[-300:])
    task = json.loads(result.stdout)
    if task.get("id") != task_id or task.get("status") != "done":
        raise RuntimeError("Unexpected response; read the task before retrying")
    return {"task_id": task_id, "status": task["status"], "updated_at": task["updated_at"], "completed_at": task["completed_at"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id", type=int)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(submit(args.task_id, args.report)))
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
