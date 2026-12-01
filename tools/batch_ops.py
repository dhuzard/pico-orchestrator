#!/usr/bin/env python3
"""Operating a delivery batch: repository profiles, `batch doctor`, and the execution-record inventory.

Three read-mostly aids for the operator, added after the first live pilot
(docs/audits/backlog-to-batch-live-pilot-2026-11-30.md). None of them schedules,
launches, approves or merges anything.

Profiles. A profile binds one repository identity to the dispatcher
configuration file, the runtime state directory its dispatcher service uses and
the checkout it was created from. Once a repository has a profile, every
`pico batch` command for it uses exactly those paths, from any shell, and a
different path given by a flag or the environment is refused
(`PROFILE_MISMATCH`) instead of silently reading another database. A profile is
written only after a typed confirmation at a terminal. It routes state and
credentials files; it is not credential isolation and not a sandbox.

Doctor. `doctor()` runs every prerequisite of an unattended batch as a separate
check and reports each as ok, warn, fail or unknown with what to do next. It
reads GitHub, Git and local state; it starts no model and changes nothing
(`git ls-remote`, `gh api` GETs, CLI status probes, one non-blocking lock probe).

Execution records. `inventory()` lists every headless execution record of a
state directory and says which ones hold the global launch slot and why.
`quarantine()` is the one supported reconciliation: it MOVES a single named
record that holds the slot into `executions/.quarantine/`, after refusing any
record whose process is alive and after the operator types a sentence stating
that no process exists for it. Nothing is deleted, no process is signalled, and
the barrier itself is never skipped: it simply no longer finds that record.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import activity  # noqa: E402
import atomic_io  # noqa: E402
import audit_backends  # noqa: E402
import delivery_autopilot  # noqa: E402
import delivery_batch  # noqa: E402
import headless_run  # noqa: E402

VERSION = 1
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
STATUSES = ("ok", "warn", "fail", "unknown")
QUARANTINE = ".quarantine"
RECENT_SECONDS = 600   # a record touched this recently may belong to a launch in progress
UNCERTAIN = ("created", "launching", "launch_uncertain")


class OpsError(Exception):
    """An operation was refused. `code` is stable."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def _disp():
    import issue_dispatcher
    return issue_dispatcher


# -- profiles -------------------------------------------------------------------------------------
def profiles_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    return base / "pi-coding-orchestrator" / "batch-profiles.json"


def _private(path: Path) -> None:
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OpsError("PROFILE_UNTRUSTED", f"{path} must be owned by you and readable by nobody else (chmod 600)")


def load_profiles(path: Path | None = None) -> dict:
    path = path or profiles_path()
    if not path.exists():
        return {}
    _private(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        profiles = data["profiles"]
        if data.get("version") != VERSION or not isinstance(profiles, dict):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise OpsError("PROFILE_INVALID", f"{path} is not a readable profile file; fix or remove it") from None
    return profiles


def profile_for(repository: str, path: Path | None = None) -> dict | None:
    entry = load_profiles(path).get(repository.casefold())
    if entry is None:
        return None
    if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) or not Path(entry[k]).is_absolute()
                                          for k in ("dispatcher_config", "state_dir", "checkout", "dispatcher_state")) \
            or not isinstance(entry.get("queue"), str):
        raise OpsError("PROFILE_INVALID", f"the profile of {repository} is incomplete; set it again")
    if not isinstance(entry.get("repository"), str) or entry["repository"].casefold() != repository.casefold():
        raise OpsError("PROFILE_MISMATCH", f"the profile stored for {repository} describes "
                       f"{str(entry.get('repository'))[:80]}; a profile is never applied to another repository")
    return entry


