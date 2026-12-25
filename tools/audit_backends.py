"""Audit backends of the delivery autopilot: where the one audit model call runs.

`tools/delivery_autopilot.py` owns the audit: the prompt, the report schema, the
pass rule, the attempt limit and every merge gate. This module only answers
"which model process produces the report" for the two command-line backends:

- `claude-code`: the installed Claude Code CLI in print mode, with the login the
  operator already has (`claude auth status`). No built-in tool, no MCP server,
  no settings file, no hook, no session file.
- `codex-cli`: `codex exec` with `--output-schema`, the read-only sandbox, no
  user configuration or rules, no session file, and a throwaway HOME. Codex
  keeps a shell tool in that mode; an audit in which the model used any tool
  (command, file change, MCP, web search, sub-agent) is discarded.

(`anthropic-api`, the original backend, stays in the autopilot.)

Both run in a new empty directory, with an allowlisted environment: no GitHub
token, no SSH agent, no Git override, and no provider API key unless the target
explicitly selects API-key authentication. The prompt goes to stdin; it already
contains everything the auditor may see.

Nothing here falls back. The configured backend and model are the only ones
used: no `--fallback-model`, no other backend, no paid API key when the target
asks for the subscription login. A missing binary, an unsupported version, a
missing login or the wrong kind of login is `Unavailable` (nothing was started).
A timeout, a quota or authentication error, tool use, a model other than the
one requested (Claude Code only: Codex does not report the serving model), or
output that is not the report is `Failed`. Neither can pass
an audit.

Flag provenance. Claude Code flags were read from `claude --help` of 2.1.332
and exercised there. Codex flags `--output-schema`, `--output-last-message`,
`--json`, `--ephemeral`, `--ignore-user-config`, `--ignore-rules`,
`--skip-git-repo-check`, the JSONL event and usage shapes and `codex login
status` were read from the Codex source (`codex-rs/exec/src/cli.rs`,
`exec_events.rs`, `cli/src/login.rs`); `--sandbox`, `--model`, `--cd` and
`--config` are long-standing shared options that could not be read there, so
every flag is checked against `codex exec --help` before a run and a missing
one is `Unavailable`. No Codex run has been made by the author of this module.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_backend

API, CLAUDE, CODEX = "anthropic-api", "claude-code", "codex-cli"
BACKENDS = (API, CLAUDE, CODEX)
AUTH_MODES = ("subscription", "api-key", "any")
PROFILE_TIER = "high"            # the default audit model is the family's `high` capacity profile
CODEX_PROVIDER_PREFIX = "openai-codex/"
PROBE_TIMEOUT = 20
KILL_GRACE = 5
MAX_OUTPUT = 8 * 1024 * 1024
# What a model process needs to start and reach its provider. Everything else is withheld.
ENV_NAMES = ("PATH", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR", "TMP", "TEMP",
             "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
             "ALL_PROXY", "https_proxy", "http_proxy", "no_proxy", "all_proxy")
# Where Claude Code keeps or receives its own login. Under `subscription` no other CLAUDE_* or ANTHROPIC_* variable
# is forwarded: a base URL, provider switch, custom header or model alias override could redirect or re-bill the audit.
CLAUDE_ENV = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR",
              "CLAUDE_CODE_OAUTH_TOKEN")
LOCALE = ("LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_COLLATE", "LC_NUMERIC", "LC_TIME", "LC_MONETARY")
CLAUDE_LOGINS = ("claude.ai", "oauth_token")   # `authMethod` values that are the subscription login; anything else is not
CLAUDE_MODEL = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{2,90}$")  # a full model id: an alias can resolve to another model
# Provider keys that would bill an API account. Forwarded only when the target selects api-key or any.
API_KEY_ENV = {CLAUDE: ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), CODEX: ("OPENAI_API_KEY", "CODEX_API_KEY")}
CLAUDE_FLAGS = ("--json-schema", "--tools", "--system-prompt", "--no-session-persistence", "--strict-mcp-config",
                "--setting-sources", "--disable-slash-commands", "--settings", "--effort")
CODEX_FLAGS = ("--output-schema", "--output-last-message", "--json", "--ephemeral", "--ignore-user-config",
               "--ignore-rules", "--skip-git-repo-check", "--sandbox", "--model", "--cd", "--config", "--color")
CODEX_PASSIVE_ITEMS = {"agent_message", "reasoning", "todo_list"}
QUOTA = re.compile(r"usage limit|rate.?limit|quota|too many requests|\b429\b|overloaded|credit balance|insufficient", re.I)
AUTH = re.compile(r"\b401\b|\b403\b|unauthori[sz]ed|not logged in|authentication|invalid api key|please run .*login|expired", re.I)
VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class Unavailable(Exception):
    """The backend cannot be used as configured. Nothing was started. `code` is stable."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class Failed(Exception):
    """A started audit produced no usable report. `usage` is what was observed before it failed."""

    def __init__(self, code: str, detail: str, usage: dict | None = None):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail
        self.usage = usage or {"input_tokens": 0, "output_tokens": 0, "observed": False}


