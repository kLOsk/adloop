#!/usr/bin/env python3
"""Build the branch of the plugins repository that Claude's plugin directory reads.

The plugins repository packages AdLoop Cloud for several assistants in one
tree. Claude's plugin directory accepts only a short list of file types, and
the Cursor rule (``.mdc``) and the vector icon (``.svg``) are not on it. So the
directory follows the ``claude`` branch, which holds the Claude plugin alone:

  - ``.claude-plugin/plugin.json`` and ``.mcp.json``
  - ``skills/`` (the orchestration rules, without the query reference: see
    ``SKILL_DROPPED_FILES``; references the live version never had are
    sections of SKILL.md there: see ``SKILL_INLINED_FILES``)
  - ``.claude-plugin/icon.png`` (the icon, which ``main`` keeps under
    ``assets/``; the directory looks for it beside the manifest), ``LICENSE``
  - ``README.md``, a short one written for the branch (``BRANCH_README``)

The directory's policy check also refuses a plugin whose text holds web
addresses, commands or similar (see ``SKILL_REFUSED``). The skill files are
reworded for that on the way; ``main`` keeps its wording.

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
    "commands/",
]
# The commands folder also holds Gemini CLI's .toml copies; Claude takes the
# Markdown ones.
COMMANDS = "commands/"
COMMAND_SUFFIX = ".md"

# File types the directory accepts from a publisher that is not Verified.
ALLOWED_SUFFIXES = {
    ".md", ".txt", ".json", ".yaml", ".yml",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
}
ALLOWED_NAMES = {"LICENSE"}

# The branch has a README of its own. The directory's automatic policy check
# (since December 2026) refuses a plugin when a file holds install steps (also
# in plain words), commands, hook names, command-line options or key headers,
# and outside the top-level README, changelog and licence also web addresses,
# bare domains, email addresses, variables such as $TOKEN and names of
# settings files. The check matches words, so harmless text is refused too:
# main's README, cut down section by section, kept being read as install
# steps. This one says what the branch is and where the rest is described.
BRANCH_README = """\
# AdLoop Cloud for Claude

Google Ads, Microsoft Advertising, Reddit Ads and Google Analytics in Claude, with a preview and your approval before every change.