def profile_digest(entry: dict) -> str:
    body = {k: entry[k] for k in ("repository", "dispatcher_config", "state_dir", "checkout", "queue", "dispatcher_state")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def proposed_profile(repository: str, checkout: Path, dispatcher_config: Path, state_dir: Path) -> dict:
    """A profile for these paths, verified to describe this repository. Raises OpsError; writes nothing."""
    if not REPO.fullmatch(repository):
        raise OpsError("PROFILE_INVALID", "the repository must be owner/name")
    config, state, checkout = (Path(p).expanduser() for p in (dispatcher_config, state_dir, checkout))
    if not config.is_absolute() or not state.is_absolute():
        raise OpsError("PROFILE_INVALID", "the dispatcher configuration and the state directory must be absolute paths")
    disp = _disp()
    try:
        cfg = disp.load_config(config)
    except (disp.DispatcherError, OSError, ValueError, TypeError) as exc:
        raise OpsError("PROFILE_INVALID", f"{config} is not a loadable dispatcher configuration ({type(exc).__name__})") from None
    if repository.casefold() not in cfg["targets"]:
        raise OpsError("PROFILE_INVALID", f"{config} does not list {repository} as a target; a profile never binds a "
                       "repository to a dispatcher that cannot deliver to it")
    return {"repository": repository, "dispatcher_config": str(config.resolve()), "state_dir": str(state.resolve()),
            "checkout": str(checkout.resolve()), "queue": cfg["queue"], "dispatcher_state": str(cfg["state"])}


def save_profile(entry: dict, confirm, *, path: Path | None = None) -> dict:
    """Store the profile once `confirm(entry, digest)` returns the digest (a typed confirmation at a terminal)."""
    path = path or profiles_path()
    value = profile_digest(entry)
    if confirm(entry, value) != value:
        raise OpsError("PROFILE_CANCELLED", "the profile was not confirmed; nothing was written")
    profiles = load_profiles(path)
    profiles[entry["repository"].casefold()] = {**entry, "confirmed_at": activity.now(), "digest": value}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_io.atomic_write_json(path, {"version": VERSION, "profiles": profiles}, refuse_symlinks=False, indent=2, sort_keys=True)
    os.chmod(path, 0o600)
    return profiles[entry["repository"].casefold()]


def remove_profile(repository: str, *, path: Path | None = None) -> bool:
    path = path or profiles_path()
    profiles = load_profiles(path)
    if profiles.pop(repository.casefold(), None) is None:
        return False
    atomic_io.atomic_write_json(path, {"version": VERSION, "profiles": profiles}, refuse_symlinks=False, indent=2, sort_keys=True)
    os.chmod(path, 0o600)
    return True


def resolve(repository: str, *, flag_config: Path | None, flag_state: Path | None, env: dict | None = None,
            default_config: Path | None = None, path: Path | None = None) -> dict:
    """Which dispatcher configuration and state directory a command uses, and where each came from. Fails closed.

    With a profile: its paths, always. A flag or environment variable naming a different path is PROFILE_MISMATCH,
    and so is a profile whose stored digest no longer matches its own fields. Without a profile: flag, then
    environment, then the default, exactly as before, reported as `source` so the caller can show it.
    """
    env = dict(os.environ if env is None else env)
    entry = profile_for(repository, path)
    env_config = env.get("PICO_DISPATCHER_CONFIG")
    env_state = env.get("PI_ORCHESTRATOR_STATE_DIR")
    if entry is None:
        config = flag_config or (Path(env_config).expanduser() if env_config else default_config)
        state = flag_state or (Path(env_state).expanduser() if env_state else
                               Path(env.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "pi-coding-orchestrator")
        return {"profile": None, "dispatcher_config": str(config) if config else None, "state_dir": str(state),
                "source": {"dispatcher_config": "flag" if flag_config else "environment" if env_config else
                           "default" if config else "none",
                           "state_dir": "flag" if flag_state else "environment" if env_state else "default"}}
    if entry.get("digest") != profile_digest(entry):
        raise OpsError("PROFILE_MISMATCH", f"the stored profile of {repository} was edited after it was trusted; "
                       "set it again with `pico batch profile set`")
    # The launcher always exports its default state directory; that is a default, not the operator naming another one.
    default_state = Path(env.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "pi-coding-orchestrator"
    if env_state and Path(env_state).expanduser().resolve() == default_state.resolve():
        env_state = None
    for label, given, bound in (("--dispatcher-config", flag_config, entry["dispatcher_config"]),
                                ("PICO_DISPATCHER_CONFIG", env_config, entry["dispatcher_config"]),
                                ("--state-dir", flag_state, entry["state_dir"]),
                                ("PI_ORCHESTRATOR_STATE_DIR", env_state, entry["state_dir"])):
        if given and str(Path(given).expanduser().resolve()) != bound:
            raise OpsError("PROFILE_MISMATCH", f"{label} is {given}, but the trusted profile of {repository} binds {bound}. "
                           "Nothing was read from the other location. Unset it, or change the profile with "
                           "`pico batch profile set`")
    return {"profile": entry, "dispatcher_config": entry["dispatcher_config"], "state_dir": entry["state_dir"],
            "source": {"dispatcher_config": "profile", "state_dir": "profile"}}


def verify_bound(resolved: dict, cfg: dict | None) -> None:
    """The profile binds the dispatcher DATABASE and queue, not only the configuration file's path."""
    entry = resolved.get("profile")
    if entry is None or cfg is None:
        return
    for label, bound, live in (("dispatcher database (state_path)", entry["dispatcher_state"], str(cfg["state"])),
                               ("queue repository", entry["queue"].casefold(), cfg["queue"].casefold())):
        if bound != live:
            raise OpsError("PROFILE_MISMATCH", f"{entry['dispatcher_config']} now names another {label} ({live}) than the "
                           f"one trusted in the profile ({bound}). Nothing was read from it; review the change and set "
                           "the profile again")


def describe(resolved: dict, cfg: dict | None) -> str:
    source = resolved["source"]
    return (f"Dispatcher configuration: {resolved['dispatcher_config'] or 'none'} ({source['dispatcher_config']}); "
            f"dispatcher database: {cfg['state'] if cfg else 'none'}; runtime state: {resolved['state_dir']} "
            f"({source['state_dir']})" + ("" if resolved["profile"] else "; no trusted profile for this repository"))


# -- execution records ----------------------------------------------------------------------------
def _liveness(path: Path) -> tuple[bool | None, dict]:
    """(alive, facts) from the raw file, whatever its version. True: a recorded process is alive. False: every recorded
    process is gone and the status is not one that may precede a process. None: it cannot be told."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    pids, odd = [], False
    for key in ("pid", "supervisor_pid", "watchdog_pid"):
        value = raw.get(key)
        if value is None:
            continue
        if type(value) is not int or value <= 0:
            odd = True
        else:
            pids.append(value)
    facts = {"status": raw.get("status") if isinstance(raw.get("status"), str) else None, "pids": pids,
             "execution_id": raw.get("execution_id") if isinstance(raw.get("execution_id"), str) else None,
             "repository": raw.get("repository") if isinstance(raw.get("repository"), str) else None,
             "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None}
    if any(headless_run.pid_alive(pid) for pid in pids):  # a reused pid counts as alive: reconciliation waits
        return True, facts
    if odd or facts["status"] in UNCERTAIN or (facts["status"] == "launched" and not pids):
        return None, facts  # a child may exist that the record does not name
    return (False if facts["status"] else None), facts


def inventory(state_dir: Path, *, clock=time.time) -> list[dict]:
    """Every execution record the launch barrier looks at under `state_dir`, with whether it holds the slot. Read-only."""
    base = Path(state_dir) / "executions"
    blocking = {b["path"]: b for b in headless_run.describe_barriers(Path(state_dir))}
    result = []
    for directory in sorted(p for p in base.glob("*") if p.is_dir()) if base.is_dir() else []:
        for path in sorted(directory.glob("*.json")):
            alive, facts = _liveness(path)
            try:
                modified = path.stat().st_mtime
            except OSError:
                modified = None
            block = blocking.pop(str(path), None)
            result.append({
                "path": str(path), "repository_key": directory.name,
                "execution_id": str(facts.get("execution_id") or path.stem)[:200],
                "status": (block or {}).get("status") or str(facts.get("status") or "unreadable")[:40],
                "repository": facts.get("repository"), "updated_at": facts.get("updated_at"),
                "pids": facts.get("pids", []), "process_alive": alive, "blocking": block is not None,
                "category": (block or {}).get("category"), "reason": (block or {}).get("reason"),
                "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(modified)) if modified else None,
                "recent": modified is None or clock() - modified < RECENT_SECONDS})
    for path, block in sorted(blocking.items()):  # anything else the barrier counts (an unreadable directory, ...)
        result.append({"path": path, "repository_key": Path(path).parent.name, "execution_id": block["execution_id"],
                       "status": block["status"], "repository": None, "updated_at": None, "pids": [], "process_alive": None,
                       "blocking": True, "category": block["category"], "reason": block["reason"], "modified": None,
                       "recent": True})
    return result


def quarantine_phrase(entry: dict) -> str:
    return f"no process is running for {Path(entry['path']).parent.name}/{Path(entry['path']).name}"


def _select(state_dir: Path, selector: str, clock) -> dict:
    matches = [e for e in inventory(Path(state_dir), clock=clock)
               if selector in (e["path"], f"{e['repository_key']}/{Path(e['path']).name}")]
    if len(matches) != 1:
        raise OpsError("EXECUTION_NOT_FOUND", f"{selector!r} names {len(matches)} records; use the path or "
                       "<repository key>/<file> shown by `pico batch executions`")
    entry = matches[0]
    if not entry["blocking"]:
        raise OpsError("EXECUTION_NOT_BLOCKING", f"{entry['execution_id']} ({entry['status']}) does not hold the launch "
                       "slot; there is nothing to reconcile")
    if entry["process_alive"]:
        raise OpsError("EXECUTION_ACTIVE", f"{entry['execution_id']} still has a live process (pid {entry['pids']}). Stop it "
                       "with `pico exec cancel` or wait for it; a live execution is never set aside")
    if entry["recent"]:
        raise OpsError("EXECUTION_ACTIVE", f"{entry['execution_id']} was written less than {RECENT_SECONDS // 60} minutes ago "
                       "and may belong to a launch in progress; check it with `pico exec status` or try again later")
    return entry


def quarantine(state_dir: Path, selector: str, confirm, *, actor: str, clock=time.time) -> dict:
    """Move ONE record that holds the launch slot out of the registry. Never deletes, never signals a process.

    `selector` is the record's path or its `<repository key>/<file name>`. Refused: a record with a live process
    (its child, supervisor or watchdog), one written in the last few minutes, one that does not hold the slot, an
    ambiguous selector, and a record whose own lock is held. `confirm(entry, phrase)` must return the exact phrase
    the operator typed. After the confirmation everything is checked again under the launch lock, with the file's
    content unchanged, so a launch that completed while the operator was typing is not set aside.
    """
    base = Path(state_dir) / "executions"
    entry = _select(state_dir, selector, clock)
    source = Path(entry["path"])
    try:
        before = source.read_bytes()
    except OSError:
        before = None
    phrase = quarantine_phrase(entry)
    if confirm(entry, phrase) != phrase:
        raise OpsError("EXECUTION_RECONCILE_CANCELLED", "the confirmation was not typed; nothing was moved")
    with open(base / ".launch.lock", "a+", encoding="utf-8") as launch:  # the lock every launch takes to be admitted
        fcntl.flock(launch, fcntl.LOCK_EX)
        try:
            entry = _select(state_dir, selector, clock)
            try:
                now = source.read_bytes()
            except OSError:
                now = None
            if now != before:
                raise OpsError("EXECUTION_ACTIVE", f"{entry['execution_id']} changed while you were confirming; inspect it again")
            with open(source.with_name(source.name + ".lock"), "a+", encoding="utf-8") as record_lock:
                try:
                    fcntl.flock(record_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise OpsError("EXECUTION_ACTIVE", f"{entry['execution_id']} is being updated by another process") from None
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))
                target = base / QUARANTINE / stamp / entry["repository_key"] / source.name
                for folder in (base / QUARANTINE, base / QUARANTINE / stamp, target.parent):
                    folder.mkdir(mode=0o700, exist_ok=True)
                if target.exists():
                    raise OpsError("EXECUTION_RECONCILE_CANCELLED", f"{target} already exists; try again in a second")
                os.replace(source, target)  # the record only; its lock file stays where every process expects it
        finally:
            fcntl.flock(launch, fcntl.LOCK_UN)
    receipt = {"at": activity.now(), "actor": actor[:100], "execution_id": entry["execution_id"], "status": entry["status"],
               "category": entry["category"], "from": str(source), "to": str(target), "action": "quarantined"}
    with open(base / QUARANTINE / "log.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(receipt, sort_keys=True) + "\n")
    return receipt


# -- doctor ---------------------------------------------------------------------------------------
def _check(checks: list, identifier: str, status: str, detail: str, fix: str | None = None) -> None:
    checks.append({"id": identifier, "status": status, "detail": detail[:600], "fix": fix})


def _run(argv: list[str], *, env: dict | None = None, cwd: str | None = None, timeout: int = 20) -> tuple[int, str, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env, cwd=cwd)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", type(exc).__name__
    return done.returncode, done.stdout, done.stderr


def dispatcher_running(cfg: dict) -> bool | None:
    """Whether a dispatcher service holds this database's lock. None when that cannot be told. Never blocks."""
    lock_path = Path(cfg["state"]).with_suffix(".lock")
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "r", encoding="utf-8") as lock:  # never creates the file; the lock is held for an instant
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def doctor(repository: str, checkout: Path, resolved: dict, *, run=_run, gh=None, prepare=audit_backends.prepare,
           running=dispatcher_running, db=None) -> dict:
    """Every prerequisite of an unattended batch for this repository, one check each. Read-only; starts no model.

    `gh(kind, args)` runs `gh` with the queue or the target credential and returns parsed JSON (tests inject it).
    """
    disp = _disp()
    checks: list[dict] = []
    profile = resolved["profile"]
    _check(checks, "profile", "ok" if profile else "warn",
           f"trusted profile: {profile['dispatcher_config']}, state {profile['state_dir']}" if profile else
           f"no trusted profile; using {resolved['dispatcher_config'] or 'no configuration'} "
           f"({resolved['source']['dispatcher_config']}) and state {resolved['state_dir']} ({resolved['source']['state_dir']})",
           None if profile else "pico batch profile set --dispatcher-config <dispatcher.json> --state-dir <dir>")
    cfg = None
    if not resolved["dispatcher_config"]:
        _check(checks, "dispatcher_config", "fail", "no dispatcher configuration", "see docs/issue-dispatcher.md")
    else:
        try:
            cfg = disp.load_config(Path(resolved["dispatcher_config"]))
            _check(checks, "dispatcher_config", "ok", f"{resolved['dispatcher_config']}: queue {cfg['queue']}, database {cfg['state']}")
        except Exception as exc:  # noqa: BLE001 - any load failure is this one finding
            _check(checks, "dispatcher_config", "fail", f"{resolved['dispatcher_config']} does not load: {str(exc)[:200]}",
                   "fix the file; see docs/issue-dispatcher.md")
    key = repository.casefold()
    options = delivery_autopilot.settings(cfg, repository) if cfg else None
    expected = sorted((cfg.get("delivery_expected_checks") or {}).get(key) or []) if cfg else []
    if cfg:
        missing = [name for name, good in (("target on the allowlist (targets)", key in cfg["targets"]),
                                           ("delivery_autopilot for the target", bool(options)),
                                           ("delivery_expected_checks for the target", bool(expected)),
                                           ("separate credentials (queue_token_file, target_gh_config_dir)",
                                            "target_gh_config_dir" in cfg)) if not good]
        _check(checks, "batch_configuration", "fail" if missing else "ok",
               "missing: " + "; ".join(missing) if missing else f"target allowlisted, autopilot opted in, expected checks "
               f"{', '.join(expected)}, separate credentials", "add them to the dispatcher configuration" if missing else None)

    # GitHub CLI version: the dispatcher refuses to serve below its minimum.
    code, out, _ = run([cfg["gh"] if cfg else "gh", "--version"])
    found = re.search(r"gh version (\d+)\.(\d+)\.(\d+)", out or "")
    minimum = ".".join(map(str, disp.MIN_GH))
    if code != 0 or not found:
        _check(checks, "gh_version", "fail", "the GitHub CLI cannot be started", f"install gh >= {minimum}")
    elif tuple(map(int, found.groups())) < disp.MIN_GH:
        _check(checks, "gh_version", "fail", f"gh {'.'.join(found.groups())} is older than {minimum}; the dispatcher service "
               "refuses to start with it", f"upgrade gh to >= {minimum}")
    else:
        _check(checks, "gh_version", "ok", f"gh {'.'.join(found.groups())} (minimum {minimum})")

    def call(kind: str, args: list[str]):
        if gh is not None:
            return gh(kind, args)
        env = disp.queue_env(cfg) if kind == "queue" else disp.target_env(cfg)
        return disp.command([cfg["gh"], *args], env=env)

    def attempt(identifier: str, what: str, fn, fix: str):
        try:
            return fn()
        except delivery_batch.AuthorityDenied as exc:
            _check(checks, identifier, "fail", str(exc), fix)
        except Exception as exc:  # noqa: BLE001 - classified by text; gh errors never carry credentials
            text = str(exc)
            status = "fail" if any(s in text for s in ("401", "403", "404", "credential", "authentication")) else "unknown"
            _check(checks, identifier, status, f"{what}: {text[:200] or type(exc).__name__}", fix)
        return None

    default_branch, head = None, None
    if cfg and "target_gh_config_dir" in cfg:
        def queue():
            login = call("queue", ["api", "user"])["login"]
            repo = call("queue", ["api", f"repos/{cfg['queue']}"])
            call("queue", ["api", f"repos/{cfg['queue']}/labels/pico:queued"])
            return f"{login} can read {cfg['queue']} ({'private' if repo.get('private') else 'PUBLIC'}), label pico:queued exists" \
                + ("" if (repo.get("permissions") or {}).get("push") else "; it may not be able to create issues")
        detail = attempt("queue_credential", "the queue credential", queue,
                         "check queue_token_file, its scope on the queue repository, and the pico:queued label")
        if detail:
            _check(checks, "queue_credential", "ok" if "PUBLIC" not in detail else "warn", detail)

        def target():
            repo = call("target", ["api", f"repos/{repository}"])
            if str(repo.get("full_name", "")).casefold() != key:
                raise RuntimeError("404 GitHub returned another repository")
            if not (repo.get("permissions") or {}).get("push"):
                raise RuntimeError("403 the target credential cannot push")
            return repo["default_branch"]
        default_branch = attempt("target_credential", "the target credential", target,
                                 "check target_gh_config_dir/hosts.yml and the token's Contents and Pull requests write access")
        if default_branch:
            _check(checks, "target_credential", "ok", f"can read and push to {repository}; default branch {default_branch}")

        def policy():
            authority = delivery_batch.live_authority(lambda a: call("target", a), repository)
            delivery_batch.require_permissions(authority, delivery_batch.REQUIRED_PERMISSIONS)
            return authority
        authority = attempt("repository_policy", ".pi/autonomy.yaml on the default branch", policy,
                            "commit .pi/autonomy.yaml on the default branch granting push_branch, create_pr, mark_pr_ready "
                            "and merge.enabled")
        if authority:
            head = authority["commit"]
            ceiling = authority["policy"]["permissions"]["merge"].get("max_failure_cost")
            _check(checks, "repository_policy", "ok", f"{delivery_batch.POLICY_PATH} at {head[:12]} grants "
                   f"{', '.join(delivery_batch.REQUIRED_PERMISSIONS)}; merge ceiling {ceiling}")

        if default_branch:
            try:
                merge_method = (options or {}).get("merge_method", "merge")
                try:
                    rules = call("target", ["api", f"repos/{repository}/branches/{default_branch}/protection"])
                except Exception as exc:  # noqa: BLE001
                    if "not protected" not in str(exc).lower():
                        raise
                    rules = None
                # Repository rulesets are separate from classic protection and can require the same things.
                active = call("target", ["api", f"repos/{repository}/rules/branches/{default_branch}"])
                active = [r for r in active if isinstance(r, dict)] if isinstance(active, list) else []
                classic = rules or {}
                reviews_rule = classic.get("required_pull_request_reviews") or {}
                contexts = set((classic.get("required_status_checks") or {}).get("contexts") or [])
                contexts |= {c.get("context") for c in (classic.get("required_status_checks") or {}).get("checks") or []
                             if isinstance(c, dict)}
                reviews = reviews_rule.get("required_approving_review_count") or 0
                blocking = []
                if reviews_rule.get("require_code_owner_reviews"):
                    blocking.append("a code owner review is required")
                if (classic.get("lock_branch") or {}).get("enabled"):
                    blocking.append("the branch is locked")
                if (classic.get("required_linear_history") or {}).get("enabled") and merge_method == "merge":
                    blocking.append("linear history is required but the merge method is merge")
                for rule in active:
                    parameters = rule.get("parameters") if isinstance(rule.get("parameters"), dict) else {}
                    if rule.get("type") == "pull_request":
                        reviews = max(reviews, parameters.get("required_approving_review_count") or 0)
                        if parameters.get("require_code_owner_review"):
                            blocking.append("a ruleset requires a code owner review")
                    elif rule.get("type") == "required_status_checks":
                        contexts |= {c.get("context") for c in parameters.get("required_status_checks") or [] if isinstance(c, dict)}
                    elif rule.get("type") == "required_linear_history" and merge_method == "merge":
                        blocking.append("a ruleset requires linear history but the merge method is merge")
                contexts = sorted(c for c in contexts if isinstance(c, str))
                absent = [c for c in expected if c not in contexts]
                if reviews:
                    blocking.insert(0, f"{reviews} approving review(s) are required and the autopilot never approves")
                if blocking:
                    _check(checks, "branch_protection", "fail", f"{default_branch}: " + "; ".join(blocking)
                           + ". Nothing would merge unattended",
                           "change the rule for this branch, or merge by hand")
                elif rules is None and not active:
                    _check(checks, "branch_protection", "warn", f"{default_branch} has no branch protection and no ruleset: "
                           "only the dispatcher's own gates stand between a pull request and the branch",
                           "protect the branch and require the expected checks")
                elif absent:
                    _check(checks, "branch_protection", "warn", f"{default_branch} is protected, but GitHub does not require "
                           f"{', '.join(absent)}; the dispatcher still requires them before merging",
                           "add them to the branch's required status checks")
                else:
                    _check(checks, "branch_protection", "ok", f"{default_branch} requires {', '.join(contexts) or 'no checks'}; "
                           "no required approving review")
            except Exception as exc:  # noqa: BLE001 - a 403 or 404 here says nothing about the rules themselves
                _check(checks, "branch_protection", "unknown", f"the branch rules are not readable with the target "
                       f"credential ({str(exc)[:120]})", "grant Administration read, or verify the rules by hand")
        if head and expected:
            # A hint only: the dispatcher reads Actions jobs and commit statuses per pull request (fine-grained tokens
            # cannot hold the Checks permission), so an unreadable or incomplete list here is unknown, never a failure.
            try:
                runs = call("target", ["api", f"repos/{repository}/commits/{head}/check-runs?per_page=100"])
                names = {r.get("name") for r in runs.get("check_runs") or [] if isinstance(r, dict)}
                absent = [c for c in expected if c not in names]
                partial = type(runs.get("total_count")) is int and runs["total_count"] > len(runs.get("check_runs") or [])
                if not absent:
                    _check(checks, "expected_checks", "ok", f"{', '.join(expected)} ran on {head[:12]}")
                elif partial:
                    _check(checks, "expected_checks", "unknown", f"{', '.join(absent)} not among the first 100 check runs of "
                           f"{head[:12]}", "compare delivery_expected_checks with a recent pull request by hand")
                else:
                    _check(checks, "expected_checks", "warn", f"{', '.join(absent)} did not appear among the check runs of the "
                           f"default branch head {head[:12]}. A misspelt name would make every delivery wait forever; "
                           "commit statuses and workflows that run only on pull requests are not visible here",
                           "compare delivery_expected_checks with the names GitHub shows on a recent pull request")
            except Exception as exc:  # noqa: BLE001
                _check(checks, "expected_checks", "unknown", f"check runs of {head[:12]} are not readable with the target "
                       f"credential ({str(exc)[:100]})", "compare delivery_expected_checks with a recent pull request by hand")

    # Auditor: the configured backend, with its own preflight. No model is started.
    if options:
        try:
            binding = delivery_autopilot.audit_binding(options)
            if options.get("backend", audit_backends.API) == audit_backends.API:
                delivery_autopilot.api_key(cfg)
                detail = f"anthropic-api, {binding['model']}, key readable"
            else:
                session = prepare(options)
                detail = f"{session['backend']} {session['version']}, {session['model']}, login {session['auth_mode']}"
            _check(checks, "auditor", "ok", detail + "; no model call was made")
        except (audit_backends.Unavailable, delivery_autopilot.CredentialUnavailable) as exc:
            _check(checks, "auditor", "fail", str(exc), "see 'Audit backend' in docs/issue-dispatcher.md")
        except Exception as exc:  # noqa: BLE001
            _check(checks, "auditor", "unknown", f"the audit backend could not be checked ({type(exc).__name__})", None)

    # Git: identity for commits, and the transport the lead will push through.
    target_checkout = cfg["targets"].get(key) if cfg else None
    where = target_checkout or str(checkout)  # the checkout the dispatcher's runs use, not the operator's clone
    try:
        headless_run.git_identity_environment(Path(where), dict(os.environ))
        _check(checks, "git_identity", "ok", f"author and committer identity are configured for {where} in this environment "
               "(the service's environment may differ)")
    except headless_run.HeadlessError as exc:
        _check(checks, "git_identity", "fail", exc.detail, "git config user.name / user.email for the service account")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "git_identity", "unknown", type(exc).__name__, None)
    code, out, err = run(["git", "-C", where, "ls-remote", "--heads", "origin"], timeout=30,
                         env={**_disp().clean_github_env(), "GIT_TERMINAL_PROMPT": "0"})
    if code == 0:
        _check(checks, "git_transport", "ok", f"`git ls-remote origin` works in {where} ({len(out.splitlines())} branches). "
               "Read access only: pushing is not tested, because that would write")
    else:
        _check(checks, "git_transport", "fail", f"`git ls-remote origin` failed in {where} (exit {code}): "
               f"{(err.strip().splitlines() or ['no output'])[-1][:160]}",
               "configure Git credentials for the target remote for the service user (credential helper or SSH key)")

    # Dispatcher service and the launch slot.
    if cfg:
        state = running(cfg)
        _check(checks, "dispatcher_service", {True: "ok", False: "warn", None: "unknown"}[state],
               {True: "a dispatcher service holds the lock of this database",
                False: "no dispatcher service is running on this database: an approved batch will not advance",
                None: "the dispatcher lock could not be probed"}[state],
               None if state else f"python3 tools/issue_dispatcher.py --config {resolved['dispatcher_config']} serve")
    records = [e for e in inventory(Path(resolved["state_dir"])) if e["blocking"]]
    running_now = [e for e in records if e["category"] == "active" and e["process_alive"]]
    stuck = [e for e in records if e not in running_now]
    if stuck:
        names = ", ".join(f"{e['execution_id']} ({e['category']})" for e in stuck[:8])
        _check(checks, "execution_admission", "fail", f"{len(stuck)} execution record(s) in {resolved['state_dir']} hold the "
               f"global launch slot with no live process, so nothing new will launch: {names}{' ...' if len(stuck) > 8 else ''}",
               "pico batch executions   # inspect, then reconcile each one explicitly")
    elif running_now:
        _check(checks, "execution_admission", "ok", f"{len(running_now)} execution(s) are running in {resolved['state_dir']} "
               f"({', '.join(e['execution_id'] for e in running_now[:5])}); new launches wait for them, as designed")
    else:
        _check(checks, "execution_admission", "ok", f"no execution record in {resolved['state_dir']} holds the launch slot")
    if db is None and cfg and Path(cfg["state"]).is_file():
        try:  # read-only: the doctor never creates or migrates the dispatcher database
            db = sqlite3.connect(Path(cfg["state"]).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            db.row_factory = sqlite3.Row
        except sqlite3.Error:
            db = None
    if db is not None:
        try:
            approved = {r["number"] for r in db.execute("SELECT number FROM approvals WHERE state IN ('approved','launching')")}
            active = db.execute("SELECT COUNT(*) FROM approvals WHERE state IN ('approved','launching','running','launch_uncertain')").fetchone()[0]
            waiting = {n: b for n, b in disp.admission_blocks(db).items() if n in approved}
        except sqlite3.Error:
            approved, active, waiting = set(), 0, {}
        elsewhere = sorted({b["state_dir"] for b in waiting.values() if b.get("state_dir")
                            and Path(b["state_dir"]).resolve() != Path(resolved["state_dir"]).resolve()})
        if elsewhere:
            _check(checks, "dispatcher_queue", "fail", f"the dispatcher's runs use the runtime state directory {elsewhere[0]}, "
                   f"not {resolved['state_dir']}: the checks above looked at the wrong registry",
                   "start the dispatcher service with PI_CODING_ORCHESTRATOR_STATE_DIR set to the profile's directory, or "
                   "set the profile to the directory the service uses")
        elif waiting:
            _check(checks, "dispatcher_queue", "fail", "; ".join(f"queue #{n}: {b['detail']}" for n, b in sorted(waiting.items()))[:600],
                   "pico batch executions")
        else:
            _check(checks, "dispatcher_queue", "ok", f"{active} dispatcher job(s) approved or running; none held at admission")
    counts = {s: sum(c["status"] == s for c in checks) for s in STATUSES}
    return {"version": VERSION, "kind": "pico-batch-doctor", "repository": repository, "ready": counts["fail"] == 0,
            "counts": counts, "checks": checks,
            "resolved": {k: resolved[k] for k in ("dispatcher_config", "state_dir", "source")},
            "note": "ready means no check failed; warn and unknown still need a look. This is routing and "
                    "prerequisites, not OS-level isolation of the agents."}


def render_doctor(report: dict) -> str:
    marks = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL", "unknown": "??  "}
    lines = [f"Batch doctor for {report['repository']}: " + ("no failing check" if report["ready"] else "NOT READY")
             + f" ({report['counts']['ok']} ok, {report['counts']['warn']} warn, {report['counts']['fail']} fail, "
               f"{report['counts']['unknown']} unknown)"]
    for check in report["checks"]:
        lines.append(f"  [{marks[check['status']]}] {check['id']}: {check['detail']}")
        if check["fix"] and check["status"] != "ok":
            lines.append(f"           -> {check['fix']}")
    lines.append(report["note"])
    return "\n".join(lines)


def render_inventory(entries: list[dict], state_dir: str) -> str:
    blocking = [e for e in entries if e["blocking"]]
    lines = [f"{len(entries)} execution record(s) in {state_dir}/executions; {len(blocking)} hold the global launch slot."]
    for e in entries:
        alive = {True: f"process alive (pid {e['pids']})", False: "no live process",
                 None: "process UNKNOWN (cannot be told from the record)"}[e["process_alive"]]
        lines.append(f"  {'BLOCKING' if e['blocking'] else '        '} {e['repository_key']}/{Path(e['path']).name}  "
                     f"{e['status']}  {alive}  modified {e['modified']}" + (f"  [{e['category']}: {e['reason']}]" if e["blocking"] else ""))
    if blocking:
        lines += ["", "To reconcile one blocking record after checking that no process belongs to it:",
                  "  pico batch executions reconcile <repository key>/<file>",
                  "It is moved to executions/.quarantine/ (never deleted). A record with a live process is refused;",
                  "stop that execution with `pico exec cancel` instead. Records that do not block need no action."]
    return "\n".join(lines)
