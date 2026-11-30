"""Audit backends of the delivery autopilot: Anthropic API, Claude Code CLI, Codex CLI.

Deterministic and offline: the CLIs are scripted fakes (their argv, environment, stdin and working directory are
recorded), GitHub is the autopilot tests' fake. The one test that starts a real model is opt-in:

    PICO_AUDIT_SMOKE=claude-code python -m pytest -q tests/test_audit_backends.py -k smoke
    PICO_AUDIT_SMOKE=codex-cli PICO_AUDIT_SMOKE_MODEL=<model id> python -m pytest -q tests/test_audit_backends.py -k smoke
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit_backends as backends  # noqa: E402
from test_delivery_autopilot import HEAD, REPO, AutopilotBase, FakeModel, ap, disp, report  # noqa: E402

CLAUDE_HELP = " ".join(backends.CLAUDE_FLAGS)
CODEX_HELP = " ".join(backends.CODEX_FLAGS)
SECRETS = {"GH_TOKEN": "gh-secret", "GITHUB_TOKEN": "gh-secret-2", "GH_CONFIG_DIR": "/target-gh", "SSH_AUTH_SOCK": "/s",
           "GIT_DIR": "/repo/.git", "GIT_ASKPASS": "/askpass", "NPM_TOKEN": "npm", "ANTHROPIC_API_KEY": "sk-ant-paid",
           "ANTHROPIC_AUTH_TOKEN": "tok", "OPENAI_API_KEY": "sk-openai-paid", "CODEX_API_KEY": "sk-codex-paid",
           "AWS_SECRET_ACCESS_KEY": "aws", "PICO_DISPATCHER_CONFIG": "/d.json"}
BASE_ENV = {"PATH": "/usr/bin", "HOME": "/home/op", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HTTPS_PROXY": "http://proxy",
            "CLAUDE_CONFIG_DIR": "/home/op/.claude", **SECRETS}


class Cli:
    """A scripted `claude` or `codex`: answers the status probes and records every invocation."""

    def __init__(self, name, *, version="9.9.9", help_text=None, status=(0, "", ""), answer=None):
        self.name, self.version, self.status, self.answer, self.calls = name, version, status, answer, []
        self.help = help_text if help_text is not None else (CLAUDE_HELP if name == "claude" else CODEX_HELP)

    def __call__(self, argv, *, stdin="", env=None, cwd=None, timeout=0):
        files = sorted(os.listdir(cwd)) if cwd else None
        self.calls.append({"argv": argv, "stdin": stdin, "env": dict(env or {}), "cwd": cwd, "timeout": timeout, "files": files})
        rest = argv[1:]
        if rest == ["--version"]:
            return 0, f"{self.version} ({self.name})\n", ""
        if rest in (["--help"], ["exec", "--help"]):
            return 0, self.help, ""
        if rest in (["auth", "status", "--json"], ["login", "status"]):
            return self.status
        if callable(self.answer):
            return self.answer(argv, cwd)
        return self.answer

    def which(self, name):
        return f"/opt/bin/{name}" if name == self.name else None

    def runs(self):
        return [c for c in self.calls if c["cwd"]]


def claude_status(logged_in=True, method="claude.ai", provider="firstParty"):
    return 0, json.dumps({"loggedIn": logged_in, "authMethod": method, "apiProvider": provider}), ""


def claude_result(structured=None, *, model="claude-opus-5-5", **extra):
    result = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
              "usage": {"input_tokens": 10, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 90, "output_tokens": 40},
              "modelUsage": {model: {"inputTokens": 10}}, "structured_output": structured if structured is not None else report()}
    result.update(extra)
    return 0, json.dumps(result), ""


def codex_events(*events, answer=None, usage=True):
    lines = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}, *events]
    if answer is not None:
        lines.append({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": answer}})
    if usage:
        lines.append({"type": "turn.completed", "usage": {"input_tokens": 700, "cached_input_tokens": 100,
                                                         "output_tokens": 60, "reasoning_output_tokens": 20}})
    return "\n".join(json.dumps(line) for line in lines) + "\n"


def prepare(cli, backend, **options):
    with patch.object(backends.os.path, "abspath", side_effect=lambda p: p), \
            patch("claude_backend.resolve", side_effect=lambda cwd, executable=None, which=None: Path(executable)):
        return backends.prepare({"backend": backend, "model": options.pop("model", "claude-opus-5-5" if backend == backends.CLAUDE
                                                                          else "gpt-6.1-sol"), **options},
                                run=cli, which=cli.which, source_env=BASE_ENV)


def refused(test, code, call, *args, **kwargs):
    with test.assertRaises((backends.Unavailable, backends.Failed)) as raised:
        call(*args, **kwargs)
    test.assertEqual(raised.exception.code, code, raised.exception)
    return raised.exception


class PreflightTest(unittest.TestCase):
    def test_claude_code_uses_the_existing_login_and_reports_how_it_is_authenticated(self):
        cli = Cli("claude", version="2.1.332", status=claude_status())
        session = prepare(cli, backends.CLAUDE)
        self.assertEqual(session, {"backend": "claude-code", "model": "claude-opus-5-5", "executable": "/opt/bin/claude",
                                   "version": "2.1.332", "auth_mode": "subscription (claude.ai)", "auth": "subscription"})
        self.assertEqual([c["argv"][1:] for c in cli.calls], [["--version"], ["--help"], ["auth", "status", "--json"]])
        self.assertEqual(cli.runs(), [])  # preflight starts no model

    def test_unavailable_backends_fail_closed_before_anything_starts(self):
        refused(self, "AUDIT_BACKEND_UNAVAILABLE", prepare, Cli("codex"), backends.CLAUDE)  # claude not installed
        refused(self, "AUDIT_AUTH_UNAVAILABLE", prepare, Cli("claude", status=claude_status(False)), backends.CLAUDE)
        refused(self, "AUDIT_AUTH_UNAVAILABLE", prepare, Cli("claude", status=(1, "", "boom")), backends.CLAUDE)
        refused(self, "AUDIT_AUTH_UNAVAILABLE", prepare, Cli("codex", status=(1, "", "Not logged in")), backends.CODEX)
        refused(self, "AUDIT_BACKEND_UNSUPPORTED", prepare,
                Cli("claude", status=claude_status(), help_text=CLAUDE_HELP.replace("--json-schema", "")), backends.CLAUDE)
        error = refused(self, "AUDIT_BACKEND_UNSUPPORTED", prepare,
                        Cli("codex", status=(0, "", "Logged in using ChatGPT"), help_text=CODEX_HELP.replace("--sandbox", "")),
                        backends.CODEX)
        self.assertIn("--sandbox", error.detail)
        broken = Cli("claude", status=claude_status())
        broken.version = "not a version"
        refused(self, "AUDIT_BACKEND_UNAVAILABLE", prepare, broken, backends.CLAUDE)

        def hangs(argv, **kwargs):
            raise TimeoutError(argv[0])
        with patch.object(backends.os.path, "abspath", side_effect=lambda p: p), patch("claude_backend.resolve", return_value=Path("/c")):
            refused(self, "AUDIT_BACKEND_UNAVAILABLE", backends.prepare, {"backend": backends.CLAUDE, "model": "claude-opus-5-5"},
                    run=hangs, which=lambda name: "/c", source_env=BASE_ENV)

    def test_a_paid_api_login_is_never_used_unless_the_target_says_so(self):
        for status in (claude_status(method="api_key"), claude_status(provider="bedrock"), claude_status(method="apiKeyHelper")):
            refused(self, "AUDIT_AUTH_MODE_REFUSED", prepare, Cli("claude", status=status), backends.CLAUDE)
        for unknown in ("console", "third_party", "", None):  # only the known subscription logins count as one
            refused(self, "AUDIT_AUTH_MODE_REFUSED", prepare, Cli("claude", status=claude_status(method=unknown)), backends.CLAUDE)
        for alias in ("opus", "sonnet", "haiku", "5"):
            refused(self, "AUDIT_MODEL_UNRESOLVED", prepare, Cli("claude", status=claude_status()), backends.CLAUDE, model=alias)
        self.assertEqual(prepare(Cli("claude", status=claude_status(method="oauth_token")), backends.CLAUDE)["auth_mode"],
                         "subscription (oauth_token)")
        self.assertEqual(prepare(Cli("claude", status=claude_status(method="api_key")), backends.CLAUDE, auth="api-key")["auth_mode"],
                         "api-key (api_key)")
        refused(self, "AUDIT_AUTH_MODE_REFUSED", prepare, Cli("claude", status=claude_status()), backends.CLAUDE, auth="api-key")
        api = (0, "", "API key configured - sk-12345***abcde\nAuthentication is checked when you send a request.")
        refused(self, "AUDIT_AUTH_MODE_REFUSED", prepare, Cli("codex", status=api), backends.CODEX)
        refused(self, "AUDIT_AUTH_MODE_REFUSED", prepare, Cli("codex", status=(0, "", "Logged in using access token")), backends.CODEX)
        self.assertEqual(prepare(Cli("codex", status=api), backends.CODEX, auth="any")["auth_mode"], "api-key (api_key)")
        chatgpt = prepare(Cli("codex", status=(0, "", "Logged in using ChatGPT")), backends.CODEX)
        self.assertEqual((chatgpt["auth_mode"], chatgpt["model"]), ("subscription (chatgpt)", "gpt-6.1-sol"))

    def test_claude_code_older_than_the_models_minimum_is_refused(self):
        with patch.object(backends, "_minimum_claude_version", return_value=(2, 1, 280)):
            refused(self, "AUDIT_BACKEND_UNSUPPORTED", prepare, Cli("claude", version="2.1.279", status=claude_status()), backends.CLAUDE)
            self.assertEqual(prepare(Cli("claude", version="2.1.280", status=claude_status()), backends.CLAUDE)["version"], "2.1.280")

    def test_default_model_is_picos_high_profile_and_never_a_weaker_tier(self):
        with tempfile.TemporaryDirectory() as tmp, patch("model_profiles.default_config_path", return_value=Path(tmp) / "none.yaml"):
            self.assertEqual(backends.default_model(backends.CLAUDE), "claude-opus-5-5")
            self.assertEqual(backends.default_model(backends.CODEX), "gpt-6.1-sol")
            self.assertEqual(backends._minimum_claude_version("claude-opus-5-5"), (2, 1, 280))
        self.assertEqual(backends.default_model(backends.API), "claude-opus-5-5")
        with patch.object(backends, "_profiles", side_effect=RuntimeError("broken profile file")):
            refused(self, "AUDIT_MODEL_UNRESOLVED", backends.default_model, backends.CODEX)


class IsolationTest(unittest.TestCase):
    def test_auditor_environment_has_no_github_git_ssh_or_paid_api_credentials(self):
        for backend in (backends.CLAUDE, backends.CODEX):
            env = backends.child_env(backend, "subscription", home="/tmp/x", source=BASE_ENV)
            self.assertEqual(set(env) & set(SECRETS), set(), backend)
            self.assertEqual((env["PATH"], env["LC_ALL"], env["HTTPS_PROXY"]), ("/usr/bin", "C.UTF-8", "http://proxy"))
        claude = backends.child_env(backends.CLAUDE, "subscription", source=BASE_ENV)
        self.assertEqual((claude["HOME"], claude["CLAUDE_CONFIG_DIR"]), ("/home/op", "/home/op/.claude"))  # where the login is
        codex = backends.child_env(backends.CODEX, "subscription", home="/tmp/x", source=BASE_ENV)
        self.assertEqual((codex["HOME"], codex["CODEX_HOME"]), ("/tmp/x", "/home/op/.codex"))  # `~` is empty for the model
        self.assertNotIn("CLAUDE_CONFIG_DIR", codex)
        redirect = {"ANTHROPIC_BASE_URL": "https://gateway", "ANTHROPIC_CUSTOM_HEADERS": "x-api-key: k", "CLAUDE_CODE_USE_BEDROCK": "1",
                    "ANTHROPIC_FOUNDRY_API_KEY": "k", "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-4-1", "LC_GH_TOKEN": "t",
                    "CLAUDE_CODE_OAUTH_TOKEN": "login"}
        strict = backends.child_env(backends.CLAUDE, "subscription", source={**BASE_ENV, **redirect})
        self.assertEqual({k for k in strict if k.startswith(("ANTHROPIC_", "CLAUDE_", "LC_"))},
                         {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "LC_ALL"})  # the login, nothing that redirects it
        self.assertEqual(backends.child_env(backends.CLAUDE, "any", source={**BASE_ENV, **redirect})["ANTHROPIC_BASE_URL"], "https://gateway")
        no_home = backends.child_env(backends.CODEX, "subscription", home="/tmp/x", source={"PATH": "/usr/bin"})
        self.assertEqual(no_home["HOME"], "/tmp/x")
        paid = backends.child_env(backends.CLAUDE, "api-key", source=BASE_ENV)
        self.assertEqual(paid["ANTHROPIC_API_KEY"], "sk-ant-paid")  # only by the target's explicit choice
        self.assertNotIn("OPENAI_API_KEY", paid)
        self.assertNotIn("GH_TOKEN", paid)

    def test_claude_runs_without_any_tool_settings_file_session_or_fallback(self):
        session = {"executable": "/opt/bin/claude", "model": "claude-opus-5-5"}
        argv = backends.claude_argv(session, "SYSTEM", {"type": "object"})
        self.assertEqual(argv[:4], ["/opt/bin/claude", "-p", "--model", "claude-opus-5-5"])
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(argv[argv.index("--system-prompt") + 1], "SYSTEM")
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), {"type": "object"})
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, argv)
        for forbidden in ("--fallback-model", "--dangerously-skip-permissions", "--mcp-config", "--add-dir", "--bare",
                          "--allowedTools", "--continue", "--resume"):
            self.assertNotIn(forbidden, argv)

    def test_codex_runs_read_only_ephemeral_and_without_user_configuration(self):
        argv = backends.codex_argv({"executable": "/opt/bin/codex", "model": "gpt-6.1-sol"}, "/tmp/d", "/tmp/d/s.json", "/tmp/d/a.json")
        self.assertEqual(argv[:2], ["/opt/bin/codex", "exec"])
        self.assertEqual(argv[-1], "-")  # the prompt is stdin
        for flag, value in (("--sandbox", "read-only"), ("--model", "gpt-6.1-sol"), ("--cd", "/tmp/d"),
                            ("--output-schema", "/tmp/d/s.json"), ("--output-last-message", "/tmp/d/a.json")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        for flag in ("--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, argv)
        for forbidden in ("--trust", "--yolo", "--dangerously-bypass-approvals-and-sandbox", "workspace-write", "danger-full-access"):
            self.assertNotIn(forbidden, argv)

    def test_each_audit_runs_in_a_new_empty_directory_that_is_removed(self):
        session = {"backend": backends.CLAUDE, "model": "claude-opus-5-5", "executable": "/opt/bin/claude", "auth": "subscription"}
        cli = Cli("claude", answer=claude_result())
        first = backends.run_audit(session, "SYSTEM", "PROMPT", {"type": "object"}, timeout=5, run=cli, source_env=BASE_ENV)
        backends.run_audit(session, "SYSTEM", "PROMPT", {"type": "object"}, timeout=5, run=cli, source_env=BASE_ENV)
        one, two = cli.runs()
        self.assertEqual(first[0], report())
        self.assertEqual(first[1], {"input_tokens": 600, "output_tokens": 40, "observed": True})
        self.assertNotEqual(one["cwd"], two["cwd"])
        self.assertEqual((one["files"], one["stdin"], one["timeout"]), ([], "PROMPT", 5))
        self.assertFalse(os.path.exists(one["cwd"]) or os.path.exists(two["cwd"]))
        self.assertEqual(set(one["env"]) & set(SECRETS), set())
        codex_session = {"backend": backends.CODEX, "model": "gpt-6.1-sol", "executable": "/opt/bin/codex", "auth": "subscription"}

        def answer(argv, cwd):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps(report()))
            self.assertEqual(json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text()), {"type": "object"})
            return 0, codex_events(answer="ignored in favour of the output file"), ""
        codex = Cli("codex", answer=answer)
        got = backends.run_audit(codex_session, "SYSTEM", "PROMPT", {"type": "object"}, timeout=5, run=codex, source_env=BASE_ENV)
        run = codex.runs()[0]
        self.assertEqual((got[0], got[1]), (report(), {"input_tokens": 700, "output_tokens": 60, "observed": True}))
        self.assertEqual((run["stdin"], run["files"], run["env"]["HOME"]), ("SYSTEM\n\nPROMPT", ["schema.json"], run["cwd"]))
        self.assertFalse(os.path.exists(run["cwd"]))

    def test_a_hung_auditor_is_killed_with_its_children(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            backends.execute([sys.executable, "-c", "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
                              "'import time; time.sleep(60)']); time.sleep(60)"], timeout=1)
        self.assertLess(time.monotonic() - started, 20)
        with self.assertRaises(FileNotFoundError):
            backends.execute(["/nonexistent/auditor"])
        started = time.monotonic()
        with self.assertRaises(TimeoutError):  # a descendant that left the process group keeps the pipe open
            backends.execute([sys.executable, "-c", "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
                              "'import time; time.sleep(40)'], start_new_session=True); time.sleep(40)"], timeout=1)
        self.assertLess(time.monotonic() - started, 1 + backends.KILL_GRACE + 10)
        self.assertEqual(backends.execute([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok \\xff')"])[1], "ok \ufffd")
        session = {"backend": backends.CLAUDE, "model": "m", "executable": "/c", "auth": "subscription"}

        def hangs(argv, **kwargs):
            raise TimeoutError(argv[0])
        refused(self, "AUDIT_TIMEOUT", backends.run_audit, session, "S", "P", {}, timeout=7, run=hangs, source_env=BASE_ENV)

        def explodes(argv, **kwargs):
            raise RecursionError("anything unexpected")
        refused(self, "AUDIT_BACKEND_FAILED", backends.run_audit, session, "S", "P", {}, timeout=7, run=explodes, source_env=BASE_ENV)
        with patch.object(backends.os.path, "abspath", side_effect=lambda p: p), patch("claude_backend.resolve", return_value=Path("/c")):
            refused(self, "AUDIT_BACKEND_UNAVAILABLE", backends.prepare, {"backend": backends.CLAUDE, "model": "claude-opus-5-5"},
                    run=explodes, which=lambda name: "/c", source_env=BASE_ENV)


class OutputTest(unittest.TestCase):
    def claude(self, code_out_err, model="claude-opus-5-5"):
        return backends.parse_claude(*code_out_err, model)

    def test_claude_failures_are_classified_and_never_yield_a_report(self):
        refused(self, "AUDIT_QUOTA_EXHAUSTED", self.claude, claude_result(is_error=True, subtype="error_during_execution",
                                                                           result="Claude usage limit reached", api_error_status=429))
        refused(self, "AUDIT_AUTH_FAILED", self.claude, claude_result(is_error=True, result="x", api_error_status=401))
        refused(self, "AUDIT_BACKEND_FAILED", self.claude, claude_result(subtype="error_max_turns"))
        refused(self, "AUDIT_TOOL_USE", self.claude, claude_result(permission_denials=[{"tool_name": "Bash"}]))
        refused(self, "AUDIT_OUTPUT_INVALID", self.claude, claude_result(structured_output=None, result="free text"))
        refused(self, "AUDIT_OUTPUT_INVALID", self.claude, (0, "not json", ""))
        refused(self, "AUDIT_AUTH_FAILED", self.claude, (1, "", "Invalid API key · Please run /login"))
        refused(self, "AUDIT_BACKEND_FAILED", self.claude, (1, "", "segfault"))
        code, out, err = claude_result()
        refused(self, "AUDIT_BACKEND_FAILED", self.claude, (1, out, err))  # a result with a failing exit is not trusted
        failed = refused(self, "AUDIT_QUOTA_EXHAUSTED", self.claude, claude_result(is_error=True, result="rate limit"))
        self.assertEqual(failed.usage, {"input_tokens": 600, "output_tokens": 40, "observed": True})  # spent tokens are kept

    def test_claude_must_have_run_on_the_requested_model(self):
        refused(self, "AUDIT_MODEL_MISMATCH", self.claude, claude_result(model="claude-haiku-5-5"))
        refused(self, "AUDIT_MODEL_MISMATCH", self.claude, claude_result(modelUsage={}))
        refused(self, "AUDIT_MODEL_MISMATCH", self.claude, claude_result(modelUsage={"claude-opus-5-5": {}, "claude-haiku-5-5": {}}))
        refused(self, "AUDIT_MODEL_MISMATCH", self.claude, claude_result(modelUsage=["claude-opus-5-5"]))
        for requested, served in (("opus", "claude-opus-4-1"), ("claude-opus-5", "claude-opus-5-5"),
                                  ("claude-opus-5-5", "claude-opus-5-50"), ("5", "claude-haiku-5-5")):
            with self.subTest(requested=requested, served=served):  # never a substring or prefix match
                refused(self, "AUDIT_MODEL_MISMATCH", self.claude, claude_result(model=served), model=requested)
        candidate, _, facts = self.claude(claude_result(model="claude-opus-5-5-20261101"))  # the dated form of the same id
        self.assertEqual((candidate, facts["served_models"]), (report(), ["claude-opus-5-5-20261101"]))
        legacy = (0, json.dumps([{"type": "system"}, json.loads(claude_result()[1])]), "")
        self.assertEqual(self.claude(legacy)[0], report())

    def test_codex_tool_use_errors_and_incomplete_turns_are_refused(self):
        good = json.dumps(report())
        self.assertEqual(backends.parse_codex(0, codex_events(answer=good), "", None)[0], report())
        for item in ({"type": "command_execution", "command": "cat ~/.config/gh/hosts.yml", "status": "completed"},
                     {"type": "file_change", "changes": [], "status": "completed"},
                     {"type": "mcp_tool_call", "server": "s", "tool": "t"}, {"type": "web_search", "query": "q"},
                     {"type": "collab_tool_call", "tool": "spawn_agent"}, {"type": "something_new"}):
            for kind in ("item.started", "item.completed"):
                with self.subTest(item=item["type"], kind=kind):
                    failed = refused(self, "AUDIT_TOOL_USE", backends.parse_codex, 0,
                                     codex_events({"type": kind, "item": {"id": "x", **item}}, answer=good), "", good)
                    self.assertEqual(failed.usage["input_tokens"], 700)
        quota = codex_events({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}, usage=False)
        refused(self, "AUDIT_QUOTA_EXHAUSTED", backends.parse_codex, 1, quota, "", None)
        refused(self, "AUDIT_AUTH_FAILED", backends.parse_codex, 1, codex_events({"type": "error", "message": "401 Unauthorized"},
                                                                                    usage=False), "", None)
        refused(self, "AUDIT_BACKEND_FAILED", backends.parse_codex, 0,
                codex_events({"type": "item.completed", "item": {"id": "e", "type": "error", "message": "stream closed"}}, answer=good),
                "", good)
        refused(self, "AUDIT_BACKEND_FAILED", backends.parse_codex, 1, codex_events(answer=good), "", good)  # failing exit
        refused(self, "AUDIT_OUTPUT_INVALID", backends.parse_codex, 0, codex_events(answer=good, usage=False), "", good)
        refused(self, "AUDIT_OUTPUT_INVALID", backends.parse_codex, 0, codex_events(answer="I think it is fine."), "", None)
        refused(self, "AUDIT_OUTPUT_INVALID", backends.parse_codex, 0, "", "", None)
        reasoning = codex_events({"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "..."}}, answer=good)
        self.assertEqual(backends.parse_codex(0, reasoning, "", None)[1], {"input_tokens": 700, "output_tokens": 60, "observed": True})


class ConfigTest(unittest.TestCase):
    def validate(self, options, provider_env=None):
        return ap.validate_config({"Acme/Tool": options}, {REPO: "/t"}, {REPO}, True, provider_env)[REPO]

    def test_backend_and_model_are_configured_per_target(self):
        self.assertEqual(self.validate({"backend": "claude-code"}),
                         {"merge_method": "merge", "model": None, "max_diff_bytes": 150000, "backend": "claude-code",
                          "auth": "subscription"})
        codex = self.validate({"backend": "codex-cli", "model": "gpt-6.1-sol", "auth": "any", "merge_method": "squash"})
        self.assertEqual((codex["model"], codex["auth"], codex["merge_method"]), ("gpt-6.1-sol", "any", "squash"))
        self.assertEqual(self.validate({}, provider_env="/p.env")["backend"], "anthropic-api")  # unchanged default
        mixed = ap.validate_config({"Acme/Tool": {"backend": "claude-code"}, "acme/other": {}},
                                   {REPO: "/t", "acme/other": "/o"}, {REPO, "acme/other"}, True, "/p.env")
        self.assertEqual({k: v["backend"] for k, v in mixed.items()}, {REPO: "claude-code", "acme/other": "anthropic-api"})

    def test_provider_env_file_is_required_only_for_the_api_backend(self):
        for options in ({}, {"backend": "anthropic-api"}):
            with self.assertRaisesRegex(ValueError, "provider_env_file"):
                self.validate(options)
        self.validate({"backend": "claude-code"})
        self.validate({"backend": "codex-cli"})
        with self.assertRaisesRegex(ValueError, "provider_env_file"):
            ap.validate_config({"Acme/Tool": {"backend": "claude-code"}, "acme/other": {}},
                               {REPO: "/t", "acme/other": "/o"}, {REPO, "acme/other"}, True, None)

    def test_invalid_backend_settings_are_refused_at_startup(self):
        for options, message in (({"backend": "openai-api"}, "backend must be one of"), ({"backend": "claude"}, "backend must be"),
                                 ({"backend": "claude-code", "auth": "whatever"}, "auth must be one of"),
                                 ({"auth": "api-key"}, "auth applies to"),
                                 ({"backend": "codex-cli", "model": "openai-codex/gpt-6.1-sol"}, "model must be a model id"),
                                 ({"backend": "claude-code", "fallback_model": "sonnet"}, "accept only"),
                                 ({"backend": "claude-code", "model": "opus"}, "full model id"),
                                 ({"backend": "claude-code", "model": "sonnet"}, "full model id"),
                                 ({"backend": "claude-code", "model": None}, "model must be a model id")):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.validate(options, provider_env="/p.env")

    def test_dispatcher_configuration_loads_a_cli_backend_without_any_provider_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dispatcher.json"
            base = {"queue_repository": "acme/queue", "targets": {REPO: tmp}, "state_path": str(Path(tmp) / "s.sqlite3"),
                    "queue_token_file": str(Path(tmp) / "q"), "target_gh_config_dir": str(Path(tmp) / "t"),
                    "delivery_expected_checks": {REPO: ["test"]}}
            path.write_text(json.dumps({**base, "delivery_autopilot": {REPO: {"backend": "codex-cli", "model": "gpt-6.1-sol"}}}))
            cfg = disp.load_config(path)
            self.assertNotIn("provider_env_file", cfg)
            self.assertEqual(cfg["delivery_autopilot"][REPO]["backend"], "codex-cli")
            path.write_text(json.dumps({**base, "delivery_autopilot": {REPO: {}}}))
            with self.assertRaisesRegex(disp.DispatcherError, "provider_env_file"):
                disp.load_config(path)


class CliAuditTest(AutopilotBase):
    """The unchanged audit step on a CLI backend: same prompt, schema, pass rule, attempts and merge gates."""

    def setUp(self):
        super().setUp()
        self.cfg["delivery_autopilot"] = {REPO: {**ap.DEFAULTS, "backend": "claude-code", "model": None}}
        del self.cfg["provider_env_file"]  # no Anthropic API key exists on this host
        self.session = {"backend": "claude-code", "model": "claude-opus-5-5", "executable": "/opt/bin/claude", "version": "2.1.332",
                        "auth_mode": "subscription (claude.ai)", "auth": "subscription"}
        self.audits = []
        self.outcomes = [(report(), {"input_tokens": 600, "output_tokens": 40, "observed": True}, {})]
        self.prepare = patch.object(backends, "prepare", side_effect=lambda options: dict(self.session))
        self.prepare.start()
        self.addCleanup(self.prepare.stop)

        def run_audit(session, system, prompt, schema, *, timeout):
            self.audits.append({"session": session, "system": system, "prompt": prompt, "schema": schema, "timeout": timeout})
            outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        patcher = patch.object(backends, "run_audit", side_effect=run_audit)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = FakeModel()  # any request to the Anthropic API would raise: it has no answer queued

    def test_passing_cli_audit_merges_and_records_where_it_ran(self):
        self.assertEqual(self.step(self.api), "passed+merged")
        self.assertEqual(self.api.requests, [])
        audit = self.audits[0]
        self.assertEqual((audit["system"], audit["schema"], audit["timeout"]), (ap.SYSTEM_PROMPT, ap.REPORT_SCHEMA, ap.CLI_TIMEOUT_SECONDS))
        self.assertIn("Audit the pull request below against THE TASK", audit["prompt"])
        self.assertIn("Invalid input raises ValueError", audit["prompt"])
        rec = self.rec()
        self.assertEqual((rec["status"], rec["backend"], rec["model"], rec["auth_mode"], rec["backend_version"]),
                         ("merged", "claude-code", "claude-opus-5-5", "subscription (claude.ai)", "2.1.332"))
        self.assertEqual((rec["input_tokens"], rec["output_tokens"], rec["usage_observed"]), (600, 40, 1))
        self.assertIsInstance(rec["duration_ms"], int)
        self.assertEqual(len(self.github.merges()), 1)
        comment = self.github.comments[0]
        self.assertIn("backend `claude-code` (subscription (claude.ai))", comment)
        self.assertIn("tokens in/out 600/40", comment)

    def test_cli_verdict_goes_through_the_same_pass_rule(self):
        self.outcomes = [(report(verdict="fail"), {"input_tokens": 1, "output_tokens": 1, "observed": True}, {})]
        self.assertEqual(self.step(self.api), "failed")
        self.outcomes = [(report(findings=[{"severity": "high", "title": "t", "file": "f", "line": 1, "detail": "d"}]),
                          {"input_tokens": 1, "output_tokens": 1, "observed": True}, {})]
        self.db.execute("DELETE FROM delivery_audits")
        self.db.commit()
        self.assertEqual(self.step(self.api), "failed")
        self.assertEqual(self.github.merges(), [])

    def test_unavailable_backend_postpones_without_an_attempt_or_another_backend(self):
        self.cfg["provider_env_file"] = self.root / "provider-api.env"  # a paid key IS available; it must not be used
        self.prepare.stop()
        for code in ("AUDIT_BACKEND_UNAVAILABLE", "AUDIT_AUTH_UNAVAILABLE", "AUDIT_AUTH_MODE_REFUSED", "AUDIT_BACKEND_UNSUPPORTED",
                     "AUDIT_MODEL_UNRESOLVED"):
            with self.subTest(code=code), patch.object(backends, "prepare", side_effect=backends.Unavailable(code, "x")):
                self.assertIsNone(self.step(self.api))
                self.assertIsNone(self.rec())
        self.prepare.start()
        self.assertEqual((self.api.requests, self.audits, self.github.merges(), self.github.comments), ([], [], [], []))

    def test_timeout_quota_auth_and_malformed_output_fail_closed_within_the_attempt_limit(self):
        used = {"input_tokens": 50, "output_tokens": 5, "observed": True}
        self.outcomes = [backends.Failed("AUDIT_TIMEOUT", "killed"), backends.Failed("AUDIT_QUOTA_EXHAUSTED", "limit", used),
                         ({"verdict": "pass"}, {"input_tokens": 9, "output_tokens": 1, "observed": True}, {})]
        self.assertEqual(self.step(self.api), "retry")
        self.assertIn("AUDIT_TIMEOUT", self.rec()["reason"])
        self.assertEqual((self.rec()["usage_observed"], self.rec()["backend"]), (0, "claude-code"))
        self.clock += ap.BACKOFF_SECONDS + 1
        self.assertEqual(self.step(self.api), "retry")
        self.assertIn("AUDIT_QUOTA_EXHAUSTED", self.rec()["reason"])
        self.clock += ap.BACKOFF_SECONDS * 2 + 1
        self.assertEqual(self.step(self.api), "failed")  # a report that does not match the schema is the third attempt
        rec = self.rec()
        self.assertEqual((rec["status"], rec["attempts"], rec["verdict"]), ("failed", ap.MAX_ATTEMPTS, "error"))
        self.assertIn("AUDIT_OUTPUT_INVALID", rec["reason"])
        self.assertEqual((rec["input_tokens"], rec["output_tokens"], rec["usage_observed"]), (59, 6, 1))
        self.clock += 10_000
        self.assertIsNone(self.step(self.api))  # no fourth attempt, nothing merged, no other backend tried
        self.assertEqual((len(self.audits), self.github.merges(), self.api.requests), (3, [], []))

    def test_unexpected_auditor_exception_counts_as_an_attempt_and_backs_off(self):
        self.outcomes = [ValueError("undecodable output")]
        self.assertEqual(self.step(self.api), "retry")
        rec = self.rec()
        self.assertEqual((rec["attempts"], len(self.audits)), (1, 1))
        self.assertIn("AUDIT_BACKEND_FAILED: ValueError", rec["reason"])
        self.assertIsNone(self.step(self.api))  # backed off: the next poll does not start another audit
        self.assertEqual(len(self.audits), 1)

    def test_usage_the_backend_did_not_report_is_not_invented(self):
        self.cfg["delivery_autopilot"][REPO].update(backend="codex-cli")
        self.session.update(backend="codex-cli", model="gpt-6.1-sol", auth_mode="subscription (chatgpt)")
        self.outcomes = [(report(), {"input_tokens": 0, "output_tokens": 0, "observed": False}, {})]
        self.assertEqual(self.step(self.api), "passed+merged")
        rec = self.rec()
        self.assertEqual((rec["backend"], rec["model"], rec["usage_observed"], rec["input_tokens"]), ("codex-cli", "gpt-6.1-sol", 0, 0))
        self.assertIn("tokens not reported by the backend", self.github.comments[0])

    def test_precheck_failure_starts_no_auditor(self):
        self.github.files = [{"filename": ".github/workflows/ci.yml", "status": "modified"}]
        self.assertEqual(self.step(self.api), "failed")
        rec = self.rec()
        self.assertEqual((self.audits, rec["verdict"], rec["backend"], rec["duration_ms"]), ([], "blocked", None, None))


class ApiBackendTest(AutopilotBase):
    def test_the_anthropic_api_backend_still_audits_and_merges_and_now_records_its_provenance(self):
        model = FakeModel(report())
        self.assertEqual(self.step(model), "passed+merged")
        rec = self.rec()
        self.assertEqual((rec["backend"], rec["auth_mode"], rec["model"], rec["usage_observed"]),
                         ("anthropic-api", "api-key", "claude-opus-5-5", 1))
        self.assertEqual(len(model.requests), 1)
        self.assertIn("backend `anthropic-api` (api-key)", self.github.comments[0])

    def test_an_existing_audit_table_gains_the_provenance_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(Path(tmp) / "old.sqlite3")
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE delivery_audits (repository TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,
                issue INTEGER NOT NULL, execution_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                merge_attempts INTEGER NOT NULL DEFAULT 0, comment_attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL DEFAULT 0, verdict TEXT, risk TEXT, reason TEXT, report TEXT, model TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                comment_posted INTEGER NOT NULL DEFAULT 0, merged_sha TEXT, merged_at TEXT, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, PRIMARY KEY (repository, pr_number, head_sha))""")
            db.execute("INSERT INTO delivery_audits (repository, pr_number, head_sha, issue, execution_id, status, model, "
                       "input_tokens, created_at, updated_at) VALUES (?, 1, ?, 1, 'e', 'merged', 'claude-opus-5-5', 77, 'a', 'a')",
                       (REPO, HEAD))
            for _ in range(2):  # idempotent
                ap.initialize(db)
            old = ap.record(db, REPO, 1, HEAD)
            self.assertEqual((old["input_tokens"], old["backend"], old["usage_observed"], old["duration_ms"]), (77, None, None, None))
            self.assertIn("tokens in/out 77/0", ap.report_comment(old, True, [], None, None))  # an old row reads as before
            db.close()


