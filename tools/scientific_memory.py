"""Private, bounded scientific history. Never insert recalled material into model prompts."""
import fcntl
import json
import os
import stat
import tempfile
import time

from investigation_recovery import digest, private_directory

LIMIT = 16


def read(path, key):
    if not path.exists():
        return []
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_size > 16_000_000):
        raise ValueError("Unsafe scientific history")
    state = json.loads(path.read_text())
    rows = state.get("records") if isinstance(state, dict) else None
    if (not isinstance(rows, list) or not 1 <= len(rows) <= LIMIT or
            state.get("checksum") != digest([1, key, rows])):
        raise ValueError("Invalid scientific history")
    return rows


def memory(target, question, manifest=None, origins=None, *, save=None, forget=False):
    key = digest([str(target.resolve()), question])
    root = private_directory(key, namespace="scientific-memory")
    path = root / "history.json"
    lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Unsafe scientific history")
        if forget:
            path.unlink(missing_ok=True)
            return {"status": "forgotten"}
        rows = read(path, key)
        binding = digest([manifest, origins])
        if save is None:
            if not rows:
                return {"status": "missing"}
            if rows[-1]["binding"] != binding:
                return {"status": "stale", "reason": "Manifest or declared lineage changed"}
            current = [r for r in rows if r["binding"] == binding]
            targets = {r["graph"]["target"] for r in current if r["graph"]["target"]}
            review = any(r["decision"] != "proposed" or r["graph"]["dissent"] for r in current)
            return dict(status="recalled", records=current, excluded=len(rows)-len(current),
                        different_targets=len(targets) > 1, review_needed=review or len(targets) > 1)
        if save["status"] not in ("open", "proposed", "contradicted"):
            raise ValueError("Cannot remember an incomplete investigation")
        record = dict(binding=binding, manifest=manifest, origins=origins, decision=save["status"],
                      models=save.get("models", {}), graph=save["graph"], initial_graph=save.get("initial", {}).get("graph"))
        if "discovery" in save:
            record["discovery"] = save["discovery"]
            record["initial_discovery"] = save.get("initial", {}).get("discovery")
        if "lab" in save:
            # Graph retains hypotheses, plans and execution traces, but not raw
            # plan quotes. A digest binds the complete private checkpoint.
            record["lab"] = {key: save["lab"][key] for key in (
                "precommit_sha256", "survivors", "failed", "stop", "stop_test", "budget", "remaining")}
        identity = digest(record)
        if rows and rows[-1]["id"] == identity:
            return dict(status="unchanged", id=identity)
        rows = [*rows, dict(record, id=identity, saved_at=int(time.time()))][-LIMIT:]
        with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as tmp:
            try:
                json.dump(dict(records=rows, checksum=digest([1, key, rows])), tmp)
                tmp.flush()
                if tmp.tell() > 16_000_000:
                    raise ValueError("Scientific history exceeds storage limit")
                os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)
        return dict(status="saved", id=identity)
    finally:
        os.close(lock)
