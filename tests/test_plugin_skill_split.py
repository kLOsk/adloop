"""The plugin skill is generated from the rules and split into SKILL.md plus
one reference file per area (scripts/plugins/sync_skill.py).

SKILL.md is loaded whole every time the skill triggers, and some clients
refuse a skill file above 100 KB, so the tool tables and patterns move out.
What must never move out is what applies to every change: the write
workflow and the safety rules. And no rule may get lost on the way.
"""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "plugins" / "sync_skill.py"


@pytest.fixture(scope="module")
def sync():
    spec = importlib.util.spec_from_file_location("sync_skill", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def body(sync):
    source = sync.read_source(str(sync.LOCAL_SOURCE))
    return sync.to_cloud(sync.strip_frontmatter(source)).rstrip() + "\n"


@pytest.fixture(scope="module")
def files(sync, body):
    return {
        str(path.relative_to(sync.SKILL_DIR)): text
        for path, text in sync.build_skill(body).items()
    }


def test_no_line_of_the_rules_is_lost(body, files):
    everything = "\n".join(files.values())
    missing = [line for line in body.splitlines() if line.strip() and line not in everything]
    assert missing == []


def test_every_subsection_lands_in_exactly_one_file(body, files):
    everything = "\n" + "\n".join(files.values())
    headings = [line for line in body.splitlines() if line.startswith("### ")]
    assert headings
    assert [h for h in headings if everything.count(f"\n{h}\n") != 1] == []


def test_skill_md_keeps_what_applies_to_every_change(files):
    skill = files["SKILL.md"]
    for heading in (
        "## Safety Rules (CRITICAL — always follow)",
        "### Write Workflow and Safety Behaviors (all platforms)",
        "### Diagnostics",
        "## GDPR Consent & Data Discrepancies",
        "## Ad Copy Character Limits",
        "## Marketing Best Practices",
    ):
        assert f"\n{heading}\n" in skill, heading
    assert "**Write tool workflow:**" in skill
    assert "**Approval cards" in skill
    assert "NEVER call confirm_and_apply without showing the preview" in skill


def test_skill_md_points_at_every_reference_file(sync, files):
    skill = files["SKILL.md"]
    references = sorted(name for name in files if name != "SKILL.md")
    assert references == sorted(
        list(sync.SPLIT_REFERENCES) + [ref[1] for ref in sync.REFERENCE_SECTIONS]
    )
    for name in references:
        assert f"]({name})" in skill, name
    assert "Read the matching file before the first tool call" in skill


def test_the_files_stay_far_below_the_client_limits(sync, files):
    sizes = {name: len(text.encode("utf-8")) for name, text in files.items()}
    assert max(sizes.values()) <= sync.MAX_FILE_BYTES < 100_000
    assert sum(sizes.values()) <= sync.MAX_SKILL_BYTES < 400_000
    # The point of the split: the file loaded on every trigger is small.
    assert sizes["SKILL.md"] < 45_000


def test_tools_and_patterns_go_to_the_file_of_their_area(files):
    assert "\n### Google Ads Write Tools" in files["references/google-ads-tools.md"]
    assert "\n### When user wants to create a new campaign" in files["references/google-ads-playbooks.md"]
    assert "\n### GA4 Read Tools" in files["references/analytics-tracking.md"]
    assert "\n### When user wants a Reddit campaign" in files["references/reddit-ads.md"]
    assert "\n### Microsoft Advertising Tools" in files["references/microsoft-ads.md"]
    # The general write workflow used to trail the Reddit tools.
    assert "Write tool workflow" not in files["references/reddit-ads.md"]


def test_a_new_subsection_without_a_route_stops_the_build(sync, body):
    extended = body.replace(
        "\n### Diagnostics\n", "\n### Brand New Platform Tools\n\nSome text.\n\n### Diagnostics\n", 1
    )
    with pytest.raises(SystemExit, match="Brand New Platform Tools"):
        sync.build_skill(extended)


def test_a_route_that_matches_nothing_stops_the_build(sync, body):
    start = body.index("\n### Planning Tools\n")
    end = body.index("\n### ", start + 1)
    with pytest.raises(SystemExit, match="Planning Tools"):
        sync.build_skill(body[:start] + body[end:])


def test_a_file_that_outgrows_the_limit_stops_the_build(sync, body, monkeypatch):
    monkeypatch.setattr(sync, "MAX_FILE_BYTES", 20_000)
    with pytest.raises(SystemExit, match="outgrew its limits"):
        sync.build_skill(body)


def test_every_command_becomes_a_markdown_and_a_gemini_command(sync):
    import tomllib

    files = sync.render_commands()
    sources = sorted(path.stem for path in sync.COMMANDS_SOURCE.glob("*.md"))
    assert sources
    for name in sources:
        markdown = files[sync.COMMANDS_DIR / f"{name}.md"]
        gemini = tomllib.loads(files[sync.COMMANDS_DIR / f"{name}.toml"])
        assert markdown.startswith("---\ndescription: ")
        assert "allowed-tools" not in markdown
        assert gemini["description"] and gemini["prompt"].strip()
        for text in (markdown, gemini["prompt"]):
            assert "$" not in text
            assert sync.COMMAND_ARGUMENT_CLOUD in text


def test_a_command_without_the_request_line_stops_the_build(sync):
    text = "---\ndescription: Broken\n---\n\nNo request line.\n"
    with pytest.raises(SystemExit, match="must name the user's input"):
        sync.command_for_cloud("broken", text)


def test_a_self_hosted_instruction_in_a_command_stops_the_build(sync):
    text = "---\ndescription: Broken\n---\n\nRequest: $ARGUMENTS\n\nSet it in ~/.adloop/config.yaml.\n"
    with pytest.raises(SystemExit, match="can't carry"):
        sync.command_for_cloud("broken", text)
