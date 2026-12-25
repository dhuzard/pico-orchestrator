"""Non-inference probes for the opt-in subscription profile."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

import claude_backend
import routing_engine as engine

ROOT = Path(__file__).resolve().parents[1]
PIN_ENV = "PI_ORCHESTRATOR_AGY_IDENTITY"


def lead_model() -> str:
    return engine.load_policy_assets(ROOT).policy["trio"]["codex"]["model"]


def _probe(argv: list[str], *, claude: bool = False) -> str:
    # Do not let a target's CLI configuration or inherited API keys
    # participate in a subscription probe.
    keep = {"PATH", "HOME", "USER", "LANG", "TERM", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "XDG_STATE_HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
            "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    context = claude_backend.private_environment(env) if claude else nullcontext(env)
    with tempfile.TemporaryDirectory(prefix="pico-probe-") as cwd, context as child:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL, cwd=cwd, env=child, check=True)
    return result.stdout.strip()


def agy_identity() -> dict:
    executable = shutil.which("agy")
    if not executable or not Path(executable).is_absolute():
        raise FileNotFoundError("agy")
    path = Path(executable).resolve(strict=True)
    stat = path.stat()
    return {"backend_executable": str(path), "backend_device": stat.st_dev, "backend_inode": stat.st_ino,
            "backend_size": stat.st_size, "backend_mtime_ns": str(stat.st_mtime_ns)}


def agy_models(binary: str) -> set[str]:
    return {line.split()[0] for line in _probe([binary, "models"]).splitlines() if line.strip()}


def claude_subscription(binary: str) -> bool:
    status = json.loads(_probe([binary, "auth", "status", "--json"], claude=True))
    return (isinstance(status, dict) and status.get("loggedIn") is True
            and status.get("authMethod") == "claude.ai")


def launch_pin() -> str:
    identity = agy_identity()
    model = engine.load_policy_assets(ROOT).policy["trio"]["gemini"]["model"].split("/", 1)[1]
    if model not in agy_models(identity["backend_executable"]):
        raise ValueError(f"{model} missing from agy models")
    return json.dumps(identity)


if __name__ == "__main__":
    try:
        if engine.execution_profile() != "trio":
            raise ValueError("trio profile required")
        if sys.argv[1:] == ["lead"]:
            print(lead_model())
        elif sys.argv[1:] == ["pin"]:
            print(launch_pin())
        else:
            raise ValueError("expected lead or pin")
    except (OSError, ValueError, subprocess.SubprocessError, engine.RoutingAssetError) as exc:
        sys.exit(f"Trio preflight failed ({exc}). Check the profile and run agy models after signing in.")
