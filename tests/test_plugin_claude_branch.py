"""Claude's plugin directory follows a branch of the plugins repository that
holds the Claude plugin alone (scripts/plugins/build_claude_branch.py).

The directory looks for the listing icon beside the manifest, while the
plugins repository keeps it under assets/ for the other assistants. So the
icon moves on the way, and the manifest has to name the place it moved to.
"""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "plugins" / "build_claude_branch.py"
)

MANIFEST = {
    "name": "adloop",
    "version": "9.9.9",
    "icon": "./assets/adloop-icon.png",
}
README = """# AdLoop Cloud

Intro.

## Install

### Claude

Claude steps.

### Cursor

Cursor steps.

### Gemini CLI

Gemini steps.

### ChatGPT and Codex

ChatGPT steps.

## What's in this repository

Everything.

## Licence

MIT.
"""


def run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def write(repo: Path, relative: str, content: str | bytes) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "plugins"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "main")
    run(repo, "config", "user.email", "test@example.com")
    run(repo, "config", "user.name", "Test")
    write(repo, ".claude-plugin/plugin.json", json.dumps(MANIFEST, indent=2) + "\n")
    write(repo, ".mcp.json", "{}\n")
    write(repo, "LICENSE", "MIT\n")
    write(repo, "README.md", README)
    write(repo, "assets/adloop-icon.png", b"\x89PNG icon")
    write(repo, "assets/adloop-icon.svg", "<svg/>")
    write(repo, "rules/adloop.mdc", "rule\n")
    write(repo, "skills/adloop/SKILL.md", "skill\n")
    return repo


@pytest.fixture
def build(repo, monkeypatch):
    monkeypatch.setenv("ADLOOP_PLUGINS_DIR", str(repo))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    monkeypatch.setattr("sys.argv", [SCRIPT.name])
    spec = importlib.util.spec_from_file_location("build_claude_branch", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def commit(repo: Path) -> None:
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "release")


def test_the_icon_sits_beside_the_manifest_and_the_manifest_names_it(repo, build):
    commit(repo)

    assert build.main() == 0

    files = run(repo, "ls-tree", "-r", "--name-only", "claude").splitlines()
    assert ".claude-plugin/icon.png" in files
    assert not [path for path in files if path.startswith("assets/")]
    manifest = json.loads(run(repo, "show", "claude:.claude-plugin/plugin.json"))
    assert manifest["icon"] == "./.claude-plugin/icon.png"
    assert manifest["version"] == "9.9.9"
    assert run(repo, "rev-parse", "claude:.claude-plugin/icon.png") == run(
        repo, "rev-parse", "main:assets/adloop-icon.png"
    )


def test_only_the_claude_plugin_is_on_the_branch(repo, build):
    commit(repo)

    assert build.main() == 0

    files = set(run(repo, "ls-tree", "-r", "--name-only", "claude").splitlines())
    assert files == {
        ".claude-plugin/icon.png",
        ".claude-plugin/plugin.json",
        ".mcp.json",
        "LICENSE",
        "README.md",
        "skills/adloop/SKILL.md",
    }
    readme = run(repo, "show", "claude:README.md")
    assert "Claude steps" in readme
    assert "Cursor steps" not in readme


def test_main_keeps_its_manifest_and_its_icon(repo, build):
    commit(repo)
    before = run(repo, "rev-parse", "main")

    assert build.main() == 0

    assert run(repo, "rev-parse", "main") == before
    assert run(repo, "status", "--porcelain") == ""
    assert json.loads((repo / ".claude-plugin/plugin.json").read_text())["icon"] == (
        "./assets/adloop-icon.png"
    )


def test_a_manifest_naming_another_icon_stops_the_build(repo, build, capsys):
    write(
        repo,
        ".claude-plugin/plugin.json",
        json.dumps({**MANIFEST, "icon": "./assets/other.png"}, indent=2) + "\n",
    )
    commit(repo)

    assert build.main() == 1

    assert "icon is './assets/other.png'" in capsys.readouterr().out
    assert run(repo, "branch", "--list", "claude") == ""


def test_a_second_run_changes_nothing(repo, build, capsys):
    commit(repo)
    assert build.main() == 0
    first = run(repo, "rev-parse", "claude")

    assert build.main() == 0

    assert run(repo, "rev-parse", "claude") == first
    assert "up to date" in capsys.readouterr().out
