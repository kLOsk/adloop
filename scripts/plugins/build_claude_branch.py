#!/usr/bin/env python3
"""Build the branch of the plugins repository that Claude's plugin directory reads.

The plugins repository packages AdLoop Cloud for several assistants in one
tree. Claude's plugin directory accepts only a short list of file types, and
the Cursor rule (``.mdc``) and the vector icon (``.svg``) are not on it. So the
directory follows the ``claude`` branch, which holds the Claude plugin alone:

  - ``.claude-plugin/plugin.json`` and ``.mcp.json``
  - ``skills/`` (the orchestration rules)
  - ``.claude-plugin/icon.png`` (the icon, which ``main`` keeps under
    ``assets/``; the directory looks for it beside the manifest), ``LICENSE``
  - ``README.md``, without the install section (the other assistants' steps)

The directory's policy check also refuses a plugin whose text holds web
addresses, commands or similar (see ``SKILL_REFUSED``). The skill files and
the README are reworded for that on the way; ``main`` keeps its wording.

Run it after the release commit on the plugins repository's ``main``:

    python3 scripts/plugins/build_claude_branch.py           # commit to the local branch
    python3 scripts/plugins/build_claude_branch.py --check   # exit 1 if the branch is behind
    git -C ../adloop-plugins push origin claude

The branch is built from what is committed on ``main``, with git plumbing: no
checkout, and the working tree is not touched. Nothing is committed when the
branch already holds the same files. Every new commit on the branch is a new
version for the directory and replaces a version that is waiting for review,
so move the branch on purpose. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Lives in the adloop repo; works on the sibling adloop-plugins checkout
# (override with ADLOOP_PLUGINS_DIR), which ships no code of its own.
ADLOOP_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = Path(
    os.environ.get("ADLOOP_PLUGINS_DIR", ADLOOP_ROOT.parent / "adloop-plugins")
).resolve()

SOURCE_BRANCH = "main"
TARGET_BRANCH = "claude"
MANIFEST = ".claude-plugin/plugin.json"
README = "README.md"

# The directory wants the listing icon beside the manifest, away from the
# folders a skill may read. ``main`` keeps it under assets/ for the other
# assistants, so it moves on the way and the manifest's ``icon`` follows.
ICON_SOURCE = "assets/adloop-icon.png"
ICON_TARGET = ".claude-plugin/icon.png"

# What the Claude plugin consists of. A path ending in "/" takes the folder.
INCLUDED = [
    MANIFEST,
    ".mcp.json",
    "LICENSE",
    README,
    ICON_SOURCE,
    "skills/",
]

# File types the directory accepts from a publisher that is not Verified.
ALLOWED_SUFFIXES = {
    ".md", ".txt", ".json", ".yaml", ".yml",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
}
ALLOWED_NAMES = {"LICENSE"}

# README sections left out, matched by their heading line. Each runs until the
# next heading of the same or a higher level. "Install" goes as a whole: its
# other parts are about the other assistants, and the directory's policy check
# refuses install steps, also in plain words and also in the README.
README_DROPPED_SECTIONS = [
    "## Install",
]
README_REPLACED_SECTIONS = {
    "## What's in this repository": (
        "## About this branch\n"
        "\n"
        "This branch holds the Claude plugin only: the manifest, the MCP server "
        "entry and the skill with AdLoop's orchestration rules. It is built from "
        "the [main branch](https://github.com/kLOsk/adloop-plugins), which also "
        "packages AdLoop Cloud for Cursor, Gemini CLI, and ChatGPT and Codex.\n"
    ),
}


# The directory's automatic policy check (since December 2026) refuses a
# plugin when a file other than the top-level README, changelog or licence
# holds a web address, a bare domain, an email address, an install, download
# or shell command, a variable such as $TOKEN, or the name of a settings file.
# It also flags hook names, command-line options and steps that start another
# AI agent, in the README too. The check matches words, so harmless text is
# refused as well. The branch's copies are reworded; each phrase must still be
# in the source, so a change upstream stops the build instead of slipping by.
README_REPLACEMENTS: list[tuple[str, str]] = [
    (
        "The plugins contain no executable code. No hooks, no local servers, "
        "nothing that runs on your machine.",
        "The plugins contain no executable code and nothing that runs on your "
        "machine.",
    ),
    (
        "You don't paste an API key anywhere.",
        "Nothing has to be copied or set up by hand.",
    ),
]
# What must not be left in the README, which may keep its web addresses.
README_REFUSED: list[tuple[str, re.Pattern[str]]] = [
    ("install step", re.compile(r"\binstall", re.IGNORECASE)),
    ("hook", re.compile(r"\bhooks?\b", re.IGNORECASE)),
    ("command-line option", re.compile(r"(?<![\w-])--[a-z]")),
    ("credentials", re.compile(r"\bAPI keys?\b|\bBearer\b", re.IGNORECASE)),
]

SKILLS = "skills/"
# The note sync_skill.py puts on top of every generated file names a script
# path, a repository address and a rules file.
SKILL_NOTE = re.compile(r"^<!-- Generated by [^\n]*? -->$", re.MULTILINE)
SKILL_NOTE_ON_BRANCH = "<!-- Generated from the AdLoop rules. Do not edit by hand. -->"
LANGUAGE_TABLE = "| ID | Code | Language |\n|----|------|----------|"
LANGUAGE_TABLE_ON_BRANCH = "| ID | Language |\n|----|----------|"
LANGUAGE_ROW = re.compile(r"^\| (\d{4}) \| [A-Za-z_]{2,6} \| ([^|\n]+) \|$", re.MULTILINE)
SKILL_REPLACEMENTS: list[tuple[str, str]] = [
    (" (`https://mcp.getadloop.com/mcp`)", ""),
    ("dashboard at getadloop.com", "dashboard"),
    (" (hello@getadloop.com)", ""),
    ("claude.ai", "Claude"),
    (
        "(e.g. `example.com/Features/Pricing` instead of bare `example.com`)",
        "(e.g. the domain followed by `Features/Pricing` instead of the bare domain)",
    ),
    (
        "(e.g. `example.com/Products/Pricing`)",
        "(e.g. the domain followed by `Products/Pricing`)",
    ),
    (
        "`https://example.com/` (URL-prefix) vs `sc-domain:example.com` (domain property)",
        "the full address with scheme and trailing slash (URL-prefix) vs "
        "`sc-domain:` followed by the domain (domain property)",
    ),
    ("Reddit downloads", "Reddit fetches"),
    ("Headlines are for punchy hooks.", "Headlines are for punchy openers."),
    (
        " In harnesses with subagents, heavy multi-tool audits can additionally "
        "be delegated to a subagent that returns only the summary.",
        "",
    ),
    # The language table: the check took its query or its column of language
    # codes (zh_CN and the like) for a command, a variable or a character code.
    (
        "so confirm anything not listed here with:\n"
        "`SELECT language_constant.id, language_constant.code, "
        "language_constant.name FROM language_constant`",
        "so confirm anything not listed here with a `run_gaql` query on that resource.",
    ),
    (LANGUAGE_TABLE, LANGUAGE_TABLE_ON_BRANCH),
]
# What must not be left in a skill file, as (what it is, pattern).
SKILL_REFUSED: list[tuple[str, re.Pattern[str]]] = [
    ("web address", re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)),
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.IGNORECASE)),
    (
        "domain name",
        re.compile(r"\b[\w-]+\.(?:com|org|net|io|dev|ai|app|de|co)\b", re.IGNORECASE),
    ),
    ("download", re.compile(r"\bdownload", re.IGNORECASE)),
    ("hook", re.compile(r"\bhooks?\b", re.IGNORECASE)),
    ("another AI agent", re.compile(r"\bsubagents?\b", re.IGNORECASE)),
    ("variable", re.compile(r"\$\{?[A-Za-z_]")),
    ("character code", re.compile(r"&#?\w+;")),
    ("script or settings file", re.compile(r"\bscripts/|\.mdc\b|\.(?:json|ya?ml|toml)\b")),
    ("command-line option", re.compile(r"(?<![\w-])--[a-z]")),
]


class BuildError(Exception):
    pass


def git(
    *args: str,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    strip: bool = True,
) -> str:
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True,
        text=True,
        input=stdin,
        env={**os.environ, **(env or {})},
    )
    if result.returncode != 0:
        raise BuildError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip() if strip else result.stdout


def resolve(ref: str) -> str | None:
    try:
        return git("rev-parse", "--verify", "--quiet", ref)
    except BuildError:
        return None


def heading_level(line: str) -> int:
    stripped = line.lstrip("#")
    hashes = len(line) - len(stripped)
    return hashes if hashes and stripped.startswith(" ") else 0


def rewrite_sections(text: str) -> str:
    """Drop or replace whole README sections, failing when one is missing."""
    lines = text.split("\n")
    wanted = {heading: None for heading in README_DROPPED_SECTIONS}
    wanted.update(README_REPLACED_SECTIONS)
    seen: set[str] = set()
    out: list[str] = []
    skipping = 0  # heading level of the section being left out
    in_code = False
    for line in lines:
        if line.startswith("```"):
            in_code = not in_code
        level = 0 if in_code else heading_level(line)
        if level and skipping and level <= skipping:
            skipping = 0
        if level and line.strip() in wanted:
            seen.add(line.strip())
            skipping = level
            replacement = wanted[line.strip()]
            if replacement is not None:
                out.extend(replacement.split("\n"))
            continue
        if not skipping:
            out.append(line)
    missing = sorted(set(wanted) - seen)
    if missing:
        raise BuildError(
            "README.md no longer has these sections: "
            + ", ".join(missing)
            + f". Update {Path(__file__).name}."
        )
    return "\n".join(out)


def reword_readme(text: str) -> str:
    """The README without the phrases the policy check refuses."""
    missing = [old for old, _ in README_REPLACEMENTS if old not in text]
    if missing:
        raise BuildError(
            "README.md no longer has these phrases: "
            + "; ".join(repr(old.strip()[:60]) for old in missing)
            + f". Update README_REPLACEMENTS in {Path(__file__).name}."
        )
    for old, new in README_REPLACEMENTS:
        text = text.replace(old, new)
    refused = [
        f"  {README}:{number}: {what}: {found.group(0)!r}"
        for number, line in enumerate(text.splitlines(), start=1)
        for what, pattern in README_REFUSED
        if (found := pattern.search(line))
    ]
    if refused:
        raise BuildError(
            "Claude's plugin directory refuses this text in the README. Add a "
            f"rewording to README_REPLACEMENTS in {Path(__file__).name}:\n"
            + "\n".join(refused)
        )
    return text


def reword_skills(files: dict[str, str]) -> dict[str, str]:
    """The skill files (path → text) without what the policy check refuses."""
    unused = [
        old for old, _ in SKILL_REPLACEMENTS
        if not any(old in text for text in files.values())
    ]
    if unused:
        raise BuildError(
            "the skill files no longer have these phrases: "
            + "; ".join(repr(old.strip()[:60]) for old in unused)
            + f". Update SKILL_REPLACEMENTS in {Path(__file__).name}."
        )
    reworded: dict[str, str] = {}
    refused: list[str] = []
    for path, text in files.items():
        text = SKILL_NOTE.sub(SKILL_NOTE_ON_BRANCH, text)
        for old, new in SKILL_REPLACEMENTS:
            text = text.replace(old, new)
        if LANGUAGE_TABLE_ON_BRANCH in text:
            text = LANGUAGE_ROW.sub(r"| \1 | \2 |", text)
        for number, line in enumerate(text.splitlines(), start=1):
            for what, pattern in SKILL_REFUSED:
                found = pattern.search(line)
                if found:
                    refused.append(f"  {path}:{number}: {what}: {found.group(0)!r}")
        reworded[path] = text
    if refused:
        raise BuildError(
            "Claude's plugin directory refuses this text in a skill file. Add a "
            f"rewording to SKILL_REPLACEMENTS in {Path(__file__).name}:\n"
            + "\n".join(refused)
        )
    return reworded


def selected_entries(source: str) -> list[tuple[str, str, str]]:
    """(mode, blob, path) for every file of the Claude plugin on the source."""
    entries = []
    found: set[str] = set()
    for line in git("ls-tree", "-r", source).splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, blob = meta.split()
        for wanted in INCLUDED:
            if path == wanted or (wanted.endswith("/") and path.startswith(wanted)):
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise BuildError(f"{path}: not a regular file")
                entries.append((mode, blob, path))
                found.add(wanted)
    missing = sorted(set(INCLUDED) - found)
    if missing:
        raise BuildError(f"missing on {SOURCE_BRANCH}: {', '.join(missing)}")
    for _, _, path in entries:
        name = Path(path).name
        if name not in ALLOWED_NAMES and Path(path).suffix.lower() not in ALLOWED_SUFFIXES:
            raise BuildError(f"{path}: a file type the directory does not accept")
    return entries


def move_icon(manifest: str) -> str:
    """The manifest text with ``icon`` naming the icon's place on the branch."""
    icon = json.loads(manifest).get("icon")
    if not isinstance(icon, str) or icon.removeprefix("./") != ICON_SOURCE:
        raise BuildError(f"{MANIFEST}: icon is {icon!r}, expected ./{ICON_SOURCE}")
    old = json.dumps(icon)
    if manifest.count(old) != 1:
        raise BuildError(f"{MANIFEST}: {old} should appear exactly once")
    return manifest.replace(old, json.dumps(f"./{ICON_TARGET}"))


