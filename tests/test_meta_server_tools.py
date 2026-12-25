"""Every Meta tool hands each of its parameters on, under the right name."""

from __future__ import annotations

import importlib
import inspect
import json
import re

import pytest

from adloop import server
from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from tests.test_meta_ads import account, config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_create import ads, sent  # noqa: F401 - fixtures
from tests.test_meta_write import _apply, campaign, meta  # noqa: F401 - fixtures
from tests.test_meta_write import ad_set as an_ad_set

META_TOOLS = sorted(name for name, tags in server._TOOL_TAGS.items() if "meta_ads" in tags)


@pytest.mark.parametrize("name", META_TOOLS)
def test_a_tool_hands_on_every_parameter(name, monkeypatch):
    tool = getattr(server, name)
    found = re.search(r"from (adloop\.meta_ads\.\w+) import (\w+) as _impl", inspect.getsource(inspect.unwrap(tool)))
    assert found, f"{name} has no _impl"
    module, function = importlib.import_module(found[1]), found[2]
    accepted = inspect.signature(getattr(module, function))
    seen = {}

    def record(*args, **kwargs):
        bound = accepted.bind(*args, **kwargs)
        for parameter, value in bound.arguments.items():
            seen.update(value if accepted.parameters[parameter].kind is inspect.Parameter.VAR_KEYWORD else {parameter: value})
        return {}

    monkeypatch.setattr(module, function, record)
    monkeypatch.setattr(server, "current_config", lambda: "config")
    given = {parameter: f"<{parameter}>" for parameter in inspect.signature(tool).parameters}
    tool(**given)
    handed_on = list(seen.values())
    for parameter, value in given.items():
        assert value in handed_on, f"{name} drops {parameter}"
        assert seen.get(parameter, value) == value, f"{name} mixes up {parameter}"


def test_a_campaign_and_an_ad_set_can_be_renamed(meta, config):  # noqa: F811
    meta.put(campaign())
    draft = W.draft_meta_campaign_update(config, campaign_id="10", name="  Winter   2027 ")
    assert (draft["changes"]["current_name"], draft["changes"]["new_name"]) == ("Winter", "Winter 2027")
    _apply(config, draft)
    assert meta.sent() == [("10", {"name": "Winter 2027"})]
    meta.put(an_ad_set())
    draft = W.draft_meta_ad_set_update(config, ad_set_id="20", name="Austria", daily_budget=25)
    _apply(config, draft)
    assert meta.sent()[-1] == ("20", {"name": "Austria", "daily_budget": "2500"})
    assert "400" in str(W.draft_meta_campaign_update(config, campaign_id="10", name="x" * 401))


def _threads_ad(ads, config, places=("instagram", "threads"), **kw):  # noqa: F811
    ads.ad_set["targeting"] = {"publisher_platforms": list(places)}
    return C.draft_meta_ad(config, **{"ad_set_id": "20", "name": "Blue", "page_id": "700", "message": "Hi", "headline": "New",
                                      "link": "https://www.example.com/?utm_source=meta", "image": "https://e.com/a.png", **kw})


def test_an_ad_on_threads_finds_the_account_behind_instagram(ads, config):  # noqa: F811
    ads.on("900/connected_threads_user", {"data": [{"threads_user_id": "950"}]})
    _apply(config, _threads_ad(ads, config))
    creative = sent(ads)[1]["creative"]
    creative = creative if isinstance(creative, dict) else json.loads(creative)
    assert creative["object_story_spec"]["threads_user_id"] == "950"
    assert creative["object_story_spec"]["instagram_user_id"] == "900"


def test_an_ad_on_threads_without_an_account_says_so(ads, config):  # noqa: F811
    ads.on("900/connected_threads_user", {"data": []})
    assert any("threads_account_id" in w for w in _threads_ad(ads, config)["warnings"])
    ads.on("900/connected_threads_user", graph_error(100, "(#100) You do not have permission to access this field."))
    assert any("Meta doesn't tell" in w for w in _threads_ad(ads, config)["warnings"])
    ads.on("act_100/promote_pages", {"data": [{"id": "700", "name": "Shop", "is_published": True}]})
    refused = _threads_ad(ads, config, places=("facebook", "threads"), threads_account_id="950")
    assert "together with its Instagram account" in refused["error"]
