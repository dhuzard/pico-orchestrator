"""Keep the test suite out of the real user state.

PICO tools fall back to `~/.local/state/pi-coding-orchestrator` and `~/.config/pi-coding-orchestrator` when no
state or configuration directory is named. A test that forgets to name one would write execution records into
the operator's real registry, where an unreadable record holds the global launch slot of every dispatcher that
shares it (observed in the 2026-11-30 live pilot). Every test session therefore gets throwaway directories; a
test that needs a specific location still sets its own.
"""
import os
import shutil
import tempfile

_ROOT = tempfile.mkdtemp(prefix="pico-test-state-")
# The per-user fallbacks are redirected. PI_ORCHESTRATOR_STATE_DIR itself stays unset, so tests of the unset
# default (provenance next to the installation) keep their meaning.
ISOLATED = {"XDG_STATE_HOME": os.path.join(_ROOT, "xdg-state"), "XDG_CONFIG_HOME": os.path.join(_ROOT, "xdg-config")}
for _name, _value in ISOLATED.items():
    os.environ[_name] = _value
for _name in ("PI_ORCHESTRATOR_STATE_DIR", "PICO_DISPATCHER_CONFIG", "PICO_AGGREGATE_BUDGET_LEDGER", "PICO_PROFILE", "PI_ORCHESTRATOR_AGY_IDENTITY", "PICO_PROVIDER_BUDGET_CONFIG"):
    os.environ.pop(_name, None)  # an operator's live dispatcher or budget is never a test input


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_ROOT, ignore_errors=True)