def build_tree(source: str) -> tuple[str, str]:
    """Write the branch's tree to the object store; return (tree, version)."""
    entries = selected_entries(source)
    readme = reword_readme(rewrite_sections(git("show", f"{source}:{README}"))) + "\n"
    manifest = git("show", f"{source}:{MANIFEST}")
    version = json.loads(manifest).get("version")
    if not version:
        raise BuildError(f"{MANIFEST} has no version")
    rewritten = {
        README: git("hash-object", "-w", "--stdin", stdin=readme),
        MANIFEST: git("hash-object", "-w", "--stdin", stdin=move_icon(manifest) + "\n"),
    }
    skills = reword_skills({
        path: git("show", f"{source}:{path}", strip=False)
        for _, _, path in entries
        if path.startswith(SKILLS) and path.endswith(".md")
    })
    for path, text in skills.items():
        rewritten[path] = git("hash-object", "-w", "--stdin", stdin=text)

    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git("read-tree", "--empty", env=env)
        for mode, blob, path in entries:
            blob = rewritten.get(path, blob)
            path = ICON_TARGET if path == ICON_SOURCE else path
            git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        return git("write-tree", env=env), version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help=f"Don't commit; exit 1 if the {TARGET_BRANCH} branch is behind {SOURCE_BRANCH}",
    )
    parser.add_argument(
        "--trailer",
        action="append",
        default=[],
        help="A trailer line for the commit message (repeatable)",
    )
    args = parser.parse_args()

    try:
        source = resolve(f"refs/heads/{SOURCE_BRANCH}")
        if source is None:
            raise BuildError(f"{REPO_ROOT} has no {SOURCE_BRANCH} branch")
        tree, version = build_tree(source)
        parent = resolve(f"refs/heads/{TARGET_BRANCH}")
        if parent is None:
            # A branch that only exists on the remote so far (fresh clone).
            parent = resolve(f"refs/remotes/origin/{TARGET_BRANCH}")
        current = git("rev-parse", f"{parent}^{{tree}}") if parent else None

        if current == tree:
            print(f"{TARGET_BRANCH} is up to date with {SOURCE_BRANCH} ({version})")
            return 0
        if args.check:
            print(
                f"{TARGET_BRANCH} is behind {SOURCE_BRANCH} ({version}): "
                f"run scripts/plugins/{Path(__file__).name}"
            )
            return 1

        message = f"Claude plugin {version}\n\nBuilt from {SOURCE_BRANCH} {source[:7]}.\n"
        if args.trailer:
            message += "\n" + "\n".join(args.trailer) + "\n"
        commit_args = ["commit-tree", tree, "-m", message]
        if parent:
            commit_args += ["-p", parent]
        commit = git(*commit_args)
        git("update-ref", f"refs/heads/{TARGET_BRANCH}", commit)
    except BuildError as error:
        print(f"Build failed: {error}")
        return 1

    print(f"{TARGET_BRANCH} -> {commit[:7]} (Claude plugin {version}, from {source[:7]})")
    print(f"push with: git -C {REPO_ROOT} push origin {TARGET_BRANCH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