def execute(argv: list[str], *, stdin: str = "", env: dict | None = None, cwd: str | None = None,
            timeout: float = PROBE_TIMEOUT) -> tuple[int, str, str]:
    """Run one fixed-argument process in its own process group; kill the whole group on timeout. Never a shell."""
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=env, cwd=cwd, start_new_session=True)
    except OSError as exc:
        raise FileNotFoundError(argv[0]) from exc
    try:
        out, err = process.communicate(stdin.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        try:  # a descendant that left the group can still hold the pipes: never wait for it
            process.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:
            for pipe in (process.stdout, process.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
        raise TimeoutError(argv[0]) from None
    return (process.returncode, out[:MAX_OUTPUT].decode("utf-8", errors="replace"),
            err[:MAX_OUTPUT].decode("utf-8", errors="replace"))


def child_env(backend: str, auth: str, home: str | None = None, source: dict | None = None) -> dict:
    """The allowlisted environment of one auditor process. Names only by rule; no GitHub, SSH or Git variable."""
    source = dict(os.environ if source is None else source)
    keys = API_KEY_ENV[backend]
    env = {name: source[name] for name in (*ENV_NAMES, *LOCALE) if name in source}
    for name, value in source.items():
        if backend == CLAUDE and name in CLAUDE_ENV:
            env[name] = value  # the stored login lives under HOME / CLAUDE_CONFIG_DIR / CLAUDE_CODE_OAUTH_TOKEN
        elif auth != "subscription" and (name in keys or (backend == CLAUDE and name.startswith(("CLAUDE_", "ANTHROPIC_")))):
            env[name] = value  # the target chose api-key or any: the operator's provider configuration applies
    if backend == CODEX:
        env.pop("HOME", None)
        # Codex finds its login under CODEX_HOME; HOME is a throwaway directory so `~` holds nothing of the operator's.
        env["CODEX_HOME"] = source.get("CODEX_HOME") or str(Path(source.get("HOME") or Path.home()) / ".codex")
        env["HOME"] = home or env["CODEX_HOME"]
    return env


def _profiles() -> tuple[dict, dict]:
    """PICO's effective model profiles and Claude Code compatibility rules, with the operator's model configuration."""
    import model_profiles
    return model_profiles._effective(model_profiles._load_raw(model_profiles.default_config_path()))


def default_model(backend: str) -> str:
    """The backend model id of the family's `high` profile, as every routed PICO step would resolve it."""
    if backend == API:
        return "claude-opus-5-5"
    try:
        policy, compatibility = _profiles()
        family = "claude" if backend == CLAUDE else "codex"
        profile = policy["model_profiles"][family]["capacity_models"][PROFILE_TIER]["model"]
        model = compatibility["claude_code_model_ids"][profile] if backend == CLAUDE \
            else profile.removeprefix(CODEX_PROVIDER_PREFIX)
    except Exception as exc:  # noqa: BLE001 - any broken profile configuration is one stable refusal
        raise Unavailable("AUDIT_MODEL_UNRESOLVED", f"PICO's {PROFILE_TIER} model profile cannot be resolved "
                          f"({type(exc).__name__}); set the target's model explicitly") from None
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,99}", model):
        raise Unavailable("AUDIT_MODEL_UNRESOLVED", "the profile's model id is not usable by this backend")
    return model


def _minimum_claude_version(model: str) -> tuple | None:
    try:
        _, compatibility = _profiles()
    except Exception:  # noqa: BLE001 - an explicit model does not depend on the profiles
        return None
    for profile, backend_model in compatibility["claude_code_model_ids"].items():
        required = compatibility["claude_code_minimum_versions"].get(profile)
        if backend_model == model and required and (match := VERSION.search(required)):
            return tuple(map(int, match.groups()))
    return None


def _probe(run, argv: list[str], env: dict, backend: str, source: dict | None) -> tuple[int, str, str]:
    try:
        context = claude_backend.private_environment(env, source=source) if backend == CLAUDE else nullcontext(env)
        with context as child:
            return run(argv, env=child, timeout=PROBE_TIMEOUT)
    except claude_backend.TempDirectoryError as exc:
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", str(exc)) from exc
    except FileNotFoundError:
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", f"{Path(argv[0]).name} cannot be started") from None
    except TimeoutError:
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", f"{Path(argv[0]).name} did not answer a status query") from None
    except Exception as exc:  # noqa: BLE001 - any other probe failure is the same refusal
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", f"{Path(argv[0]).name} status query failed ({type(exc).__name__})") from None


def _require_auth(wanted: str, found: str, backend: str) -> None:
    if found == "none":
        raise Unavailable("AUDIT_AUTH_UNAVAILABLE", f"{backend} is not logged in for the dispatcher's user")
    if wanted != "any" and found != wanted:
        raise Unavailable("AUDIT_AUTH_MODE_REFUSED", f"{backend} is authenticated by {found}, but this target allows "
                          f"only {wanted}; nothing is switched silently")


def prepare(options: dict, *, run=execute, which=shutil.which, source_env: dict | None = None) -> dict:
    """Preflight one CLI backend: executable, version, required flags, login. Starts no model. Unavailable on failure."""
    backend, auth = options["backend"], options.get("auth") or "subscription"
    model = options.get("model") or default_model(backend)
    name = "claude" if backend == CLAUDE else "codex"
    if backend == CLAUDE and not CLAUDE_MODEL.fullmatch(model):
        raise Unavailable("AUDIT_MODEL_UNRESOLVED", f"{model!r} is an alias, not a Claude model id; name the exact model "
                          "(for example claude-opus-5-5) so the audited model cannot change underneath an approval")
    found = which(name)
    if not found:
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", f"{name} is not installed for the dispatcher's user")
    executable = os.path.abspath(found)
    env = child_env(backend, auth, source=source_env)
    if backend == CLAUDE:
        try:  # the same resolution and identity every routed Claude step uses
            path = claude_backend.resolve(Path.cwd(), executable=executable, which=which)
            executable = str(path)
        except (OSError, ValueError):
            raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", "the Claude Code executable cannot be resolved") from None
    code, out, _ = _probe(run, [executable, "--version"], env, backend, source_env)
    match = VERSION.search(out) if code == 0 else None
    if not match:
        raise Unavailable("AUDIT_BACKEND_UNAVAILABLE", f"{name} --version failed")
    version = ".".join(match.groups())
    code, help_text, help_err = _probe(run, [executable, "--help"] if backend == CLAUDE else [executable, "exec", "--help"], env, backend, source_env)
    listed = help_text + help_err
    missing = [flag for flag in (CLAUDE_FLAGS if backend == CLAUDE else CODEX_FLAGS)
               if not re.search(r"(?<![\w-])" + re.escape(flag) + r"(?![\w-])", listed)]
    if code != 0 or missing:
        raise Unavailable("AUDIT_BACKEND_UNSUPPORTED", f"{name} {version} lacks {', '.join(missing) or 'a usable help output'}; "
                          "upgrade it")
    if backend == CLAUDE:
        minimum = _minimum_claude_version(model)
        if minimum and tuple(map(int, match.groups())) < minimum:
            raise Unavailable("AUDIT_BACKEND_UNSUPPORTED", f"Claude Code {version} is older than "
                              f"{'.'.join(map(str, minimum))}, which {model} needs")
        code, out, _ = _probe(run, [executable, "auth", "status", "--json"], env, backend, source_env)
        try:
            status = json.loads(out) if code == 0 else {}
        except ValueError:
            status = {}
        method = str(status.get("authMethod") or "")
        if status.get("loggedIn") is not True:
            mode = "none"
        elif status.get("apiProvider") == "firstParty" and method in CLAUDE_LOGINS:
            mode = "subscription"
        else:
            mode = "api-key"
        detail = method[:40] or "unknown"
    else:
        code, out, err = _probe(run, [executable, "login", "status"], env, backend, source_env)
        text = (out + err).strip()
        if code != 0 or "Not logged in" in text:
            mode = "none"
        elif "Logged in using ChatGPT" in text:
            mode = "subscription"
        elif "API key configured" in text:
            mode = "api-key"
        else:
            mode = "other"  # access token, workload identity, Bedrock: allowed only by auth "any"
        detail = {"subscription": "chatgpt", "api-key": "api_key"}.get(mode, mode)
    _require_auth(auth, mode, backend)
    return {"backend": backend, "model": model, "executable": executable, "version": version,
            "auth_mode": f"{mode} ({detail})", "auth": auth}


def claude_argv(session: dict, system: str, schema: dict) -> list[str]:
    """Print mode, exact model, no tool of any kind, nothing loaded from disk, nothing saved. The prompt is stdin."""
    return [session["executable"], "-p", "--model", session["model"], "--effort", "high", "--tools", "",
            "--system-prompt", system, "--json-schema", json.dumps(schema), "--output-format", "json",
            "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "",
            "--settings", json.dumps({"disableAllHooks": True})]


def codex_argv(session: dict, directory: str, schema_path: str, answer_path: str) -> list[str]:
    """Read-only sandbox, exact model, no user configuration, rules or session file. `-` reads the prompt from stdin."""
    return [session["executable"], "exec", "--json", "--color", "never", "--ephemeral", "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules", "--sandbox", "read-only", "--model", session["model"],
            "--config", 'model_reasoning_effort="high"', "--cd", directory, "--output-schema", schema_path,
            "--output-last-message", answer_path, "-"]


def _classify(text: str, status=None) -> str:
    if status == 429 or QUOTA.search(text):
        return "AUDIT_QUOTA_EXHAUSTED"
    if status in (401, 403) or AUTH.search(text):
        return "AUDIT_AUTH_FAILED"
    return "AUDIT_BACKEND_FAILED"


def _tokens(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def parse_claude(code: int, out: str, err: str, model: str) -> tuple[object, dict, dict]:
    """(candidate report, usage, facts) from `--output-format json`; Failed on anything but one clean answer."""
    try:
        parsed = json.loads(out.strip())
    except ValueError:
        raise Failed(_classify(err) if code else "AUDIT_OUTPUT_INVALID", f"claude exited {code} without a JSON result") from None
    result = parsed if isinstance(parsed, dict) else next(
        (item for item in reversed(parsed) if isinstance(item, dict) and item.get("type") == "result"), None) \
        if isinstance(parsed, list) else None
    if not isinstance(result, dict):
        raise Failed("AUDIT_OUTPUT_INVALID", "claude printed no result object")
    raw = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    usage = {"input_tokens": sum(_tokens(raw.get(k)) for k in ("input_tokens", "cache_creation_input_tokens",
                                                              "cache_read_input_tokens")),
             "output_tokens": _tokens(raw.get("output_tokens")), "observed": bool(raw)}
    if code != 0 or result.get("is_error") is not False or result.get("subtype") != "success":
        raise Failed(_classify(str(result.get("result") or "") + err, result.get("api_error_status")),
                     f"claude reported {str(result.get('subtype'))[:40]} (exit {code})", usage)
    if result.get("permission_denials"):
        raise Failed("AUDIT_TOOL_USE", "the auditor tried to use a tool; the audit is discarded", usage)
    reported = result.get("modelUsage")
    served = sorted(name for name in reported if isinstance(name, str)) if isinstance(reported, dict) else []
    dated = re.compile(re.escape(model) + r"(-\d{8})?")
    if not served or not all(dated.fullmatch(name) for name in served):  # every model of the run, exactly the requested id
        raise Failed("AUDIT_MODEL_MISMATCH", f"claude did not report a run on {model} alone; no other model is accepted", usage)
    if not isinstance(result.get("structured_output"), dict):
        raise Failed("AUDIT_OUTPUT_INVALID", "claude returned no structured output", usage)
    return result["structured_output"], usage, {"served_models": served[:5]}


def parse_codex(code: int, out: str, err: str, answer: str | None) -> tuple[object, dict, dict]:
    """(candidate report, usage, facts) from the `--json` event stream; Failed on an error event or any tool use."""
    usage = {"input_tokens": 0, "output_tokens": 0, "observed": False}
    last, failure, tools, completed = None, None, [], False
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if kind in ("item.started", "item.updated", "item.completed"):
            if item.get("type") == "error":
                failure = failure or str(item.get("message") or "")
            elif item.get("type") not in CODEX_PASSIVE_ITEMS:
                tools.append(str(item.get("type"))[:40])
            elif kind == "item.completed" and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last = item["text"]
        elif kind == "turn.completed":
            raw = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            # input_tokens already includes cached input; reasoning is part of output.
            usage = {"input_tokens": usage["input_tokens"] + _tokens(raw.get("input_tokens")),
                     "output_tokens": usage["output_tokens"] + _tokens(raw.get("output_tokens")), "observed": bool(raw)}
            completed = True
        elif kind == "turn.failed":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            failure = str(error.get("message") or "turn failed")
        elif kind == "error":
            failure = str(event.get("message") or "error")
    if tools:
        raise Failed("AUDIT_TOOL_USE", f"the auditor used a tool ({', '.join(sorted(set(tools)))}); the audit is discarded", usage)
    if failure is not None or code != 0:
        raise Failed(_classify((failure or "") + err), f"codex exec failed (exit {code})", usage)
    if not completed:
        raise Failed("AUDIT_OUTPUT_INVALID", "codex exec ended without a completed turn", usage)
    text = answer if isinstance(answer, str) and answer.strip() else last
    try:
        return json.loads(text), usage, {"served_models": []}
    except (TypeError, ValueError):
        raise Failed("AUDIT_OUTPUT_INVALID", "codex returned no JSON report", usage) from None


def run_audit(session: dict, system: str, prompt: str, schema: dict, *, timeout: float, run=execute,
              source_env: dict | None = None) -> tuple[object, dict, dict]:
    """One fresh, isolated auditor process. Returns (candidate report, usage, facts); the caller validates the report."""
    backend = session["backend"]
    with tempfile.TemporaryDirectory(prefix="pico-audit-") as directory:
        os.chmod(directory, 0o700)
        env = child_env(backend, session["auth"], home=directory, source=source_env)
        try:
            if backend == CLAUDE:
                with claude_backend.private_environment(env, source=source_env) as child:
                    code, out, err = run(claude_argv(session, system, schema), stdin=prompt, env=child,
                                         cwd=directory, timeout=timeout)
                return parse_claude(code, out, err, session["model"])
            schema_path, answer_path = os.path.join(directory, "schema.json"), os.path.join(directory, "answer.json")
            Path(schema_path).write_text(json.dumps(schema), encoding="utf-8")
            # Codex has no system-prompt flag: the unchanged audit instructions lead the one message.
            code, out, err = run(codex_argv(session, directory, schema_path, answer_path),
                                 stdin=system + "\n\n" + prompt, env=env, cwd=directory, timeout=timeout)
            try:
                answer = Path(answer_path).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                answer = None
            return parse_codex(code, out, err, answer)
        except TimeoutError:
            raise Failed("AUDIT_TIMEOUT", f"the auditor did not finish in {int(timeout)} s and was killed") from None
        except FileNotFoundError:
            raise Failed("AUDIT_BACKEND_FAILED", "the auditor executable disappeared") from None
        except Failed:
            raise
        except Exception as exc:  # noqa: BLE001 - an attempt was started: it must count as one, never loop
            raise Failed("AUDIT_BACKEND_FAILED", f"the auditor run failed ({type(exc).__name__})") from None
