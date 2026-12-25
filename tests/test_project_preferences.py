"""Local profiles and read-only references, exercised with real Git checkouts."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import project_preferences as profiles  # noqa: E402


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def checkout(path, name):
    path.mkdir()
    git(path, "init", "-q")
    git(path, "remote", "add", "origin", f"git@github.com:example/{name}.git")
    commit(path)
    return path


def commit(path):
    git(path, "-c", "user.name=Pico", "-c", "user.email=pico@example.org",
        "commit", "-q", "--allow-empty", "-m", "fixture")
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user settings"))
    monkeypatch.delenv("PI_TARGET_REPOSITORY", raising=False)
    return checkout(tmp_path / "target", "app"), checkout(tmp_path / "linked repo", "notes")


def test_preferences_follow_worktrees_but_never_another_clone(project, tmp_path):
    target, other = project
    assert profiles.preferences(target) is None
    data = profiles.preferences(target, {"preset": "hunt", "team": "trio", "language": "Français",
                                        "delivery": "local", "link": [other],
                                        "save": [["next", "Compare the $1 and $2 columns"]]})
    assert "rival" in data["aim"] and "circular" in data["opus_focus"]
    assert data["links"] == [dict(repository="example/notes", path=str(other), commit=git(other, "rev-parse", "HEAD"))]
    assert profiles.preferences(other) is None
    assert profiles.preferences(checkout(tmp_path / "another", "app")) is None
    git(target, "worktree", "add", "-q", "--detach", str(tmp_path / "work"))
    assert profiles.preferences(tmp_path / "work") == data
    assert next(profiles.directory().glob("*.json")).stat().st_mode & 0o777 == 0o600
    for root in project:
        assert not git(root, "status", "--porcelain")
    assert profiles.preferences(target, {"link": [other]}) == data
    revision = commit(other)
    result = profiles.preferences(target, {"preset": "research", "neon_focus": "units", "forget": ["next"]})
    assert result["links"][0]["commit"] == revision and result["language"] == "Français"
    assert result["prompts"] == {} and result["neon_focus"] == "units" and "causal" in result["opus_focus"]
    assert profiles.preferences(target, {"reset": True}) is None
    assert profiles.preferences(target) is None


def test_recheck_links_and_target_before_use_and_allow_recovery(project):
    target, other = project
    profiles.preferences(target, {"link": [other]})
    git(other, "remote", "set-url", "origin", "git@github.com:example/different.git")
    with pytest.raises(ValueError, match="--unlink"):
        profiles.preferences(target)
    assert profiles.preferences(target, {"unlink": ["example/notes"]})["links"] == []
    git(target, "remote", "add", "second", "git@github.com:example/elsewhere.git")
    with pytest.raises(ValueError, match="AMBIGUOUS"):
        profiles.preferences(target)
    assert profiles.preferences(target, explicit="example/app")
    with pytest.raises(ValueError, match="identity changed"):
        profiles.preferences(target, explicit="example/elsewhere")
    assert profiles.preferences(target, {"reset": True}) is None


def test_fork_with_upstream_requires_a_verified_selection(project, monkeypatch):
    target, other = project
    git(other, "remote", "add", "upstream", "git@github.com:original/notes.git")
    with pytest.raises(ValueError, match="AMBIGUOUS"):
        profiles.preferences(target, {"link": [other]})
    with pytest.raises(ValueError, match="CONFLICT"):
        profiles.preferences(target, {"link": [f"unrelated/notes={other}"]})
    data = profiles.preferences(target, {"link": [f"example/notes={other}"]})
    assert data["links"][0]["repository"] == "example/notes"
    assert profiles.preferences(target) == data
    with monkeypatch.context() as mp:
        mp.setenv("GIT_DIR", str(other / ".git"))
        with pytest.raises(ValueError, match="GIT_DIR"):
            profiles.preferences(target)
    git(other, "remote", "remove", "origin")
    with pytest.raises(ValueError, match="--unlink"):
        profiles.preferences(target)


def test_bad_update_cannot_erase_or_extend_saved_preferences(project):
    target, other = project
    saved = profiles.preferences(target, {"delivery": "local"})
    for changes in ({"link": [target]}, {"delivery": "publish"}, {"instructions": "ghp_" + "x" * 25},
                    {"save": [["bad/name", "text"]]}, {"instructions": "line\ninjected"},
                    {"reset": True, "delivery": "draft"}):
        with pytest.raises(ValueError):
            profiles.preferences(target, changes)
        assert profiles.preferences(target) == saved
    assert not git(other, "status", "--porcelain")


def test_workspace_import_requires_target_and_retains_pinned_commits(project, tmp_path):
    target, other = project
    entries = [{"id": name, "path": folder.name, "repository": "example/" + name,
                "pinned_commit": git(folder, "rev-parse", "HEAD")} for name, folder in zip(("app", "notes"), project, strict=True)]
    manifest = tmp_path / "workspace.json"
    manifest.write_text(json.dumps({"schema_version": 1, "id": "test", "goal": "Check evidence", "max_parallel": 2,
                                    "repositories": entries,
                                    "tasks": [{"id": "test1", "repository": "app", "title": "Check candidates"}]}))
    profiles.preferences(target, {"workspace": manifest})
    commit(other)
    links = profiles.preferences(target)["links"]
    assert len(links) == 1 and links[0]["commit"] == entries[1]["pinned_commit"]
    with pytest.raises(ValueError, match="absent"):
        profiles.preferences(checkout(tmp_path / "different", "app"), {"workspace": manifest})


def test_launch_without_settings_is_compatible_and_does_not_create_files(project):
    target, _ = project
    command = [sys.executable, ROOT / "tools/project_preferences.py", target]
    assert subprocess.check_output([*command, "--launch"], text=True).strip() == "standard high"
    assert not profiles.directory().exists()
    subprocess.check_call([*command, "--preset", "hunt", "--trio", "--thinking", "medium", "--save", "check", "test"])
    assert subprocess.check_output([*command, "--launch"], text=True).strip() == "trio medium"
    env = dict(os.environ, PI_TARGET_REPOSITORY="example/other")
    bad = subprocess.run([*command, "--launch"], env=env, text=True, capture_output=True)
    assert bad.returncode and "CONFLICT" in bad.stderr


def test_old_profiles_allow_run_specific_focus_without_changing_user_choices(project):
    target, _ = project
    profiles.preferences(target, {"preset": "hunt", "neon_focus": "Check the denominators", "delivery": "draft"})
    path = next(profiles.directory().glob("*.json"))
    legacy = json.loads(path.read_text())
    legacy.pop("preset_selected")
    assert "guidance" not in legacy["settings"]
    path.write_text(json.dumps(legacy))
    before = path.read_bytes()
    data = profiles.preferences(target, include_styles=True)
    assert data["guidance"] == "auto" and data["preset_selected"] and data["preset"] == "hunt"
    assert data["delivery"] == "draft"
    assert data["styles"]["research"]["neon_focus"] == "Check the denominators"
    assert data["styles"]["research"]["opus_focus"] != data["opus_focus"]
    assert path.read_bytes() == before


def test_guidance_is_project_local_and_feedback_is_explicit(project):
    target, other = project
    tool = [sys.executable, ROOT / "tools/project_preferences.py", target]
    (target / "clues").mkdir()
    result = subprocess.check_output([sys.executable, ROOT / "tools/init_project.py", target], text=True)
    assert "Suggested mode · Hunt" in result
    assert profiles.preferences(target) is None
    data = profiles.preferences(target, {"team": "trio"})
    assert not data["preset_selected"]
    assert profiles.recommendation(target, "orchestrate", "Continue", data)["preset"] == "hunt"

    def suggest(command="input"):
        return json.loads(subprocess.check_output([*tool, "--advise", command],
                          input="Solve the next puzzle about EXAMPLE_PRIVATE_DATA", text=True))["advice"]

    assert suggest()["preset"] == "hunt"
    subprocess.check_call([*tool, "--prefer", "hunt", "research"])
    assert suggest()["preset"] == "research" and suggest()["detected"] == "hunt"
    assert suggest("audit")["preset"] == "audit"
    assert "EXAMPLE_PRIVATE_DATA" not in next(profiles.directory().glob("*.json")).read_text()
    assert profiles.preferences(other) is None
    assert profiles.preferences(target)["team"] == "trio"
    subprocess.check_call([*tool, "--clear-feedback"])
    assert suggest()["preset"] == "hunt"
    subprocess.check_call([*tool, "--guidance", "off"])
    assert suggest()["preset"] is None and suggest()["question"] is None
    assert profiles.preferences(target)["feedback"] == {}
    # Pre-guidance launchers check this dictionary for an exact match.
    stored = json.loads(next(profiles.directory().glob("*.json")).read_text())
    assert set(stored["settings"]) == {"preset", "delivery", "thinking", "language", "instructions",
                                      "opus_focus", "neon_focus", "team"}
