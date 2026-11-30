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
                                          for k in ("dispatcher_config", "state_dir", "checkout")):
        raise OpsError("PROFILE_INVALID", f"the profile of {repository} is incomplete; set it again")
    return entry


def profile_digest(entry: dict) -> str:
    body = {k: entry[k] for k in ("repository", "dispatcher_config", "state_dir", "checkout")}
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
    profiles[entry["repository"].casefold()] = {**entry, "trusted_at": activity.now(), "digest": value}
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
        state = flag_state or (Path(env_state).expanduser() if env_state else headless_run.state_root())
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


def describe(resolved: dict, cfg: dict | None) -> str:
    source = resolved["source"]
    return (f"Dispatcher configuration: {resolved['dispatcher_config'] or 'none'} ({source['dispatcher_config']}); "
            f"dispatcher database: {cfg['state'] if cfg else 'none'}; runtime state: {resolved['state_dir']} "
            f"({source['state_dir']})" + ("" if resolved["profile"] else "; no trusted profile for this repository"))


# -- execution records ----------------------------------------------------------------------------
def inventory(state_dir: Path) -> list[dict]:
    """Every execution record under `state_dir`, with whether it holds the global launch slot. Read-only."""
    base = Path(state_dir) / "executions"
    blocking = {b["path"]: b for b in headless_run.describe_barriers(Path(state_dir))}
    result = []
    for directory in sorted(p for p in base.glob("*") if p.is_dir() and not p.name.startswith(".")) if base.is_dir() else []:
        for path in sorted(directory.glob("*.json")):
            entry = {"path": str(path), "repository_key": directory.name, "execution_id": path.stem, "status": "unreadable",
                     "repository": None, "updated_at": None, "pid": None, "process_alive": None, "blocking": False,
                     "category": None, "reason": None}
            try:
                record = headless_run.load_record(path)
            except (headless_run.HeadlessError, OSError):
                record = None
            if isinstance(record, dict):
                entry.update(execution_id=str(record.get("execution_id") or path.stem)[:200], status=str(record.get("status"))[:40],
                             repository=record.get("repository") if isinstance(record.get("repository"), str) else None,
                             updated_at=record.get("updated_at") if isinstance(record.get("updated_at"), str) else None,
                             pid=record.get("pid") if type(record.get("pid")) is int else None)
                # Conservative: any live process with the recorded pid counts, even when the record cannot prove it
                # is the same one. A reused pid makes reconciliation wait; it never sets a live execution aside.
                entry["process_alive"] = headless_run.pid_alive(entry["pid"]) if entry["pid"] else False
            block = blocking.get(str(path))
            if block:
                entry.update(blocking=True, category=block["category"], reason=block["reason"])
            try:
                entry["modified"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime))
            except OSError:
                entry["modified"] = None
            result.append(entry)
    return result


def quarantine_phrase(entry: dict) -> str:
    return f"no process is running for {Path(entry['path']).parent.name}/{Path(entry['path']).name}"


