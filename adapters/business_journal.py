"""Private append-only collection; no LLM, Telegram writes or tracker access."""

import fcntl
import json
import os
import time
from pathlib import Path


class JournalWriteError(RuntimeError):
    pass


def journal_path(state_path: Path) -> Path:
    return state_path.parent / "business_digest" / "messages.jsonl"


def initialized(state_path: Path) -> bool:
    path = journal_path(state_path)
    if not path.exists():
        return False
    with path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        first = handle.readline()
    if not first.endswith(b"\n"):
        return False  # Empty or interrupted bootstrap will be repaired on append.
    if json.loads(first).get("type") != "baseline":
        raise JournalWriteError("Business journal has no baseline; refusing to overwrite history")
    return True


def append_event(state_path: Path, event: dict, *, now: float | None = None) -> None:
    path = journal_path(state_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        with path.open("a+b") as handle:
            os.fchmod(handle.fileno(), 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX)
            # A crash during the last write leaves only an unacknowledged tail.
            # Drop that tail before re-appending the Telegram redelivery.
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            if end:
                handle.seek(end - 1)
                if handle.read(1) != b"\n":
                    handle.seek(0)
                    data = handle.read()
                    handle.truncate(data.rfind(b"\n") + 1)
            payload = {**event, "received_at": time.time() if now is None else now}
            handle.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise JournalWriteError("Cannot persist Business update; polling offset must remain unchanged") from exc


def read_events(state_path: Path, offset: int, cutoff: float) -> tuple[list[dict], int]:
    path = journal_path(state_path)
    if not path.exists():
        return [], offset
    events = []
    with path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        if offset > path.stat().st_size:
            raise RuntimeError("Business journal shrank; refusing to reset the checkpoint")
        handle.seek(offset)
        while line := handle.readline():
            if not line.endswith(b"\n"):
                break
            event = json.loads(line)
            if event["received_at"] > cutoff:
                break
            events.append(event)
            offset = handle.tell()
    return events, offset