@unittest.skipUnless(os.environ.get("PICO_AUDIT_SMOKE") in (backends.CLAUDE, backends.CODEX),
                     "opt-in: PICO_AUDIT_SMOKE=claude-code|codex-cli runs ONE real audit with the installed, logged-in CLI")
class RealBackendSmokeTest(unittest.TestCase):
    def test_smoke_real_backend_returns_a_schema_valid_report_in_isolation(self):
        import jsonschema
        backend = os.environ["PICO_AUDIT_SMOKE"]
        options = {"backend": backend, "auth": os.environ.get("PICO_AUDIT_SMOKE_AUTH", "subscription"),
                   "model": os.environ.get("PICO_AUDIT_SMOKE_MODEL") or None}
        session = backends.prepare(options)
        task = {"title": "Reject empty names", "objective": "greet() must reject an empty name.",
                "criteria": "- greet('') raises ValueError", "criteria_items": ["greet('') raises ValueError"]}
        diff = ("diff --git a/greet.py b/greet.py\n--- a/greet.py\n+++ b/greet.py\n@@ -1,2 +1,4 @@\n def greet(name):\n"
                "+    if not name:\n+        raise ValueError('name is required')\n     return f'Hello {name}'\n")
        prompt = ap.build_prompt(task, {"title": "Reject empty names", "body": "Refs #1"}, diff,
                                 "Commit " + "a" * 40 + ": every expected check passed (test).")
        # Only the kind of login is reported, as a fixed word; nothing derived from a credential is printed.
        login = "subscription" if session["auth_mode"].startswith("subscription") else "other"
        started = time.monotonic()
        candidate, usage, facts = backends.run_audit(session, ap.SYSTEM_PROMPT, prompt, ap.REPORT_SCHEMA, timeout=ap.CLI_TIMEOUT_SECONDS)
        jsonschema.validate(candidate, ap.REPORT_SCHEMA)
        self.assertEqual([c["criterion"] for c in candidate["acceptance_criteria_met"]], task["criteria_items"])
        print(json.dumps({"backend": backend, "model": session["model"], "version": session["version"],
                          "login": login, "served_models": facts["served_models"], "usage": usage,
                          "seconds": round(time.monotonic() - started, 1), "verdict": candidate["verdict"],
                          "passes_rule": ap.decide(candidate, task["criteria_items"])[0]}), file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
