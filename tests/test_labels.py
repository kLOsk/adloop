"""Google Ads labels: read, create, change, remove, attach, detach (ads/labels.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adloop.ads import labels, write
from adloop.ads.validate_only import ValidateOnlyClient
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient

CID = "1234567890"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(log_file=str(tmp_path / "audit.log")),
    )


def _plan(preview: dict):
    return preview_store.get_plan(preview["plan_id"])


def _label(label_id, name, color="#1A73E8", description=""):
    return {
        "label.id": label_id, "label.name": name, "label.status": "ENABLED",
        "label.text_label.background_color": color, "label.text_label.description": description,
    }


@pytest.fixture
def account(monkeypatch):
    """Two labels; "Brand" is on one campaign, one ad group, one ad and one keyword."""
    data = SimpleNamespace(
        labels=[_label(11, "Brand", description="Brand terms"), _label(22, "black friday", color="#000000")],
        links={
            "campaign_label": [{"campaign.id": 100, "campaign.name": "Search | DACH", "label.id": 11}],
            "ad_group_label": [{"ad_group.id": 200, "ad_group.name": "Core", "campaign.name": "Search | DACH",
                                "label.id": 11}],
            "ad_group_ad_label": [{"ad_group_ad.ad.id": 300, "ad_group.id": 200, "ad_group.name": "Core",
                                   "campaign.name": "Search | DACH", "label.id": 11}],
            "ad_group_criterion_label": [{
                "ad_group_criterion.criterion_id": 400, "ad_group_criterion.keyword.text": "adloop",
                "ad_group.id": 200, "ad_group.name": "Core", "campaign.name": "Search | DACH", "label.id": 11}],
        },
        entities={
            "FROM campaign ": [{"campaign.id": 100, "campaign.name": "Search | DACH"},
                               {"campaign.id": 101, "campaign.name": "Search | US"}],
            "FROM ad_group ": [{"ad_group.id": 200, "ad_group.name": "Core", "campaign.name": "Search | DACH"},
                               {"ad_group.id": 201, "ad_group.name": "GA4", "campaign.name": "Search | DACH"}],
            "FROM ad_group_ad ": [{"ad_group_ad.ad.id": 301, "ad_group.id": 201, "ad_group.name": "GA4",
                                   "campaign.name": "Search | DACH"}],
            "FROM ad_group_criterion ": [{
                "ad_group_criterion.criterion_id": 401, "ad_group_criterion.keyword.text": "ga4 mcp",
                "ad_group.id": 201, "ad_group.name": "GA4", "campaign.name": "Search | DACH"}],
        },
        queries=[],
    )

    def execute_query(_config, _cid, query):
        data.queries.append(query)
        if "FROM label" in query:
            return list(data.labels)
        for resource, rows in data.links.items():
            if f"FROM {resource}" in query:
                wanted = query.rsplit("label.id = ", 1)[-1] if "WHERE label.id" in query else None
                return [r for r in rows if wanted is None or str(r["label.id"]) == wanted]
        for fragment, rows in data.entities.items():
            if fragment in query + " ":
                return list(rows)
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)
    return data


class TestRead:
    def test_labels_with_what_they_are_on(self, config, account):
        result = labels.get_labels(config, customer_id=CID)

        assert [label["name"] for label in result["labels"]] == ["black friday", "Brand"]
        brand = result["labels"][1]
        assert brand == {
            "label_id": "11", "name": "Brand", "color": "#1A73E8", "description": "Brand terms",
            "used_on": {"campaigns": 1, "ad_groups": 1, "ads": 1, "keywords": 1},
        }
        assert result["labels"][0]["used_on"] == {"campaigns": 0, "ad_groups": 0, "ads": 0, "keywords": 0}
        assert "Not on anything: black friday." in result["insights"]
        assert "label.status = 'ENABLED'" in account.queries[0]

    def test_one_label_lists_its_entities(self, config, account):
        result = labels.get_labels(config, customer_id=CID, label_id="11")

        (brand,) = result["labels"]
        assert brand["entities"] == {
            "campaigns": [{"id": "100", "name": "Search | DACH"}],
            "ad_groups": [{"id": "200", "name": "Core", "campaign_name": "Search | DACH"}],
            "ads": [{"id": "200~300", "ad_group_name": "Core", "campaign_name": "Search | DACH"}],
            "keywords": [{"id": "200~400", "name": "adloop", "ad_group_name": "Core",
                          "campaign_name": "Search | DACH"}],
        }
        assert all("WHERE label.id = 11" in q for q in account.queries[1:])

    def test_no_labels_yet(self, config, account):
        account.labels.clear()

        result = labels.get_labels(config, customer_id=CID)

        assert result["total_labels"] == 0
        assert "draft_label creates one" in result["insights"][0]

    @pytest.mark.parametrize("label_id, fragment", [("abc", "must be numeric"), ("99", "was not found")])
    def test_a_bad_or_unknown_label(self, config, account, label_id, fragment):
        assert fragment in labels.get_labels(config, customer_id=CID, label_id=label_id)["error"]


class TestDraftLabel:
    def test_create(self, config, account):
        preview = labels.draft_label(
            config, customer_id=CID, name="  Client   approved ", description="Signed off", color="#34a853")

        assert preview["operation"] == "create_label"
        assert preview["requires_double_confirm"] is False
        assert preview["changes"]["name"] == "Client approved"
        assert preview["changes"]["description"] == "Signed off"
        assert preview["changes"]["color"] == "#34A853"

    def test_a_name_that_exists_returns_that_label(self, config, account):
        result = labels.draft_label(config, customer_id=CID, name="BRAND")

        assert result["status"] == "NO_CHANGE"
        assert result["label"]["label_id"] == "11"
        assert preview_store.get_plan_store()._plans == {}

    def test_update_shows_before_and_after(self, config, account):
        preview = labels.draft_label(
            config, customer_id=CID, action="update", label_id="11", name="Brand terms", color="#ff0000")

        assert preview["operation"] == "update_label"
        changes = preview["changes"]
        assert (changes["current_name"], changes["name"]) == ("Brand", "Brand terms")
        assert (changes["current_color"], changes["color"]) == ("#1A73E8", "#FF0000")
        assert "description" not in changes
        payload = _plan(preview).apply_only_payload
        assert payload["paths"] == ["name", "text_label.background_color"]
        assert payload["expected"] == {"name": "Brand", "description": "Brand terms", "color": "#1A73E8"}

    def test_update_to_another_labels_name_is_refused(self, config, account):
        result = labels.draft_label(
            config, customer_id=CID, action="update", label_id="11", name="Black Friday")

        assert "Another label is already named 'black friday'" in result["details"][0]

    def test_update_without_a_difference_is_no_change(self, config, account):
        result = labels.draft_label(
            config, customer_id=CID, action="update", label_id="11", name="Brand", color="#1a73e8")

        assert result["status"] == "NO_CHANGE"

    def test_remove_needs_a_double_confirmation_and_says_what_it_is_on(self, config, account):
        preview = labels.draft_label(config, customer_id=CID, action="remove", label_id="11")

        assert preview["operation"] == "remove_label"
        assert preview["requires_double_confirm"] is True
        assert preview["changes"] == {
            "label_id": "11", "name": "Brand",
            "used_on": {"campaigns": 1, "ad_groups": 1, "ads": 1, "keywords": 1},
        }
        assert "takes it off everything it is on (4 item(s))" in preview["warnings"][0]

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"action": "rename"}, "action must be create, update or remove"),
        ({}, "name is required"),
        ({"name": "x" * 81}, "at most 80"),
        ({"name": "ok", "description": "x" * 201}, "at most 200"),
        ({"name": "ok", "color": "blue"}, "hex colour"),
        ({"name": "ok", "label_id": "11"}, "leave it out to create"),
        ({"action": "update", "name": "ok"}, "label_id must be numeric for update"),
        ({"action": "remove", "label_id": "11", "name": "Brand"}, "remove takes only label_id"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, account, kwargs, fragment):
        result = labels.draft_label(config, customer_id=CID, **kwargs)

        assert fragment in result["details"][0]
        assert account.queries == []

    @pytest.mark.parametrize("action", ["update", "remove"])
    def test_an_unknown_label(self, config, account, action):
        result = labels.draft_label(config, customer_id=CID, action=action, label_id="99", name="" if action == "remove" else "x")

        assert "Label 99 was not found" in result["error"]

    def test_each_action_is_blocked_under_its_own_name(self, account, tmp_path):
        config = AdLoopConfig(
            ads=AdsConfig(customer_id=CID),
            safety=SafetyConfig(log_file=str(tmp_path / "a.log"), blocked_operations=["remove_label"]),
        )

        assert "blocked" in labels.draft_label(config, customer_id=CID, action="remove", label_id="11")["error"]
        assert labels.draft_label(config, customer_id=CID, name="New")["status"] == "PENDING_CONFIRMATION"


class TestDraftAssignment:
    def test_attach_names_everything_and_skips_what_is_labelled(self, config, account):
        preview = labels.draft_label_assignment(
            config, customer_id=CID, label_id="11",
            campaign_ids=["100", "101"], ad_group_ids=["201"], ad_ids=["201~301"], keyword_ids=["201~401"],
        )

        assert preview["operation"] == "attach_labels"
        assert preview["requires_double_confirm"] is False
        changes = preview["changes"]
        assert changes["label_name"] == "Brand"
        assert changes["campaigns"] == [{"id": "101", "name": "Search | US"}]
        assert changes["ad_groups"] == [{"id": "201", "name": "GA4", "campaign_name": "Search | DACH"}]
        assert changes["ads"] == [{"id": "201~301", "ad_group_name": "GA4", "campaign_name": "Search | DACH"}]
        assert changes["keywords"][0]["name"] == "ga4 mcp"
        assert changes["count"] == 4
        assert "already carry the label; left out: 100" in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {"links": {
            "campaign": ["101"], "ad_group": ["201"], "ad": ["201~301"], "keyword": ["201~401"],
        }}

    def test_attach_to_something_that_does_not_exist_is_refused(self, config, account):
        result = labels.draft_label_assignment(config, customer_id=CID, label_id="11", campaign_ids=["999"])

        assert "Not found in this account (or removed): campaigns 999" in result["details"][0]

    def test_everything_labelled_already_is_no_change(self, config, account):
        result = labels.draft_label_assignment(config, customer_id=CID, label_id="11", campaign_ids=["100"])

        assert result["status"] == "NO_CHANGE"

    def test_detach_takes_only_what_carries_the_label(self, config, account):
        preview = labels.draft_label_assignment(
            config, customer_id=CID, label_id="11", campaign_ids=["100", "101"], keyword_ids=["200~400"],
            remove=True,
        )

        assert preview["operation"] == "detach_labels"
        assert preview["changes"]["campaigns"] == [{"id": "100", "name": "Search | DACH"}]
        assert preview["changes"]["count"] == 2
        assert "not on these campaigns; left out: 101" in preview["warnings"][0]
        assert _plan(preview).apply_only_payload == {"links": {"campaign": ["100"], "keyword": ["200~400"]}}

    def test_detach_from_nothing_labelled_is_no_change(self, config, account):
        result = labels.draft_label_assignment(
            config, customer_id=CID, label_id="22", campaign_ids=["100"], remove=True)

        assert result["status"] == "NO_CHANGE"
        assert "nothing to take off" in result["message"]

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"label_id": "x", "campaign_ids": ["100"]}, "label_id must be numeric"),
        ({"label_id": "11"}, "Name at least one"),
        ({"label_id": "11", "campaign_ids": ["abc"]}, "campaigns: 'abc' is not a valid ID (numeric)"),
        ({"label_id": "11", "ad_ids": ["301"]}, "ads: '301' is not a valid ID (<ad group id>~<id>)"),
        ({"label_id": "11", "keyword_ids": ["201-401"]}, "keywords: '201-401' is not a valid ID"),
        ({"label_id": "11", "campaign_ids": [str(i) for i in range(201)]}, "At most 200"),
    ])
    def test_bad_input_is_refused_before_any_read(self, config, account, kwargs, fragment):
        result = labels.draft_label_assignment(config, customer_id=CID, **kwargs)

        assert fragment in result["details"][0]
        assert account.queries == []

    def test_an_unknown_label_points_to_the_tools(self, config, account):
        result = labels.draft_label_assignment(config, customer_id=CID, label_id="99", campaign_ids=["100"])

        assert "get_labels lists the labels; draft_label creates one" in result["error"]


class _LabelService:
    def __init__(self):
        self.requests = []

    def mutate_labels(self, request=None, customer_id=None, operations=None):
        if request is None:
            request = SimpleNamespace(customer_id=customer_id, operations=list(operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(results=[SimpleNamespace(resource_name=f"customers/{CID}/labels/77")])


class _AdsService:
    def __init__(self, label=None):
        self.requests, self.label = [], label

    def search(self, customer_id, query):
        return [SimpleNamespace(label=self.label)] if self.label else []

    def mutate(self, request=None, customer_id=None, mutate_operations=None):
        if request is None:
            request = SimpleNamespace(
                customer_id=customer_id, mutate_operations=list(mutate_operations), validate_only=False)
        self.requests.append(request)
        return SimpleNamespace(mutate_operation_responses=[], partial_failure_error=None)


def _stored(name="Brand", description="Brand terms", color="#1A73E8", status="ENABLED"):
    return SimpleNamespace(
        name=name, status=SimpleNamespace(name=status),
        text_label=SimpleNamespace(description=description, background_color=color),
    )


class TestApply:
    def test_create(self):
        service = _LabelService()
        client = _FakeClient({"LabelService": service})

        result = labels.apply_create_label(
            client, CID, {"name": "Client approved", "description": "Signed off", "color": "#34A853"})

        (operation,) = service.requests[0].operations
        assert operation._pb.WhichOneof("operation") == "create"
        assert operation.create.name == "Client approved"
        assert operation.create.text_label.description == "Signed off"
        assert operation.create.text_label.background_color == "#34A853"
        assert result["label_id"] == "77"

    def test_update_changes_only_the_planned_fields(self):
        service = _LabelService()
        client = _FakeClient({"LabelService": service, "GoogleAdsService": _AdsService(_stored())})
        changes = {
            "label_id": "11", "name": "Brand terms", "paths": ["name"],
            "expected": {"name": "Brand", "description": "Brand terms", "color": "#1a73e8"},
        }

        labels.apply_update_label(client, CID, changes)

        (operation,) = service.requests[0].operations
        assert operation.update.resource_name == f"customers/{CID}/labels/11"
        assert operation.update.name == "Brand terms"
        assert list(operation.update_mask.paths) == ["name"]

    @pytest.mark.parametrize("stored", [None, _stored(name="Renamed"), _stored(status="REMOVED")])
    def test_update_stops_when_the_label_changed_or_is_gone(self, stored):
        service = _LabelService()
        client = _FakeClient({"LabelService": service, "GoogleAdsService": _AdsService(stored)})
        changes = {
            "label_id": "11", "name": "Brand terms", "paths": ["name"],
            "expected": {"name": "Brand", "description": "Brand terms", "color": "#1A73E8"},
        }

        with pytest.raises(ValueError, match="nothing was changed|Nothing was changed"):
            labels.apply_update_label(client, CID, changes)

        assert service.requests == []

    def test_remove(self):
        service = _LabelService()

        labels.apply_remove_label(_FakeClient({"LabelService": service}), CID, {"label_id": "11"})

        (operation,) = service.requests[0].operations
        assert operation.remove == f"customers/{CID}/labels/11"

    def test_attach_sends_all_four_kinds_in_one_request(self):
        service = _AdsService()
        client = _FakeClient({"GoogleAdsService": service})
        changes = {"label_id": "11", "links": {
            "campaign": ["101"], "ad_group": ["201"], "ad": ["201~301"], "keyword": ["201~401"]}}

        result = labels.apply_attach_labels(client, CID, changes)

        (request,) = service.requests
        campaign, ad_group, ad, keyword = request.mutate_operations
        label = f"customers/{CID}/labels/11"
        assert campaign.campaign_label_operation.create.campaign == f"customers/{CID}/campaigns/101"
        assert campaign.campaign_label_operation.create.label == label
        assert ad_group.ad_group_label_operation.create.ad_group == f"customers/{CID}/adGroups/201"
        assert ad.ad_group_ad_label_operation.create.ad_group_ad == f"customers/{CID}/adGroupAds/201~301"
        assert keyword.ad_group_criterion_label_operation.create.ad_group_criterion == (
            f"customers/{CID}/adGroupCriteria/201~401")
        assert keyword.ad_group_criterion_label_operation.create.label == label
        assert result == {"attached": 4, "label_id": "11"}

    def test_detach_removes_the_links_by_name(self):
        service = _AdsService()
        client = _FakeClient({"GoogleAdsService": service})
        changes = {"label_id": "11", "links": {"campaign": ["100"], "ad": ["200~300"], "keyword": ["200~400"]}}

        result = labels.apply_detach_labels(client, CID, changes)

        campaign, ad, keyword = service.requests[0].mutate_operations
        assert campaign.campaign_label_operation.remove == f"customers/{CID}/campaignLabels/100~11"
        assert ad.ad_group_ad_label_operation.remove == f"customers/{CID}/adGroupAdLabels/200~300~11"
        assert keyword.ad_group_criterion_label_operation.remove == (
            f"customers/{CID}/adGroupCriterionLabels/200~400~11")
        assert result == {"detached": 3, "label_id": "11"}

    def test_an_empty_plan_is_refused(self):
        with pytest.raises(ValueError, match="draft the change again"):
            labels.apply_attach_labels(_FakeClient({"GoogleAdsService": _AdsService()}), CID, {"label_id": "11"})

    def test_the_dry_run_validates_only(self):
        service = _AdsService()
        client = ValidateOnlyClient(_FakeClient({"GoogleAdsService": service}))

        labels.apply_attach_labels(client, CID, {"label_id": "11", "links": {"campaign": ["101"]}})

        assert service.requests[0].validate_only is True
        assert client.validated_calls == 1

    @pytest.mark.parametrize("operation, changes, key", [
        ("create_label", {"name": "New"}, "label_id"),
        ("remove_label", {"label_id": "11"}, "removed"),
        ("attach_labels", {"label_id": "11", "links": {"campaign": ["101"]}}, "attached"),
        ("detach_labels", {"label_id": "11", "links": {"campaign": ["100"]}}, "detached"),
    ])
    def test_the_operations_are_dispatched(self, operation, changes, key):
        client = _FakeClient({"LabelService": _LabelService(), "GoogleAdsService": _AdsService()})
        plan = SimpleNamespace(operation=operation, apply_payload=lambda: changes)

        assert key in write._dispatch_ads_plan(client, CID, plan)


class TestRoundTrip:
    def test_draft_then_dry_run_through_confirm_and_apply(self, config, account, monkeypatch):
        service = _AdsService()
        monkeypatch.setattr(
            write, "_validate_with_google",
            lambda cfg, plan: write._execute_plan(cfg, plan, validate_only=True),
        )
        monkeypatch.setattr(
            "adloop.ads.client.get_ads_client", lambda _config: _FakeClient({"GoogleAdsService": service}))
        preview = labels.draft_label_assignment(config, customer_id=CID, label_id="11", campaign_ids=["101"])

        result = write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)

        assert result["status"] == "DRY_RUN_SUCCESS"
        (request,) = service.requests
        assert request.validate_only is True
        assert request.mutate_operations[0].campaign_label_operation.create.campaign == (
            f"customers/{CID}/campaigns/101")


class TestTools:
    @pytest.mark.asyncio
    async def test_annotations_and_documented_parameters(self):
        from adloop.server import mcp

        tools = {t.name: t for t in await mcp.list_tools()}
        assert tools["get_labels"].annotations.read_only_hint is True
        # draft_label can remove a label for good.
        assert tools["draft_label"].annotations.destructive_hint is True
        assert tools["draft_label_assignment"].annotations.destructive_hint is False
        assert set(tools["draft_label_assignment"].parameters["properties"]) == {
            "label_id", "campaign_ids", "ad_group_ids", "ad_ids", "keyword_ids", "remove", "customer_id"}
