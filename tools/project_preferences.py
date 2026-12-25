"""Personal Pico defaults for one local Git repository and its linked worktrees."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import mode_advice
import session_scope

# The lead does the expensive work. The peers only assess evidence in the frozen packet.
PRESETS = {
    "coding": ("Keep requested changes focused and demonstrate them with tests.", "", ""),
    "hunt": ("Reproduce each clue from primary sources. Test rival explanations and negative controls. "
             "Keep a ledger of evidence, rejected leads and the next discriminating test.",
             "Challenge coincidences, flexible choices and circular reasoning. Propose a falsifying test.",
             "Cross-check sources, measurements and transformations. Flag missing evidence and inconsistent clues."),
    "research": ("Separate observations, assumptions and interpretations. Record sources, uncertainty and reproducible steps.",
                 "Challenge causal claims, confounding and alternative explanations.",
                 "Check provenance, units, sample counts and reproducibility."),
    "audit": ("Rank reproducible findings by impact and show a minimal verification for each.",
              "Look for failure paths, state transitions and unintended authority.",
              "Check integration boundaries, compatibility and missing regression cases."),
}
GUIDANCE = ("auto", "ask", "suggest", "off")
CHOICES = {"preset": tuple(PRESETS), "delivery": ("policy", "draft", "local"),
           "thinking": ("high", "medium", "low", "xhigh")}
LENGTHS = {"language": 48, "instructions": 1200, "opus_focus": 400, "neon_focus": 400}
DEFAULTS = {**{k: v[0] for k, v in CHOICES.items()}, **dict.fromkeys(LENGTHS, ""), "team": "standard"}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}")


def directory() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    if not base.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute")
    return base / "pi-coding-orchestrator" / "projects"


def text(value: str, limit: int) -> str:
    import provenance
    if not isinstance(value, str) or len(value) > limit or any(not c.isprintable() for c in value):
        raise ValueError(f"Use one line of at most {limit} printable characters")
    if provenance._contains_secret_like_content(value):
        raise ValueError("Remove possible credentials from preferences")
    return value.strip()


def reference(path: Path, repository: str | None = None, pin: str | None = None) -> dict:
    import github_integration as gh
    root = path.expanduser().resolve(strict=True)
    identity = gh.resolve_target(root, repository)
    common = session_scope.common_dir(root)
    if not common or Path(gh._git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Link the top-level checkout directory")
    result = {"repository": identity, "path": str(root), "common": str(common), "pin": pin,
              "explicit": repository is not None}
    if text(str(root), 4096) != str(root):
        raise ValueError("Unsupported checkout path")
    return result


def import_links(manifest: Path, target: str, common: Path) -> list:
    import workspace_plan
    try:
        plan = workspace_plan.plan(manifest.expanduser(), access_check=None)
    except workspace_plan.WorkspaceError as exc:
        raise ValueError(str(exc)) from exc
    entries = plan["repositories"]
    for entry in entries:
        if entry["blocker_code"]:
            raise ValueError(f"{entry['id']} {entry['blocker_code']}")
    if not any(r["git_common_dir"] == str(common) and r["repository"].casefold() == target.casefold()
               for r in entries):
        raise ValueError("Target checkout is absent from the workspace")
    return [reference(Path(r["resolved_path"]), r["repository"], r["pinned_commit"]) for r in entries
            if r["git_common_dir"] != str(common)]


def working_style(preset: str, options: dict) -> dict:
    aim, opus, neon = PRESETS[preset]
    return {"preset": preset, "aim": aim, "opus_focus": options["opus_focus"] or opus,
            "neon_focus": options["neon_focus"] or neon}


def effective(config: dict, common: Path, *, include_styles: bool = False) -> dict:
    import github_integration as gh
    options = config["settings"]
    # Older pinned launchers require an exact set of keys under settings.
    guidance = config.get("guidance", "auto")
    if guidance not in GUIDANCE or not isinstance(config.get("preset_selected", True), bool):
        raise ValueError("Invalid project mode guidance")
    feedback = config.get("feedback", {})
    if not isinstance(feedback, dict) or any(k not in PRESETS or v not in PRESETS for k, v in feedback.items()):
        raise ValueError("Invalid mode feedback")
    if set(options) != set(DEFAULTS) or options["team"] not in ("standard", "trio"):
        raise ValueError("Invalid project settings")
    for key, choices in CHOICES.items():
        if options[key] not in choices:
            raise ValueError(f"Invalid {key}")
    for key, limit in LENGTHS.items():
        options[key] = text(options[key], limit)
    for name, objective in config["prompts"].items():
        if not NAME.fullmatch(name) or not text(objective, 1200):
            raise ValueError("Use a short prompt name with letters, digits, hyphens or underscores and a nonempty objective")
    links = []
    seen = {config["repository"].casefold()}
    for item in config["links"]:
        repo, path, pin = item["repository"], Path(item["path"]), item["pin"]
        if repo.casefold() in seen or item["common"] == str(common):
            raise ValueError(f"Duplicate repository {repo}")
        seen.add(repo.casefold())
        try:
            if reference(path, repo if item["explicit"] else None, pin) != item:
                raise ValueError("Checkout changed")
            if pin and not re.fullmatch("[0-9a-f]{40}", pin):
                raise ValueError("Invalid workspace pin")
            commit = gh._git(path, "rev-parse", "--verify", (pin or "HEAD") + "^{commit}")
        except (ValueError, OSError, gh.IntegrationError) as exc:
            raise ValueError(f"Check linked checkout {repo} or remove it with --unlink {repo}") from exc
        links.append({"repository": repo, "path": str(path), "commit": commit})
    result = {**options, **working_style(options["preset"], options), "repository": config["repository"],
              "links": links, "prompts": config["prompts"], "feedback": feedback, "guidance": guidance,
              "preset_selected": config.get("preset_selected", True)}
    if include_styles:
        result["styles"] = {name: working_style(name, options) for name in PRESETS}
    return result


def save(path: Path, config: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
        temp = Path(f.name)
        try:
            json.dump(config, f, ensure_ascii=False, indent=2)
            f.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def preferences(target: Path, changes: dict | None = None, explicit: str | None = None,
                *, include_styles: bool = False) -> dict | None:
    if not changes and not directory().exists():
        return None
    common = session_scope.common_dir(target)
    if not common:
        if changes:
            raise ValueError("Select an existing Git checkout")
        return None
    path = directory() / (hashlib.sha256(os.fsencode(common)).hexdigest() + ".json")
    if changes and changes.get("reset"):
        if len(changes) != 1:
            raise ValueError("Use --reset by itself")
        path.unlink(missing_ok=True)
        return None
    if not changes and not path.exists():
        return None

    import github_integration as gh
    if any(os.environ.get(key) for key in session_scope.REPOSITORY_ENV):
        raise ValueError("Clear Git checkout overrides such as GIT_DIR before loading project settings")
    try:
        identity = gh.resolve_target(target, explicit or os.environ.get("PI_TARGET_REPOSITORY") or None)
        config = (json.loads(path.read_text(encoding="utf-8")) if path.exists() else
                  {"repository": identity, "settings": DEFAULTS.copy(), "links": [], "prompts": {},
                   "preset_selected": False})
        if config["repository"].casefold() != identity.casefold():
            raise ValueError("Target identity changed. Use --reset to remove the previous checkout's settings")
        if changes:
            config["settings"].update({k: v for k, v in changes.items() if k in DEFAULTS})
            if "guidance" in changes:
                config["guidance"] = changes["guidance"]
            if "preset" in changes:
                config["preset_selected"] = True
            if changes.get("clear_feedback"):
                config.pop("feedback", None)
            if "prefer" in changes:
                detected, preferred = changes["prefer"]
                config.setdefault("feedback", {})[detected] = preferred
            if "workspace" in changes:
                config["links"] = import_links(changes["workspace"], identity, common)
            if changes.get("clear_links"):
                config["links"] = []
            for repo in changes.get("unlink", []):
                config["links"] = [r for r in config["links"] if r["repository"].casefold() != repo.casefold()]
            for item in changes.get("link", []):
                selected = re.fullmatch(r"([\w.-]+/[\w.-]+)=(.+)", str(item))
                link = reference(Path(selected[2]), selected[1]) if selected else reference(Path(item))
                if link not in config["links"]:
                    config["links"].append(link)
            for name in changes.get("forget", []):
                config["prompts"].pop(name, None)
            for name, objective in changes.get("save", []):
                config["prompts"][name] = text(objective, 1200)
        result = effective(config, common, include_styles=include_styles)
        if changes:
            save(path, config)
        return result
    except gh.IntegrationError as exc:
        raise ValueError(str(exc)) from exc
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid preferences. Use pico configure <target> --reset to clear them") from exc


def recommendation(target: Path, command: str, objective: str, data: dict | None) -> dict:
    saved = data["preset"] if data and data["preset_selected"] else None
    if data and data["guidance"] == "off":
        return {"preset": None, "source": "none", "reason": "Mode guidance is off.", "question": None}
    advice = mode_advice.advise(target, command, objective, saved)
    detected = advice["preset"]
    if data and advice["source"] == "prompt" and detected in data["feedback"]:
        advice.update(detected=detected, preset=data["feedback"][detected],
                      reason=f"You set a preference for {detected} requests in this checkout.")
    return advice


def summary(data: dict | None) -> str:
    if not data:
        return "No saved settings. Use /pico in Pi or pico configure <target> --help."
    lines = [f"{data['repository']} · {data['preset']} · {data['team']} · delivery {data['delivery']}",
             f"Lead thinking in trio · {data['thinking']} · guidance {data['guidance']}", data["aim"]]
    lines += [f"When a prompt suggests {k}, prefer {v}" for k, v in data["feedback"].items()]
    lines += [f"{k.replace('_', ' ')} · {data[k]}" for k in LENGTHS if data[k]]
    lines += [f"Read only · {r['repository']} @ {r['commit'][:12]} · {r['path']}" for r in data["links"]]
    lines += [f"/pico {name} · {value}" for name, value in data["prompts"].items()]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, argument_default=argparse.SUPPRESS)
    parser.add_argument("target", nargs="?", type=Path, default=Path("."))
    parser.add_argument("--repo", help="Select owner/repository when there are multiple GitHub remotes")
    for key, choices in CHOICES.items():
        parser.add_argument("--" + key, choices=choices)
    for key in LENGTHS:
        parser.add_argument("--" + key.replace("_", "-"), help="Pass an empty string to restore the preset default")
    team = parser.add_mutually_exclusive_group()
    for name in ("trio", "standard"):
        team.add_argument("--" + name, dest="team", action="store_const", const=name)
    parser.add_argument("--link", action="append", metavar="[OWNER/REPO=]PATH",
                        help="Add a read-only reference checkout at its current HEAD")
    parser.add_argument("--workspace", type=Path, help="Replace links with the other pinned repositories in this manifest")
    parser.add_argument("--unlink", action="append", metavar="OWNER/REPO")
    parser.add_argument("--clear-links", action="store_true")
    parser.add_argument("--save", nargs=2, action="append", metavar=("NAME", "OBJECTIVE"))
    parser.add_argument("--forget", action="append", metavar="NAME")
    parser.add_argument("--guidance", choices=GUIDANCE, help="Control mode suggestions and questions in Pi")
    parser.add_argument("--prefer", nargs=2, choices=PRESETS, metavar=("DETECTED", "PREFERRED"),
                        help="Remember a mode correction for prompts in this checkout")
    parser.add_argument("--clear-feedback", action="store_true", help="Forget mode corrections for this checkout")
    parser.add_argument("--suggest", action="store_true", help="Suggest a mode for this project or for a prompt on stdin")
    parser.add_argument("--advise", help=argparse.SUPPRESS)
    parser.add_argument("--reset", action="store_true", help="Clear local preferences for this checkout")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--launch", action="store_true", help=argparse.SUPPRESS)
    args = vars(parser.parse_args())
    target, explicit = args.pop("target"), args.pop("repo", None)
    as_json, launch = args.pop("json", False), args.pop("launch", False)
    command, suggest = args.pop("advise", None), args.pop("suggest", False)
    if command or suggest:
        if args or launch:
            parser.error("Ask for a recommendation separately from changing settings")
        objective = "" if sys.stdin.isatty() else sys.stdin.read(8192)
        command = command or ("input" if objective.strip() else "initialize")
    try:
        data = preferences(target, args, explicit, include_styles=bool(command))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    if command:
        advice = recommendation(target, command, objective, data)
        if suggest:
            if as_json:
                print(json.dumps(advice))
            else:
                print(f"{advice['preset'] or 'Undecided'} · {advice['reason']}")
                if advice["question"]:
                    print(advice["question"])
        else:
            styles = data.pop("styles") if data else {k: working_style(k, DEFAULTS) for k in PRESETS}
            print(json.dumps({"advice": advice, "preferences": data, "styles": styles}))
    elif launch:
        options = data or DEFAULTS
        print(options["team"], options["thinking"])
    elif as_json:
        print(json.dumps(data))
    else:
        print(summary(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