def quarantine(state_dir: Path, selector: str, confirm, *, actor: str, clock=time.time) -> dict:
    """Move ONE record that holds the launch slot out of the registry. Never deletes, never signals a process.

    `selector` is the record's path or its `<repository key>/<file name>`. A record whose process is alive, a record
    that does not hold the slot, and an ambiguous selector are refused. `confirm(entry, phrase)` must return the
    exact phrase the operator typed.
    """
    base = Path(state_dir) / "executions"
    matches = [e for e in inventory(Path(state_dir))
               if selector in (e["path"], f"{e['repository_key']}/{Path(e['path']).name}")]
    if len(matches) != 1:
        raise OpsError("EXECUTION_NOT_FOUND", f"{selector!r} names {len(matches)} records; use the path or "
                       "<repository key>/<file> shown by `pico batch executions`")
    entry = matches[0]
    if not entry["blocking"]:
        raise OpsError("EXECUTION_NOT_BLOCKING", f"{entry['execution_id']} ({entry['status']}) does not hold the launch "
                       "slot; there is nothing to reconcile")
    if entry["process_alive"]:
        raise OpsError("EXECUTION_ACTIVE", f"{entry['execution_id']} still has a live process (pid {entry['pid']}). Stop it "
                       "with `pico exec cancel` or wait for it; a live execution is never set aside")
    phrase = quarantine_phrase(entry)
    if confirm(entry, phrase) != phrase:
        raise OpsError("EXECUTION_RECONCILE_CANCELLED", "the confirmation was not typed; nothing was moved")
    source = Path(entry["path"])
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))
    target = base / QUARANTINE / stamp / entry["repository_key"] / source.name
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists():
        raise OpsError("EXECUTION_RECONCILE_CANCELLED", f"{target} already exists; try again in a second")
    os.replace(source, target)
    lock = source.with_name(source.name + ".lock")
    if lock.exists():
        os.replace(lock, target.with_name(lock.name))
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
        with open(lock_path, "a+", encoding="utf-8") as lock:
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
            def protection():
                return call("target", ["api", f"repos/{repository}/branches/{default_branch}/protection"])
            try:
                rules = protection()
                contexts = sorted(set(((rules.get("required_status_checks") or {}).get("contexts")) or []))
                reviews = ((rules.get("required_pull_request_reviews") or {}).get("required_approving_review_count")) or 0
                absent = [c for c in expected if c not in contexts]
                if reviews:
                    _check(checks, "branch_protection", "fail", f"{default_branch} requires {reviews} approving review(s): the "
                           "autopilot never approves, so nothing would merge unattended",
                           "remove the required approving review for this branch, or merge by hand")
                elif absent:
                    _check(checks, "branch_protection", "warn", f"{default_branch} is protected, but GitHub does not require "
                           f"{', '.join(absent)}; the dispatcher still requires them before merging",
                           "add them to the branch's required status checks")
                else:
                    _check(checks, "branch_protection", "ok", f"{default_branch} requires {', '.join(contexts) or 'no checks'}; "
                           "no required approving review")
            except Exception as exc:  # noqa: BLE001
                if "404" in str(exc):
                    _check(checks, "branch_protection", "warn", f"{default_branch} has no branch protection: only the "
                           "dispatcher's own gates stand between a pull request and the branch",
                           "protect the branch and require the expected checks")
                else:
                    _check(checks, "branch_protection", "unknown", f"branch protection is not readable with the target "
                           f"credential ({str(exc)[:120]})", "grant Administration read, or verify the rules by hand")
        if head and expected:
            def seen():
                runs = call("target", ["api", f"repos/{repository}/commits/{head}/check-runs?per_page=100"])
                return {r.get("name") for r in runs.get("check_runs") or [] if isinstance(r, dict)}
            names = attempt("expected_checks", "check runs of the default branch head", seen, "grant Checks or Actions read")
            if names is not None:
                absent = [c for c in expected if c not in names]
                _check(checks, "expected_checks", "warn" if absent else "ok",
                       (f"{', '.join(absent)} did not run on the default branch head {head[:12]}; a misspelt name would make "
                        "every delivery wait forever") if absent else f"{', '.join(expected)} ran on {head[:12]}",
                       "compare delivery_expected_checks with the names GitHub shows on a recent pull request" if absent else None)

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
    try:
        headless_run.git_identity_environment(Path(checkout), dict(os.environ))
        _check(checks, "git_identity", "ok", "author and committer identity are configured")
    except headless_run.HeadlessError as exc:
        _check(checks, "git_identity", "fail", exc.detail, "git config user.name / user.email for the service account")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "git_identity", "unknown", type(exc).__name__, None)
    target_checkout = cfg["targets"].get(key) if cfg else None
    where = target_checkout or str(checkout)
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
    blockers = headless_run.describe_barriers(Path(resolved["state_dir"]))
    if blockers:
        names = ", ".join(f"{b['execution_id']} ({b['category']})" for b in blockers[:8])
        _check(checks, "execution_admission", "fail", f"{len(blockers)} execution record(s) in {resolved['state_dir']} hold the "
               f"global launch slot, so nothing new will launch: {names}{' ...' if len(blockers) > 8 else ''}",
               "pico batch executions   # inspect, then reconcile each one explicitly")
    else:
        _check(checks, "execution_admission", "ok", f"no execution record in {resolved['state_dir']} holds the launch slot")
    if db is not None:
        waiting = disp.admission_blocks(db)
        active = [dict(r) for r in db.execute("SELECT number, state, execution_id FROM approvals WHERE state IN "
                                             "('approved','launching','running','launch_uncertain')")]
        if waiting:
            _check(checks, "dispatcher_queue", "fail", "; ".join(f"queue #{n}: {b['detail']}" for n, b in sorted(waiting.items()))[:600],
                   "pico batch executions")
        else:
            _check(checks, "dispatcher_queue", "ok", f"{len(active)} dispatcher job(s) approved or running; none blocked at admission")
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
        alive = {True: "process alive", False: "no live process", None: "process unknown"}[e["process_alive"]]
        lines.append(f"  {'BLOCKING' if e['blocking'] else '        '} {e['repository_key']}/{Path(e['path']).name}  "
                     f"{e['status']}  {alive}  modified {e['modified']}" + (f"  [{e['category']}: {e['reason']}]" if e["blocking"] else ""))
    if blocking:
        lines += ["", "To reconcile one blocking record after checking that no process belongs to it:",
                  "  pico batch executions reconcile <repository key>/<file>",
                  "It is moved to executions/.quarantine/ (never deleted). A record with a live process is refused;",
                  "stop that execution with `pico exec cancel` instead. Records that do not block need no action."]
    return "\n".join(lines)
