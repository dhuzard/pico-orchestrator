"""Private, operator-named checkpoints for read-only evidence calls."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from contextlib import contextmanager

import audit_backends as cli
import provenance


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def private_directory(run_id, *, namespace="investigations"):
    if namespace not in ("investigations", "scientific-memory"):
        raise ValueError("Invalid state namespace")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", run_id):
        raise ValueError("Invalid run ID")
    default = Path(os.getenv("XDG_STATE_HOME", "~/.local/state")).expanduser() / "pi-coding-orchestrator"
    root = Path(os.getenv(provenance.STATE_ENV, default)).expanduser()
    if not root.is_absolute():
        raise ValueError("An absolute state directory is required")
    for name in (namespace, run_id):
        root = root / name
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stat = root.lstat()
        if root.is_symlink() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise ValueError("Unsafe investigation directory")
    return root


@contextmanager
def checkpoint(run_id, identity):
    if not run_id:
        yield None
        return
    directory = private_directory(run_id)
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This investigation is already running") from None
        journal = Journal(directory / "progress.json", digest(identity))
        yield journal
    finally:
        os.close(lock)


class Journal:
    def __init__(self, path, key):
        self.path = path
        self.lock = threading.Lock()
        if path.is_symlink():
            raise ValueError("Unsafe checkpoint")
        if path.exists():
            state = json.loads(path.read_text())
            if not isinstance(state, dict) or state.get("identity") != key or not isinstance(state.get("steps"), dict):
                raise ValueError("Checkpoint does not match these inputs. Use another run ID.")
            self.state = state
        else:
            self.state = {"identity": key, "steps": {}}
            self.write()

    def write(self):
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as f:
            json.dump(self.state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.path)

    def save(self, step, record):
        with self.lock:
            self.state["steps"][step] = record
            self.write()


def recover(call, role, system, prompt, validate, *, step, journal, quota_wait, sleep=time.sleep):
    """Retry only transient errors. Commit validated responses before siblings finish."""
    key = digest([role, system, prompt])
    record = journal.state["steps"].get(step, {}) if journal else {}
    if record and record.get("key") != key:
        raise ValueError("Checkpoint step mismatch")
    if "answer" in record:
        return validate(record["answer"]), dict(record["metrics"], reused=True)
    attempts = record.get("attempts", 0)
    for retry in range(3):
        attempts += 1
        if journal:
            journal.save(step, dict(key=key, attempts=attempts, status="started"))
        try:
            answer, metrics = call(role, system, prompt)
            answer = validate(answer)
        except (cli.Failed, ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            delay = 0
            if retry < 2 and code in ("AUDIT_TIMEOUT", "TimeoutError", "ConnectionError"):
                delay = 2 ** (retry + 1)
            elif retry == 0 and code == "AUDIT_QUOTA_EXHAUSTED":
                delay = quota_wait
            if journal:
                journal.save(step, dict(key=key, attempts=attempts, status="waiting" if delay else "blocked",
                                        failure=code, retry_at=time.time()+delay if delay else None))
            if not delay:
                raise
            sleep(delay)
        else:
            metrics = dict(metrics, attempts=attempts, reused=False)
            if journal:
                journal.save(step, dict(key=key, attempts=attempts, answer=answer, metrics=metrics, status="done"))
            return answer, metrics
