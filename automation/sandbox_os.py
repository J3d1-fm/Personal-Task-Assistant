"""Deny-by-default macOS command sandbox; no network or host credentials.

The model and queue transport stay outside this boundary. Only a command, a
scrubbed environment and one task workspace enter it. Unsupported hosts fail closed.
"""
from __future__ import annotations

import json
import os
import platform
import resource
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

OUTPUT_LIMIT = 16000


def availability() -> tuple[bool, str]:
    if platform.system() != "Darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        return False, "This executor requires macOS sandbox-exec; no unsandboxed fallback."
    return True, ""


def profile(work: Path) -> str:
    work = work.resolve(strict=True)
    # Only OS code and this interpreter's standard runtime, never site-packages
    # from the application checkout or the user's home directory.
    roots = ["/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share",
             "/System/Library", "/System/Cryptexes", "/System/Volumes/Preboot/Cryptexes",
             "/Library/Apple", str(Path(sys.base_prefix).resolve()), str(work)]
    read = " ".join(f"(subpath {json.dumps(p)})" for p in roots)
    return f'''(version 1)
(deny default)
(allow process-exec process-fork sysctl-read file-read-metadata)
(allow file-read* (literal "/") {read}
 (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-write* (subpath {json.dumps(str(work))}) (literal "/dev/null"))
'''


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))


def execute(work: Path, command: str, timeout: float = 60) -> dict:
    ready, reason = availability()
    if not ready:
        raise RuntimeError(reason)
    if not command.strip() or len(command) > 12000:
        raise ValueError("Command must contain 1–12000 characters")
    work = work.resolve(strict=True)
    temp = work / ".tmp"
    if temp.is_symlink():
        raise ValueError("Sandbox temporary directory cannot be a symlink")
    temp.mkdir(exist_ok=True)
    env = {
        "PATH": f"{Path(sys.base_prefix) / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(work), "TMPDIR": str(temp), "LANG": "en_US.UTF-8",
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    }
    # Output FDs refer to private host files, not paths the command can reopen.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-p", profile(work), "/bin/sh", "-c", command],
            cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=True, preexec_fn=_limits,
        )
        timed_out = False
        try:
            proc.wait(timeout=max(0.1, min(timeout, 60)))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Also remove background children left by an otherwise successful shell.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(OUTPUT_LIMIT + 1), err.read(OUTPUT_LIMIT + 1)
        return {
            "returncode": proc.returncode, "timed_out": timed_out,
            "stdout": stdout[:OUTPUT_LIMIT].decode("utf-8", errors="replace"),
            "stderr": stderr[:OUTPUT_LIMIT].decode("utf-8", errors="replace"),
            "truncated": len(stdout) > OUTPUT_LIMIT or len(stderr) > OUTPUT_LIMIT,
        }


def probe() -> tuple[bool, str]:
    """Exercise the actual kernel boundary before claiming any task."""
    ready, reason = availability()
    if not ready:
        return ready, reason
    with tempfile.TemporaryDirectory(prefix="pta-sandbox-probe-") as folder:
        root = Path(folder).resolve()
        work = root / "work"
        work.mkdir()
        secret = root / "outside.txt"
        secret.write_text("synthetic-boundary-canary")
        # This canary is synthetic, never an actual secret or user's file.
        script = (
            "import os, pathlib, socket\n"
            "pathlib.Path('inside.txt').write_text('ok')\n"
            f"p=pathlib.Path({str(secret)!r})\n"
            "for action in (p.read_text, lambda: p.write_text('bad'), lambda: socket.create_connection(('127.0.0.1', 9), 1)):\n"
            " try: action()\n"
            " except PermissionError: pass\n"
            " else: raise SystemExit('boundary failed')\n"
            "assert 'TASK_TRACKER_API_KEY' not in os.environ\n"
            "print('boundary-ok')\n"
        )
        import shlex
        result = execute(work, f"{shlex.quote(str(Path(sys.base_prefix) / 'bin/python3'))} -c {shlex.quote(script)}")
        if result["returncode"] != 0 or "boundary-ok" not in result["stdout"]:
            return False, f"Sandbox probe failed: {result['stderr'][:300]}"
        return True, ""