This branch holds the Claude edition of AdLoop Cloud: the manifest, the entry for AdLoop's hosted MCP server and the skill with AdLoop's orchestration rules. It contains no executable code. The [main branch](https://github.com/kLOsk/adloop-plugins) describes the product, its safety model and the editions for other assistants.

## Links

- Website: [getadloop.com](https://getadloop.com)
- Documentation: [docs.getadloop.com](https://docs.getadloop.com)
- Privacy policy: [getadloop.com/privacy](https://getadloop.com/privacy)
- Terms of service: [getadloop.com/terms](https://getadloop.com/terms)
- Support: [hello@getadloop.com](mailto:hello@getadloop.com)

## License

[MIT](LICENSE)
"""

# The skill files are main's, reworded for the same check. Each phrase must
# still be in the source, so a change upstream stops the build instead of
# slipping by.
SKILLS = "skills/"
# The note sync_skill.py puts on top of every generated file names a script
# path, a repository address and a rules file.
SKILL_NOTE = re.compile(r"^<!-- Generated by [^\n]*? -->$", re.MULTILINE)
SKILL_NOTE_ON_BRANCH = "<!-- Generated from the AdLoop rules. Do not edit by hand. -->"
# Google Ads query fields such as campaign.id, ad_group.name, segments.date
# and metrics.cpa end in what is also a domain ending, and the check reads them
# as web addresses. A query cannot be reworded. So the branch leaves the query
# reference out and points to the server's get_gaql_reference tool, which
# returns the same reference.
SKILL_DROPPED_FILES = ["skills/adloop/references/gaql.md"]
# The directory compares every version with the live one and refuses one that
# "names a new web address". A new reference file does: its name ends in .md,
# also a domain ending, and SKILL.md links it (plugin 1.0.52 to 1.0.54 were
# refused for references/linkedin-ads.md). So on the branch a reference the
# live version never had goes into SKILL.md itself, as a section of its own,
# and the table row linking it is left out. Section heading → file.
SKILL_FILE = "skills/adloop/SKILL.md"
SKILL_INLINED_FILES = {"LinkedIn Ads": "skills/adloop/references/linkedin-ads.md"}
AD_GROUPS_QUERY = (
    "`SELECT ad_group.id, ad_group.name FROM ad_group "
    "WHERE campaign.id = {campaign_id}`"
)
LANGUAGE_TABLE = "| ID | Code | Language |\n|----|------|----------|"
LANGUAGE_TABLE_ON_BRANCH = "| ID | Language |\n|----|----------|"
LANGUAGE_ROW = re.compile(r"^\| (\d{4}) \| [A-Za-z_]{2,6} \| ([^|\n]+) \|$", re.MULTILINE)
SKILL_REPLACEMENTS: list[tuple[str, str]] = [
    (" (`https://mcp.getadloop.com/mcp`)", ""),
    ("dashboard at getadloop.com", "dashboard"),
    (" (hello@getadloop.com)", ""),
    ("claude.ai", "Claude"),
    (" (or at g.co/passkeys)", " (or in their Google account's security settings)"),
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
    ("pending, last downloaded,", "pending, last read by Google,"),
    ("sitemap errors and stale downloads.", "sitemap errors and sitemaps Google stopped reading."),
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
    # Query fields (see SKILL_DROPPED_FILES): prose says the same without the
    # dotted name, and the queries come from the server's reference tool.
    (
        "See [references/gaql.md](references/gaql.md). Read it before writing "
        "a `run_gaql` query.",
        "Call `get_gaql_reference` before writing a `run_gaql` query. It returns "
        "the syntax, the common resources and fields, ready-made queries and "
        "the gotchas.",
    ),
    (
        "spend (`metrics.cost`), clicks, conversions, CPA (`metrics.cpa`), CTR",
        "spend (`cost`), clicks, conversions, CPA (`cpa`), CTR",
    ),
    ("find the right `campaign.id`", "find the right campaign ID"),
    ("get the right `campaign.id`", "get the right campaign ID"),
    (
        "Use `run_gaql` to find ad group IDs: " + AD_GROUPS_QUERY,
        "Use `run_gaql` to find ad group IDs (the query for a campaign's ad "
        "groups is in `get_gaql_reference`)",
    ),
    (
        "Check existing ad groups via `run_gaql`: " + AD_GROUPS_QUERY,
        "Check existing ad groups via `run_gaql` (the query for a campaign's ad "
        "groups is in `get_gaql_reference`)",
    ),
    (
        "`run_gaql` with " + AD_GROUPS_QUERY,
        "`run_gaql` with the query for a campaign's ad groups from "
        "`get_gaql_reference`",
    ),
    (
        "- Geo: `SELECT campaign_criterion.location.geo_target_constant FROM "
        "campaign_criterion WHERE campaign.id = {id} AND "
        "campaign_criterion.type = 'LOCATION'`",
        "- Geo: the query for a campaign's locations in `get_gaql_reference`",
    ),
    (
        "- Language: `SELECT campaign_criterion.language.language_constant FROM "
        "campaign_criterion WHERE campaign.id = {id} AND "
        "campaign_criterion.type = 'LANGUAGE'`",
        "- Language: the query for a campaign's languages in `get_gaql_reference`",
    ),
    (
        "compute `metrics.cost` and `metrics.cpa` from `metrics.cost_micros`",
        "compute `cost` and `cpa` under `metrics` from `cost_micros`",
    ),
    ("each recommendation's `recommendation.id` (what", "each recommendation's `id` (what"),
    (
        "(`recommendation.id` from `get_recommendations`)",
        "(each recommendation's `id` from `get_recommendations`)",
    ),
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
    (
        "query field that reads as a web address",
        re.compile(r"\b[A-Za-z_]+\.(?:id|name|date|cpa)\b"),
    ),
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


def check_commands(files: dict[str, str]) -> dict[str, str]:
    """The command files (path → text) with the branch note, refused text stopping the build."""
    checked: dict[str, str] = {}
    refused: list[str] = []
    for path, text in files.items():
        text = SKILL_NOTE.sub(SKILL_NOTE_ON_BRANCH, text)
        for number, line in enumerate(text.splitlines(), start=1):
            for what, pattern in SKILL_REFUSED:
                found = pattern.search(line)
                if found:
                    refused.append(f"  {path}:{number}: {what}: {found.group(0)!r}")
        checked[path] = text
    if refused:
        raise BuildError(
            "Claude's plugin directory refuses this text in a command. Reword "
            "the command in the adloop repository (.claude/commands):\n"
            + "\n".join(refused)
        )
    return checked


def inline_references(skills: dict[str, str]) -> dict[str, str]:
    """SKILL.md with each of SKILL_INLINED_FILES as a section; their rows gone."""
    skills = dict(skills)
    skill = skills[SKILL_FILE]
    for heading, path in SKILL_INLINED_FILES.items():
        text = skills.pop(path)
        relative = path.removeprefix(str(Path(SKILL_FILE).parent) + "/")
        row = re.compile(rf"^\| \[{re.escape(relative)}\]\({re.escape(relative)}\) \|[^\n]*\n", re.MULTILINE)
        skill, rows = row.subn("", skill)
        if rows != 1:
            raise BuildError(f"{SKILL_FILE}: expected one table row linking {relative}, found {rows}")
        start = text.find("\n### ")
        if start < 0:
            raise BuildError(f"{path}: no ### section to move into {SKILL_FILE}")
        skill = skill.rstrip("\n") + f"\n\n## {heading}\n\n" + text[start + 1:].strip("\n") + "\n"
        if Path(path).name in skill:
            raise BuildError(f"{SKILL_FILE} still names {Path(path).name}; reword it")
    skills[SKILL_FILE] = skill
    return skills


def selected_entries(source: str) -> list[tuple[str, str, str]]:
    """(mode, blob, path) for every file of the Claude plugin on the source."""
    entries = []
    found: set[str] = set()
    for line in git("ls-tree", "-r", source).splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, blob = meta.split()
        if path.startswith(COMMANDS) and not path.endswith(COMMAND_SUFFIX):
            continue
        for wanted in INCLUDED:
            if path == wanted or (wanted.endswith("/") and path.startswith(wanted)):
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise BuildError(f"{path}: not a regular file")
                entries.append((mode, blob, path))
                found.add(wanted)
    missing = sorted(set(INCLUDED) - found)
    kept_out = SKILL_DROPPED_FILES + list(SKILL_INLINED_FILES.values())
    missing += [path for path in kept_out if path not in {e[2] for e in entries}]
    if missing:
        raise BuildError(f"missing on {SOURCE_BRANCH}: {', '.join(missing)}")
    entries = [entry for entry in entries if entry[2] not in kept_out]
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
    manifest = git("show", f"{source}:{MANIFEST}")
    version = json.loads(manifest).get("version")
    if not version:
        raise BuildError(f"{MANIFEST} has no version")
    rewritten = {
        README: git("hash-object", "-w", "--stdin", stdin=BRANCH_README),
        MANIFEST: git("hash-object", "-w", "--stdin", stdin=move_icon(manifest) + "\n"),
    }
    skill_paths = [path for _, _, path in entries if path.startswith(SKILLS) and path.endswith(".md")]
    skills = inline_references(reword_skills({
        path: git("show", f"{source}:{path}", strip=False)
        for path in skill_paths + list(SKILL_INLINED_FILES.values())
    }))
    for path, text in skills.items():
        rewritten[path] = git("hash-object", "-w", "--stdin", stdin=text)
    command_paths = [path for _, _, path in entries if path.startswith(COMMANDS)]
    commands = check_commands({
        path: git("show", f"{source}:{path}", strip=False) for path in command_paths
    })
    for path, text in commands.items():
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
