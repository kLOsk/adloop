"""The GAQL quick reference the server returns (get_gaql_reference).

The reference is also a section of the orchestration rules. Some apps never
load the rules, and one plugin directory refuses rule text with query fields
in it, so the server serves the same text.
"""

from pathlib import Path

import pytest

from adloop.ads.gaql_reference import DOCS_URL, GAQL_REFERENCE, gaql_reference

RULES = Path(__file__).resolve().parents[1] / ".cursor" / "rules" / "adloop.mdc"


def test_the_reference_is_the_rules_section_word_for_word():
    rules = RULES.read_text(encoding="utf-8")
    start = rules.index("## GAQL Quick Reference")
    end = rules.index("\n## ", start + 1)

    assert rules[start:end].rstrip("\n") + "\n" == GAQL_REFERENCE


def test_the_reference_covers_what_queries_are_written_from():
    for part in (
        "### Basic Syntax",
        "### Common Resources",
        "### Date Ranges",
        "### Important GAQL Rules",
        "### Example Queries",
        "Fields used in ORDER BY must appear in SELECT",
        "WHERE segments.date DURING LAST_30_DAYS",
        # The queries the playbooks send the AI here for.
        "FROM ad_group\nWHERE campaign.id = 12345678",
        "campaign_criterion.type = 'LOCATION'",
        "campaign_criterion.type = 'LANGUAGE'",
        "FROM language_constant",
    ):
        assert part in GAQL_REFERENCE, part


def test_the_result_carries_the_reference_and_googles_documentation():
    assert gaql_reference() == {"reference": GAQL_REFERENCE, "docs": DOCS_URL}


@pytest.mark.asyncio
async def test_the_tool_needs_no_account_and_changes_nothing(monkeypatch):
    from adloop import server

    def no_config():
        raise AssertionError("the reference must not read the configuration")

    monkeypatch.setattr(server, "current_config", no_config)
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    tool = tools["get_gaql_reference"]

    assert tool.annotations.read_only_hint is True
    assert tool.annotations.destructive_hint is False
    assert not (tool.parameters.get("properties") or {})
    assert DOCS_URL in tool.description
    assert server.get_gaql_reference()["reference"] == GAQL_REFERENCE


def test_the_rules_name_the_tool_next_to_run_gaql():
    rules = RULES.read_text(encoding="utf-8")

    assert "| `get_gaql_reference` | Before writing a `run_gaql` query" in rules
