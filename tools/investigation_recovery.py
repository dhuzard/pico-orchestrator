"""Private, operator-named checkpoints for read-only evidence calls."""
import fcntl
import hashlib
import json
import math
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


def recover(call, role, system, prompt, validate, *, step, journal, quota_wait, sleep=time.sleep, attempt_log=None):
    """Retry only transient errors. Commit validated responses before siblings finish."""
    # Discovery reserves each attempt durably *before* dispatch. Even a process
    # death without a response spends a slot. Other protocols retain their
    # original per-invocation retry window and checkpoint format.
    tracked = attempt_log is not None
    key = digest(["discovery-v1", role, system, prompt] if tracked else [role, system, prompt])
    record = journal.state["steps"].get(step, {}) if journal else {}
    if record and record.get("key") != key:
        raise ValueError("Checkpoint step mismatch")
    attempts = record.get("attempts", 0)
    if tracked:
        history = record.get("history", [])
        if type(attempts) is not int or not 0 <= attempts <= 3 or not isinstance(history, list) or len(history) != attempts:
            raise ValueError("Invalid discovery attempt count")
        for i, item in enumerate(history, 1):
            if (not isinstance(item, dict) or item.get("number") != i or
                    item.get("status") not in ("started", "waiting", "blocked", "done") or
                    (i < attempts and item["status"] == "done")):
                raise ValueError("Invalid discovery attempt history")
        attempt_log.extend(history)
        done = record.get("status") == "done"
        if (record and (not history or history[-1]["status"] != record.get("status"))) or (
                done != ("answer" in record) or done != ("metrics" in record)) or (
                done and (not isinstance(record["metrics"], dict) or record["metrics"].get("attempts") != attempts
                          or record.get("answer_digest") != digest(record["answer"]))):
            raise ValueError("Invalid discovery response history")
        if record.get("status") == "waiting":
            deadline = record.get("retry_at")
            if not isinstance(deadline, (float, int)) or not math.isfinite(deadline):
                raise ValueError("Invalid retry deadline")
            delay = deadline - time.time()
            limit = quota_wait if record.get("failure") == "AUDIT_QUOTA_EXHAUSTED" else 4
            if delay > limit:
                raise cli.Failed("DISCOVERY_RETRY_PENDING", "Wait for the recorded retry deadline")
            if delay > 0:
                sleep(delay)
    if "answer" in record:
        return validate(record["answer"]), dict(record["metrics"], reused=True)

    def save(status, **fields):
        data = dict(key=key, attempts=attempts, status=status, **fields)
        if tracked:
            if "answer" in fields:
                data["answer_digest"] = digest(fields["answer"])
            entry = dict(number=attempts, status=status)
            if "failure" in fields:
                entry["failure"] = fields["failure"]
            attempt_log[attempts-1:] = [entry]
            # Journal writes for other roles can race. Never mutate a saved list.
            data["history"] = list(attempt_log)
        if journal:
            journal.save(step, data)

    remaining = 3 - attempts if tracked else 3
    if remaining == 0:
        raise cli.Failed("DISCOVERY_ATTEMPTS_EXHAUSTED", "No remaining attempts for this step")
    for retry in range(remaining):
        attempts += 1
        save("started")
        try:
            answer, metrics = call(role, system, prompt)
            answer = validate(answer)
        except (cli.Failed, ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            delay = 0
            if retry + 1 < remaining and code in ("AUDIT_TIMEOUT", "TimeoutError", "ConnectionError"):
                delay = 2 ** (retry + 1)
            elif (attempts == 1 if tracked else retry == 0) and code == "AUDIT_QUOTA_EXHAUSTED":
                delay = quota_wait
            save("waiting" if delay else "blocked", failure=code,
                 retry_at=time.time()+delay if delay else None)
            if not delay:
                raise
            sleep(delay)
        else:
            metrics = dict(metrics, attempts=attempts, reused=False)
            save("done", answer=answer, metrics=metrics)
            return answer, metrics
