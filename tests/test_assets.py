"""Asset extensions: one scope rule, ad-group and account links, in-place edits.

Based on the design and tests of PR #95 (Illia Sapryga).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from google.ads.googleads.client import GoogleAdsClient

from adloop.ads import assets, write
from adloop.ads.client import GOOGLE_ADS_API_VERSION
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id="1234567890"),
                        safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))


def _gaql(rows):
    return patch("adloop.ads.gaql.execute_query", return_value=rows)


# ---------------------------------------------------------------------------
# Fakes with real Google Ads types
# ---------------------------------------------------------------------------


class _Paths:
    def __getattr__(self, name):
        if name.endswith("_path"):
            kind = name[: -len("_path")]
            return lambda cid, eid: f"customers/{cid}/{kind}s/{eid}"
        raise AttributeError(name)


class _GoogleAds(_Paths):
    def __init__(self, rows=None, n=0):
        self.rows, self.operations, self.n, self.requests = rows or [], None, n, []

    def search(self, customer_id, query):
        self.query = query
        return iter(self.rows)

    def mutate(self, customer_id=None, mutate_operations=None, request=None):
        if request is not None:  # sent through ValidateOnlyClient
            self.requests.append(request)
            mutate_operations = request.mutate_operations
        self.operations = list(mutate_operations)
        responses = []
        for op in self.operations:
            which = op._pb.WhichOneof("operation")
            result = which.replace("_operation", "_result")
            responses.append(SimpleNamespace(**{
                f: SimpleNamespace(resource_name=f"res/{f}" if f == result else "")
                for f in ("asset_result", "campaign_asset_result", "ad_group_asset_result",
                          "customer_asset_result")
            }))
        return SimpleNamespace(mutate_operation_responses=responses)


class _AssetService(_Paths):
    def __init__(self):
        self.operations, self.requests = None, []

    def mutate_assets(self, customer_id=None, operations=None, request=None):
        if request is not None:
            self.requests.append(request)
            operations = request.operations
        self.operations = list(operations)
        return SimpleNamespace(results=[SimpleNamespace(resource_name="customers/1/assets/7")])


class _CriterionService(_Paths):
    def __init__(self):
        self.operations, self.requests = None, []

    def mutate_campaign_criteria(self, customer_id=None, operations=None, request=None):
        if request is not None:
            self.requests.append(request)
            operations = request.operations
        self.operations = list(operations)
        return SimpleNamespace(results=[SimpleNamespace(resource_name=f"res/{i}") for i in range(len(operations))])


class _Client:
    def __init__(self, rows=None):
        base = GoogleAdsClient(credentials=None, developer_token="t", use_proto_plus=True,
                               version=GOOGLE_ADS_API_VERSION)
        self.enums, self.get_type = base.enums, base.get_type
        self.ads, self.assets, self.criteria = _GoogleAds(rows), _AssetService(), _CriterionService()

    def get_service(self, name):
        return {"GoogleAdsService": self.ads, "AssetService": self.assets,
                "CampaignCriterionService": self.criteria}.get(name) or _Paths()

    def sent(self):
        """Every request the dry-run wrapper sent."""
        return self.ads.requests + self.assets.requests + self.criteria.requests


def _row(**fields):
    """A search row: asset.<path> attributes, e.g. callout_text=... ."""
    dates = {"start_date": fields.get("start_date", ""), "end_date": fields.get("end_date", "")}
    callout = SimpleNamespace(callout_text=fields.get("callout_text", ""), **dates)
    sitelink = SimpleNamespace(link_text=fields.get("link_text", ""), **dates,
                               description1=fields.get("description1", ""),
                               description2=fields.get("description2", ""))
    snippet = SimpleNamespace(header=fields.get("header", ""), values=fields.get("values", []))
    return SimpleNamespace(asset=SimpleNamespace(
        id=7, callout_asset=callout, sitelink_asset=sitelink, structured_snippet_asset=snippet,
        final_urls=fields.get("final_urls", []),
    ))


# ---------------------------------------------------------------------------
# One scope rule (review point on #95: the same for every asset tool)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope,campaign,ad_group,expected", [
    ("", "1001", "", "campaign"),
    ("", "", "2002", "ad_group"),
    ("account", "", "", "account"),
    ("campaign", " 1001 ", "", "campaign"),
])
def test_scope_follows_the_id_and_account_is_explicit(scope, campaign, ad_group, expected):
    resolved, campaign_id, _, errors = assets.resolve_scope(scope, campaign, ad_group)
    assert (resolved, errors) == (expected, [])
    assert campaign_id == campaign.strip()  # stored stripped


@pytest.mark.parametrize("scope,campaign,ad_group,needle", [
    ("", "", "", "scope='account'"),
    ("", "1001", "2002", "not both"),
    ("account", "1001", "", "leave campaign_id"),
    ("campaign", "abc", "", "numeric"),
    ("ad_group", "", "", "ad_group_id is required"),
    ("everywhere", "1001", "", "scope must be one of"),
])
def test_scope_refusals(scope, campaign, ad_group, needle):
    assert needle in " ".join(assets.resolve_scope(scope, campaign, ad_group)[3])


def test_business_names_cannot_go_on_an_ad_group(config):
    result = assets.draft_business_name_asset(config, customer_id="1", business_name="Bohne", scope="ad_group")
    assert "scope must be one of ['campaign', 'account']" in result["details"][0]


def test_drafts_carry_the_scope_and_warn_for_the_account(config):
    by_ad_group = assets.draft_callouts(config, customer_id="1", ad_group_id="2002", callouts=["Free Shipping"])
    assert (by_ad_group["entity_type"], by_ad_group["entity_id"]) == ("ad_group_asset", "2002")
    account = assets.draft_structured_snippets(
        config, customer_id="1", scope="account", snippets=[{"header": "Brands", "values": ["A", "B", "C"]}])
    assert account["entity_type"] == "customer_asset" and "Account-level" in account["warnings"][0]
    # write.draft_callouts still works as before for campaign callouts.
    legacy = write.draft_callouts(config, customer_id="1", campaign_id="1001", callouts=["24/7 Support"])
    assert legacy["changes"]["scope"] == "campaign"


def test_create_links_at_the_plans_scope_in_one_request():
    client = _Client()
    assets._apply_create_callouts(client, "1", {"scope": "ad_group", "ad_group_id": "2002",
                                                "callouts": ["Free Shipping", "Same Day"]})
    ops = client.ads.operations
    assert [op._pb.WhichOneof("operation") for op in ops] == [
        "asset_operation", "asset_operation", "ad_group_asset_operation", "ad_group_asset_operation"]
    assert ops[2].ad_group_asset_operation.create.ad_group == "customers/1/ad_groups/2002"

    client = _Client()
    assets._apply_create_business_name_asset(client, "1", {"scope": "account", "business_name": "Bohne"})
    link = client.ads.operations[1].customer_asset_operation.create
    assert link.field_type == client.enums.AssetFieldTypeEnum.BUSINESS_NAME

    # A plan from before scopes existed links to its campaign, as it always did.
    client = _Client()
    assets._apply_create_callouts(client, "1", {"campaign_id": "1001", "callouts": ["X"]})
    assert client.ads.operations[1]._pb.WhichOneof("operation") == "campaign_asset_operation"


def _asset_rows_and_logos(rows, logos):
    """GAQL stub: the asset lookup gets ``rows``, the account logo read ``logos``."""
    return patch("adloop.ads.gaql.execute_query",
                 side_effect=lambda _c, _cid, query: logos if "FROM customer_asset" in query else rows)


def test_account_links_check_the_asset_type(config):
    rows = [{"asset.id": 5, "asset.type": "CALLOUT", "asset.name": ""},
            {"asset.id": 6, "asset.type": "IMAGE", "asset.name": "logo"}]
    with _asset_rows_and_logos(rows, []):
        wrong = assets.link_asset_to_customer(config, customer_id="1", links=[
            {"asset_id": "5", "field_type": "CALLOUT"}, {"asset_id": "6", "field_type": "SITELINK"}])
        ok = assets.link_asset_to_customer(config, customer_id="1", links=[
            {"asset_id": "5", "field_type": "callout"}, {"asset_id": "5", "field_type": "CALLOUT"},
            {"asset_id": "6", "field_type": "BUSINESS_LOGO"}])
    assert "SITELINK needs a SITELINK asset" in wrong["details"][0]
    assert [link["asset_id"] for link in ok["changes"]["links"]] == ["5", "6"]
    assert "BUSINESS_MESSAGE" not in assets.CUSTOMER_ASSET_FIELD_TYPES


def test_an_account_logo_link_is_refused_while_one_is_linked(config):
    rows = [{"asset.id": 6, "asset.type": "IMAGE", "asset.name": "new logo"}]
    with _asset_rows_and_logos(rows, [{"asset.id": 9, "asset.name": ""}]):
        result = assets.link_asset_to_customer(config, customer_id="1", links=[
            {"asset_id": "6", "field_type": "BUSINESS_LOGO"}])
    [detail] = result["details"]
    assert "already has a business logo (asset 9)" in detail
    assert 'entity_id="9~BUSINESS_LOGO"' in detail


# ---------------------------------------------------------------------------
# In-place edits, pinned at preview and re-checked at apply
# ---------------------------------------------------------------------------


def test_callout_edit_previews_old_and_new_and_refuses_the_wrong_type(config):
    with _gaql([{"asset.id": 7, "asset.type": "CALLOUT", "asset.callout_asset.callout_text": "Free Shipping"}]):
        preview = assets.update_callout(config, customer_id="1", asset_id=" 7 ", callout_text="Free Returns")
        same = assets.update_callout(config, customer_id="1", asset_id="7", callout_text="Free Shipping")
    assert preview["changes"] == {"asset_id": "7", "callout_text": "Free Returns",
                                  "previous": {"callout_text": "Free Shipping"}}
    assert "nothing to change" in same["error"]
    with _gaql([{"asset.id": 7, "asset.type": "SITELINK"}]):
        assert "not a CALLOUT" in assets.update_callout(config, customer_id="1", asset_id="7", callout_text="X")["error"]
    with _gaql([]) as q:
        assert "not found" in assets.update_callout(config, customer_id="1", asset_id="7", callout_text="X")["error"]
    q.reset_mock()
    with _gaql([]) as q:
        assets.update_callout(config, customer_id="1", asset_id="7 OR 1=1", callout_text="X")
    q.assert_not_called()


def test_callout_apply_checks_the_asset_is_unchanged_first():
    changes = {"asset_id": "7", "callout_text": "Free Returns", "previous": {"callout_text": "Free Shipping"}}
    client = _Client(rows=[_row(callout_text="Free Shipping")])
    assets._apply_update_callout(client, "1", changes)
    op = client.assets.operations[0]
    assert op.update.callout_asset.callout_text == "Free Returns"
    assert list(op.update_mask.paths) == ["callout_asset.callout_text"]

    edited_meanwhile = _Client(rows=[_row(callout_text="Someone else's text")])
    with pytest.raises(RuntimeError, match="changed in Google Ads after this preview"):
        assets._apply_update_callout(edited_meanwhile, "1", changes)
    assert edited_meanwhile.assets.operations is None


def _sitelink_rows(**over):
    base = {"asset.id": 7, "asset.type": "SITELINK", "asset.sitelink_asset.link_text": "Pricing",
            "asset.sitelink_asset.description1": "Plans for everyone",
            "asset.sitelink_asset.description2": "Cancel anytime",
            "asset.final_urls": ["https://example.com/pricing"]}
    return [{**base, **over}]


def test_sitelink_edit_changes_only_what_differs(config):
    with _gaql(_sitelink_rows()), patch("adloop.ads.write._validate_urls", return_value=({}, {})):
        preview = assets.update_sitelink(config, customer_id="1", asset_id="7", link_text="Pricing",
                                         final_url="https://example.com/plans")
    assert preview["changes"] == {"asset_id": "7", "final_url": "https://example.com/plans",
                                  "previous": {"final_url": "https://example.com/pricing"}}
    with _gaql(_sitelink_rows(**{"asset.sitelink_asset.description1": "", "asset.sitelink_asset.description2": ""})):
        lone = assets.update_sitelink(config, customer_id="1", asset_id="7", description1="Only one")
    assert "must both be set" in lone["details"][0]
    with _gaql(_sitelink_rows()), patch("adloop.ads.write._validate_urls",
                                        return_value=({"https://dead.example/": "404"}, {})):
        dead = assets.update_sitelink(config, customer_id="1", asset_id="7", final_url="https://dead.example/")
    assert "not reachable" in dead["details"][0]


def test_sitelink_apply_masks_only_the_changed_fields():
    changes = {"asset_id": "7", "final_url": "https://example.com/plans",
               "previous": {"final_url": "https://example.com/pricing"}}
    client = _Client(rows=[_row(final_urls=["https://example.com/pricing"])])
    assets._apply_update_sitelink(client, "1", changes)
    op = client.assets.operations[0]
    assert list(op.update_mask.paths) == ["final_urls"] and list(op.update.final_urls) == ["https://example.com/plans"]


def test_structured_snippets_are_edited_in_place_not_swapped(config):
    row = {"asset.id": 7, "asset.type": "STRUCTURED_SNIPPET",
           "asset.structured_snippet_asset.header": "Brands",
           "asset.structured_snippet_asset.values": ["A", "B", "C"]}
    with _gaql([row]):
        preview = assets.update_structured_snippet(config, customer_id="1", asset_id="7", values=["A", "B", "D"])
        same = assets.update_structured_snippet(config, customer_id="1", asset_id="7", values=["A", "B", "C"])
    assert preview["changes"]["header"] == "Brands"  # empty header keeps the current one
    assert preview["requires_double_confirm"] is False and "In-place edit" in preview["warnings"][0]
    assert "already has" in same["error"]

    client = _Client(rows=[_row(header="Brands", values=["A", "B", "C"])])
    assets._apply_update_structured_snippet(client, "1", preview["changes"])
    op = client.assets.operations[0]
    assert list(op.update.structured_snippet_asset.values) == ["A", "B", "D"]
    assert set(op.update_mask.paths) == {"structured_snippet_asset.header", "structured_snippet_asset.values"}


def test_ad_group_asset_links_can_be_removed(config):
    with _gaql([]):
        preview = write.remove_entity(config, customer_id="1", entity_type="ad_group_asset", entity_id="2002,7,CALLOUT")
    assert preview["entity_id"] == "2002~7~CALLOUT"
    client = _Client()
    write._apply_remove(client, "1", "ad_group_asset", "2002~7~CALLOUT")
    assert client.ads.operations[0].ad_group_asset_operation.remove == "customers/1/adGroupAssets/2002~7~CALLOUT"
    with pytest.raises(ValueError, match="adGroupId~assetId~fieldType"):
        write._apply_remove(client, "1", "ad_group_asset", "x~7")


# ---------------------------------------------------------------------------
# Snippet headers in every language Google lists
# ---------------------------------------------------------------------------


def test_google_translated_headers_are_accepted_in_their_exact_spelling(config):
    from adloop.ads.snippet_headers import (
        LOCALIZED_HEADERS,
        canonical_header,
        english_header,
    )

    assert all(len(headers) == 13 for _language, headers in LOCALIZED_HEADERS.values())
    assert (canonical_header("typen"), english_header("Typen")) == ("Typen", "Types")
    # Exact spellings are kept even where two listed headers differ only by case.
    assert canonical_header("модели") == "модели" and canonical_header("Модели") == "Модели"
    assert canonical_header("Featured hotels") == "Featured hotels"
    assert canonical_header("Freistellung") is None

    german = assets.draft_structured_snippets(
        config, customer_id="1", campaign_id="1001",
        snippets=[{"header": "dienstleistungen", "values": ["Beratung", "Planung", "Montage"]}])
    assert german["changes"]["snippets"][0]["header"] == "Dienstleistungen"
    wrong = assets.draft_structured_snippets(
        config, customer_id="1", campaign_id="1001",
        snippets=[{"header": "Leistungen", "values": ["A", "B", "C"]}])
    assert "'Leistungen' is not one of Google's snippet headers" in wrong["details"][0]


def test_an_update_keeps_the_header_google_already_holds(config):
    row = {"asset.id": 7, "asset.type": "STRUCTURED_SNIPPET",
           "asset.structured_snippet_asset.header": "Typen",
           "asset.structured_snippet_asset.values": ["SOKA-Bau", "PQ-Zertifikat", "UB Krankenkasse"]}
    with _gaql([row]):
        kept = assets.update_structured_snippet(
            config, customer_id="1", asset_id="7", values=["SOKA-Bau", "PQ-Zertifikat", "A1-Bescheinigung"])
        explicit = assets.update_structured_snippet(
            config, customer_id="1", asset_id="7", header="Typen", values=["A", "B", "C"])
    assert kept["changes"]["header"] == "Typen" and explicit["changes"]["header"] == "Typen"

    # Even a header outside the table is kept when left unchanged: Google stores it.
    legacy = {**row, "asset.structured_snippet_asset.header": "Sorten"}
    with _gaql([legacy]):
        result = assets.update_structured_snippet(config, customer_id="1", asset_id="7", values=["A", "B", "C"])
        changed = assets.update_structured_snippet(
            config, customer_id="1", asset_id="7", header="Arten", values=["A", "B", "C"])
    assert result["changes"]["header"] == "Sorten"
    assert "'Arten' is not one of" in changed["details"][0]


# ---------------------------------------------------------------------------
# Start and end dates on callouts and sitelinks (#137)
# ---------------------------------------------------------------------------


def test_callout_drafts_carry_their_dates_to_every_asset(config):
    preview = assets.draft_callouts(config, customer_id="1", campaign_id="1001", callouts=["Xmas Sale", "Gift Wrap"],
                                    start_date="2099-12-01", end_date="2099-12-26")
    assert preview["changes"]["start_date"] == "2099-12-01" and preview["changes"]["end_date"] == "2099-12-26"
    assert "warnings" not in preview

    client = _Client()
    assets._apply_create_callouts(client, "1", preview["changes"])
    created = [op.asset_operation.create.callout_asset for op in client.ads.operations[:2]]
    assert [(c.start_date, c.end_date) for c in created] == [("2099-12-01", "2099-12-26")] * 2

    undated = assets.draft_callouts(config, customer_id="1", campaign_id="1001", callouts=["Free Shipping"])
    assert "start_date" not in undated["changes"] and "end_date" not in undated["changes"]


@pytest.mark.parametrize("dates,needle", [
    ({"start_date": "01.12.2099"}, "start_date '01.12.2099' must be a date YYYY-MM-DD"),
    ({"end_date": "2099-02-30"}, "end_date '2099-02-30' must be a date YYYY-MM-DD"),
    ({"start_date": "2099-12-26", "end_date": "2099-12-01"}, "end_date 2099-12-01 is before start_date 2099-12-26"),
])
def test_callout_drafts_refuse_bad_dates(config, dates, needle):
    result = assets.draft_callouts(config, customer_id="1", campaign_id="1001", callouts=["Xmas Sale"], **dates)
    assert needle in result["details"][0]


def test_an_end_date_in_the_past_is_warned_about(config):
    preview = assets.draft_callouts(config, customer_id="1", campaign_id="1001", callouts=["Xmas Sale"],
                                    end_date="2020-12-26")
    assert "in the past" in preview["warnings"][0]


def _callout_rows(**over):
    return [{"asset.id": 7, "asset.type": "CALLOUT", "asset.callout_asset.callout_text": "Xmas Sale",
             "asset.callout_asset.start_date": "2099-12-01", "asset.callout_asset.end_date": "2099-12-26", **over}]


def test_callout_edit_sets_and_clears_dates_without_the_text(config):
    with _gaql(_callout_rows()):
        moved = assets.update_callout(config, customer_id="1", asset_id="7", end_date="2099-12-31")
        cleared = assets.update_callout(config, customer_id="1", asset_id="7", clear_fields=["start_date"])
        inverted = assets.update_callout(config, customer_id="1", asset_id="7", start_date="2099-12-27")
        both = assets.update_callout(config, customer_id="1", asset_id="7", end_date="2099-12-31",
                                     clear_fields=["end_date"])
        unknown = assets.update_callout(config, customer_id="1", asset_id="7", clear_fields=["callout_text"])
        same = assets.update_callout(config, customer_id="1", asset_id="7", end_date="2099-12-26")
    assert moved["changes"] == {"asset_id": "7", "end_date": "2099-12-31", "previous": {"end_date": "2099-12-26"}}
    assert cleared["changes"] == {"asset_id": "7", "start_date": "", "previous": {"start_date": "2099-12-01"}}
    assert "end_date 2099-12-26 is before start_date 2099-12-27" in inverted["details"][0]
    assert "both set and in clear_fields" in both["details"][0]
    assert "clear_fields takes start_date and/or end_date" in unknown["details"][0]
    assert "nothing to change" in same["error"]
    assert "No changes specified" in assets.update_callout(config, customer_id="1", asset_id="7")["details"][0]


def test_callout_apply_masks_a_cleared_date_and_pins_what_it_changes():
    changes = {"asset_id": "7", "start_date": "", "end_date": "2099-12-31",
               "previous": {"start_date": "2099-12-01", "end_date": "2099-12-26"}}
    client = _Client(rows=[_row(callout_text="Xmas Sale", start_date="2099-12-01", end_date="2099-12-26")])
    assets._apply_update_callout(client, "1", changes)
    op = client.assets.operations[0]
    assert list(op.update_mask.paths) == ["callout_asset.start_date", "callout_asset.end_date"]
    assert (op.update.callout_asset.start_date, op.update.callout_asset.end_date) == ("", "2099-12-31")

    edited_meanwhile = _Client(rows=[_row(start_date="2099-12-01", end_date="2099-12-20")])
    with pytest.raises(RuntimeError, match="end_date"):
        assets._apply_update_callout(edited_meanwhile, "1", changes)


def test_sitelink_drafts_take_dates_per_link(config):
    links = [{"link_text": "Xmas Deals", "final_url": "https://example.com/xmas",
              "start_date": "2099-12-01", "end_date": "2099-12-26"},
             {"link_text": "Pricing", "final_url": "https://example.com/pricing"}]
    with patch("adloop.ads.write._validate_urls", return_value=({}, {})):
        preview = write.draft_sitelinks(config, customer_id="1", campaign_id="1001", sitelinks=links)
        bad = write.draft_sitelinks(config, customer_id="1", campaign_id="1001",
                                    sitelinks=[{**links[0], "end_date": "2099-11-01"}])
    drafted = preview["changes"]["sitelinks"]
    assert (drafted[0]["start_date"], drafted[0]["end_date"]) == ("2099-12-01", "2099-12-26")
    assert "start_date" not in drafted[1]
    assert "Sitelink 1: end_date 2099-11-01 is before start_date 2099-12-01" in bad["details"][0]

    client = _Client()
    write._apply_create_sitelinks(client, "1", preview["changes"])
    created = [op.asset_operation.create.sitelink_asset for op in client.ads.operations[:2]]
    assert [(c.start_date, c.end_date) for c in created] == [("2099-12-01", "2099-12-26"), ("", "")]


def test_sitelink_edit_sets_and_clears_dates(config):
    rows = _sitelink_rows(**{"asset.sitelink_asset.end_date": "2099-12-26"})
    with _gaql(rows):
        preview = assets.update_sitelink(config, customer_id="1", asset_id="7", start_date="2099-12-01",
                                         clear_fields=["end_date"])
    assert preview["changes"] == {"asset_id": "7", "start_date": "2099-12-01", "end_date": "",
                                  "previous": {"start_date": "", "end_date": "2099-12-26"}}
    client = _Client(rows=[_row(end_date="2099-12-26")])
    assets._apply_update_sitelink(client, "1", preview["changes"])
    op = client.assets.operations[0]
    assert list(op.update_mask.paths) == ["sitelink_asset.start_date", "sitelink_asset.end_date"]
    assert (op.update.sitelink_asset.start_date, op.update.sitelink_asset.end_date) == ("2099-12-01", "")


# ---------------------------------------------------------------------------
# Linking assets that exist to one campaign or ad group
# ---------------------------------------------------------------------------

PHONE = {"asset.id": 5, "asset.type": "CALL", "asset.name": "", "asset.call_asset.phone_number": "+49 30 1234"}
PRICES = {"asset.id": 6, "asset.type": "SITELINK", "asset.name": "", "asset.sitelink_asset.link_text": "Prices"}
BRAND = {"campaign.id": 1, "campaign.name": "Brand", "campaign.status": "PAUSED"}
GENERIC = {"campaign.id": 2, "campaign.name": "Generic", "campaign.status": "ENABLED"}
SHOES = {**BRAND, "ad_group.id": 11, "ad_group.name": "Shoes", "ad_group.status": "ENABLED"}


def _links_account(monkeypatch, *, found=(PHONE, PRICES), places=(BRAND, GENERIC), linked=(), account=(), campaign=()):
    """GAQL answers for draft_asset_links; ``linked`` are links that exist already."""
    def execute_query(_config, _cid, query):
        # Google refuses a filter on another resource's field that is not selected
        # (EXPECTED_REFERENCED_FIELD_IN_SELECT_CLAUSE, seen live on campaign_asset).
        selected, conditions = query.split(" FROM ")[0], query.split(" WHERE ")[1]
        for field in ("campaign.id", "ad_group.id", "asset.id"):
            assert field not in conditions or field in selected, query
        if "FROM asset " in query:
            return list(found)
        if "FROM customer_asset" in query:
            return [{"customer_asset.field_type": kind} for kind in account]
        if "asset.id IN" in query:
            return list(linked)
        if "FROM campaign_asset" in query:
            return [{"campaign_asset.field_type": kind} for kind in campaign]
        return list(places)

    monkeypatch.setattr("adloop.ads.gaql.execute_query", execute_query)


def _link(config, **kwargs):
    return assets.draft_asset_links(config, customer_id="1", **kwargs)


def test_existing_assets_are_linked_to_campaigns_in_one_request(config, monkeypatch):
    _links_account(monkeypatch)
    preview = _link(config, asset_ids=["5", " 6 ", "5"], campaign_ids=["1", "2"])
    assert preview["changes"]["assets"] == [
        {"asset_id": "5", "type": "CALL", "text": "+49 30 1234"}, {"asset_id": "6", "type": "SITELINK", "text": "Prices"}]
    assert preview["changes"]["campaigns"] == [
        {"campaign_id": "1", "campaign_name": "Brand"}, {"campaign_id": "2", "campaign_name": "Generic"}]
    assert "warnings" not in preview

    client = _Client()
    plan = preview_store.get_plan(preview["plan_id"])
    result = write._dispatch_ads_plan(client, "1", plan)
    created = [op.campaign_asset_operation.create for op in client.ads.operations]
    kinds = client.enums.AssetFieldTypeEnum
    assert [(link.campaign, link.asset, link.field_type) for link in created] == [
        ("customers/1/campaigns/1", "customers/1/assets/5", kinds.CALL),
        ("customers/1/campaigns/1", "customers/1/assets/6", kinds.SITELINK),
        ("customers/1/campaigns/2", "customers/1/assets/5", kinds.CALL),
        ("customers/1/campaigns/2", "customers/1/assets/6", kinds.SITELINK),
    ]
    assert result == {"links": ["res/campaign_asset_result"] * 4}


def test_ad_group_links_name_the_campaign(config, monkeypatch):
    _links_account(monkeypatch, places=[SHOES])
    preview = _link(config, asset_ids=["5"], ad_group_ids=["11"])
    assert preview["changes"]["ad_groups"] == [
        {"ad_group_id": "11", "ad_group_name": "Shoes", "campaign_name": "Brand"}]
    client = _Client()
    result = write._dispatch_ads_plan(client, "1", preview_store.get_plan(preview["plan_id"]))
    [operation] = client.ads.operations
    assert operation.ad_group_asset_operation.create.ad_group == "customers/1/ad_groups/11"
    assert result == {"links": ["res/ad_group_asset_result"]}


def test_links_that_exist_are_left_alone_and_named(config, monkeypatch):
    paused = {"campaign.id": 1, "asset.id": 5, "campaign_asset.field_type": "CALL", "campaign_asset.status": "PAUSED"}
    _links_account(monkeypatch, linked=[paused])
    preview = _link(config, asset_ids=["5"], campaign_ids=["1", "2"])
    assert preview["changes"]["already_linked"] == ["+49 30 1234 on Brand (the link is paused)"]
    client = _Client()
    write._dispatch_ads_plan(client, "1", preview_store.get_plan(preview["plan_id"]))
    assert [op.campaign_asset_operation.create.campaign for op in client.ads.operations] == ["customers/1/campaigns/2"]


def test_nothing_left_to_link_is_an_error(config, monkeypatch):
    there = {"campaign.id": 1, "asset.id": 5, "campaign_asset.field_type": "CALL", "campaign_asset.status": "ENABLED"}
    _links_account(monkeypatch, places=[BRAND], linked=[there])
    assert _link(config, asset_ids=["5"], campaign_ids=["1"])["error"] == (
        "Nothing to link: already there. +49 30 1234 on Brand")


def test_what_is_linked_further_up_is_explained_per_type(config, monkeypatch):
    callout = {"asset.id": 7, "asset.type": "CALLOUT", "asset.callout_asset.callout_text": "Free returns"}
    _links_account(monkeypatch, found=[PHONE, PRICES, callout], places=[SHOES],
                   account=["CALL", "SITELINK", "SITELINK", "CALLOUT"], campaign=["CALL"])
    warnings = _link(config, asset_ids=["5", "6", "7"], ad_group_ids=["11"])["warnings"]
    by_type = {next(noun for noun in ("phone number", "sitelink", "callout") if noun in w): w for w in warnings}
    assert "1 at account level and 1 at campaign level" in by_type["phone number"]
    assert "no longer show" in by_type["phone number"]
    assert "2 at account level" in by_type["sitelink"] and "together" in by_type["sitelink"]
    assert "does not say clearly" in by_type["callout"]


@pytest.mark.parametrize("arguments, message", [
    ({"asset_ids": [], "campaign_ids": ["1"]}, "at least one asset"),
    ({"asset_ids": ["5"]}, "campaign_ids or ad_group_ids"),
    ({"asset_ids": ["5"], "campaign_ids": ["1"], "ad_group_ids": ["11"]}, "campaign_ids or ad_group_ids"),
    ({"asset_ids": ["5; DROP"], "campaign_ids": ["1"]}, "must be numeric"),
    ({"asset_ids": [str(i) for i in range(1, 102)], "campaign_ids": ["1", "2"]}, "At most 200 links"),
    ({"asset_ids": ["99"], "campaign_ids": ["1"]}, "Asset 99 was not found"),
    ({"asset_ids": ["8"], "campaign_ids": ["1"]}, "has the type IMAGE"),
    ({"asset_ids": ["5"], "campaign_ids": ["77"]}, "Campaign 77 was not found"),
    ({"asset_ids": ["5"], "campaign_ids": ["3"]}, "Campaign 3 is removed"),
])
def test_links_that_cannot_work_are_refused(config, monkeypatch, arguments, message):
    _links_account(monkeypatch, found=[PHONE, {"asset.id": 8, "asset.type": "IMAGE"}],
                   places=[BRAND, {"campaign.id": 3, "campaign.name": "Old", "campaign.status": "REMOVED"}])
    assert message in str(_link(config, **arguments)["details"])


def test_a_link_plan_without_its_links_is_not_sent():
    client = _Client()
    with pytest.raises(RuntimeError, match="Draft the links again"):
        assets._apply_link_assets(client, "1", {"assets": []})
    assert client.ads.operations is None
