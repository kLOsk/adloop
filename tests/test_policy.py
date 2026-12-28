"""Google Ads policy findings and exception requests (ads/policy.py)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v25.common.types import policy as P
from google.ads.googleads.v25.errors.types import errors as E

from adloop.ads import policy, write
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from tests.test_ads_write import _FakeClient, _FakePathService

CID = "1234567890"
GROUP = "200364807525"
# conftest.py replaces it for every test; these need the real test run.
VALIDATE_WITH_GOOGLE = write._validate_with_google
RSA = {
    "ad_group_id": GROUP, "final_url": "https://example.com",
    "headlines": [{"text": t} for t in ("Call 030 1234567", "Second headline", "Third headline")],
    "descriptions": [{"text": "First description"}, {"text": "Second description"}],
}


def keyword_error(index, text, name="pharma", exemptible=True):
    return E.GoogleAdsError(
        error_code=E.ErrorCode(policy_violation_error="POLICY_ERROR"),
        message="A policy was violated. See PolicyViolationDetails for more detail.",
        trigger={"string_value": text},
        location={"field_path_elements": [{"field_name": "operations", "index": index}]},
        details=E.ErrorDetails(policy_violation_details=E.PolicyViolationDetails(
            external_policy_name="Healthcare and medicines",
            external_policy_description="Some healthcare content needs a certificate.",
            key=P.PolicyViolationKey(policy_name=name, violating_text=text), is_exemptible=exemptible,
        )),
    )


def ad_error(*topics):
    return E.GoogleAdsError(
        error_code=E.ErrorCode(policy_finding_error="POLICY_FINDING"),
        message="The resource has been disapproved since the policy summary includes policy topics of type PROHIBITED.",
        location={"field_path_elements": [{"field_name": "operations", "index": 0}]},
        details=E.ErrorDetails(policy_finding_details=E.PolicyFindingDetails(policy_topic_entries=[
            P.PolicyTopicEntry(topic=topic, type_="PROHIBITED", evidences=[{"text_list": {"texts": texts}}])
            for topic, texts in topics
        ])),
    )


def failure(*errors):
    return GoogleAdsException(None, None, E.GoogleAdsFailure(errors=list(errors)), "req1")


class _Google:
    """Refuses with ``errors_for(operation)`` until the request carries the matching exceptions."""

    def __init__(self, errors_for):
        self.errors_for = errors_for
        self.requests: list[SimpleNamespace] = []

    def _mutate(self, request=None, customer_id=None, operations=None):
        operations = list(request.operations if request is not None else operations)
        self.requests.append(SimpleNamespace(
            operations=operations, validate_only=bool(request is not None and request.validate_only)))
        errors = [e for i, o in enumerate(operations) for e in self.errors_for(i, o)]
        if errors:
            raise failure(*errors)
        return SimpleNamespace(results=[
            SimpleNamespace(resource_name=f"customers/{CID}/x/{i}") for i, _ in enumerate(operations)
        ], partial_failure_error=None)

    mutate_ad_group_criteria = mutate_ad_group_ads = mutate_ads = _mutate

    def ad_path(self, customer_id, ad_id):
        return f"customers/{customer_id}/ads/{ad_id}"


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(require_dry_run=False, log_file=str(tmp_path / "audit.log")),
    )


@pytest.fixture
def google(monkeypatch):
    """Connect the whole confirm_and_apply path to a stand-in for Google."""
    def connect(errors_for):
        service = _Google(errors_for)
        client = _FakeClient({
            "AdGroupCriterionService": service, "AdGroupAdService": service, "AdService": service,
            "AdGroupService": _FakePathService("adGroups"),
        })
        monkeypatch.setattr("adloop.ads.client.get_ads_client", lambda *_a, **_k: client)
        return service

    monkeypatch.setattr(write, "_validate_urls", lambda urls, timeout=10: ({u: None for u in urls}, {}))
    monkeypatch.setattr(write, "_check_broad_match_safety", lambda *_a: [])
    monkeypatch.setattr(write, "_validate_with_google", VALIDATE_WITH_GOOGLE)
    return connect


def _keywords(config, *texts):
    return write.draft_keywords(config, customer_id=CID, ad_group_id=GROUP,
                                keywords=[{"text": t, "match_type": "EXACT"} for t in texts])["plan_id"]


def _rsa(config):
    changes = dict(RSA)
    plan = preview_store.ChangePlan(
        operation="create_responsive_search_ad", entity_type="ad", customer_id=CID, changes=changes)
    preview_store.store_plan(plan)
    return plan.plan_id


def _exempt(operation):
    return {(k.policy_name, k.violating_text) for k in operation.exempt_policy_violation_keys}


def _refuse_keywords(**names):
    """Refuse these keyword texts (``_`` for a space) until each finding is exempted."""
    def errors_for(index, operation):
        text = operation.create.keyword.text
        wanted = names.get(text.replace(" ", "_"))
        return [keyword_error(index, text, name=n) for n in wanted or [] if (n, text) not in _exempt(operation)]
    return errors_for


class TestFindings:
    def test_a_keyword_finding_in_plain_fields(self):
        [finding] = policy.policy_findings(failure(keyword_error(2, "ketamine therapy")))
        assert finding == {
            "policy": "Healthcare and medicines", "text": "ketamine therapy",
            "description": "Some healthcare content needs a certificate.",
            "exception_possible": True, "policy_name": "pharma", "operation_index": 2,
        }

    def test_the_first_keyword_has_an_index_too(self):
        [finding] = policy.policy_findings(failure(keyword_error(0, "x")))
        assert finding["operation_index"] == 0

    def test_an_ad_finding_names_topic_effect_words_and_limits(self):
        entry = P.PolicyTopicEntry(
            topic="HEALTH", type_="LIMITED",
            evidences=[{"text_list": {"texts": ["pills", "pills"]}}, {"website_list": {"websites": ["example.com"]}},
                       {"destination_not_working": {"expanded_url": "https://example.com/x", "http_error_code": 404}},
                       {"destination_mismatch": {"url_types": ["FINAL_URL"]}}],
            constraints=[{"certificate_missing_in_country_list": {"total_targeted_countries": 1}},
                         {"country_constraint_list": {"total_targeted_countries": 1}}],
        )
        error = E.GoogleAdsError(details=E.ErrorDetails(
            policy_finding_details=E.PolicyFindingDetails(policy_topic_entries=[entry])))
        assert policy.policy_findings(failure(error)) == [{
            "policy": "HEALTH", "effect": "LIMITED",
            "text": "pills, example.com, https://example.com/x (HTTP 404)",
            "limits": ["a Google certificate is missing", "not allowed in some countries"],
        }]

    @pytest.mark.parametrize("exc", [ValueError("x"), failure(E.GoogleAdsError(message="Not found"))])
    def test_other_errors_have_none(self, exc):
        assert policy.policy_findings(exc) == []

    def test_the_error_text_names_policy_and_words(self):
        text = write._extract_error_message(failure(ad_error(("PHONE_NUMBER_IN_AD_TEXT", ["030 1234567"]))))
        assert "policy: PHONE_NUMBER_IN_AD_TEXT, text: 030 1234567" in text
        text = write._extract_error_message(failure(keyword_error(0, "ketamine", exemptible=False)))
        assert "no exception possible" in text


class TestRefusal:
    def test_a_refused_test_run_shows_the_findings_and_the_way_out(self, config, google):
        google(_refuse_keywords(ketamine_therapy=["pharma"]))
        plan_id = _keywords(config, "dentist", "ketamine therapy")
        result = write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)

        assert result["status"] == "DRY_RUN_FAILED"
        [finding] = result["policy_findings"]
        assert finding["text"] == "ketamine therapy" and finding["exception_possible"] is True
        assert "policy_name" not in finding and "operation_index" not in finding
        assert f"draft_policy_exception(plan_id='{plan_id}')" in result["policy_next_step"]
        assert "change them first" in result["policy_next_step"]

    def test_a_refused_apply_does_too(self, config, google):
        google(_refuse_keywords(ketamine=["pharma"]))
        result = write.confirm_and_apply(config, plan_id=_keywords(config, "ketamine"), dry_run=False)
        assert result["policy_findings"][0]["text"] == "ketamine"

    def test_no_exception_is_offered_where_google_allows_none(self, config, google):
        google(lambda i, _o: [keyword_error(i, "guns", exemptible=False)])
        plan_id = _keywords(config, "guns")
        result = write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        assert "draft_policy_exception" not in result["policy_next_step"]

        refused = policy.draft_policy_exception(config, plan_id=plan_id)
        assert refused["error"] == "Google allows no exception for part of this change"
        assert "'guns'" in refused["details"][0]

    def test_other_refusals_carry_no_policy_fields(self, config, google):
        google(lambda _i, _o: [E.GoogleAdsError(message="Ad group not found")])
        result = write.confirm_and_apply(config, plan_id=_keywords(config, "dentist"), dry_run=True)
        assert result["status"] == "DRY_RUN_FAILED"
        assert "policy_findings" not in result and "policy_next_step" not in result


class TestExceptionForKeywords:
    def _refused(self, config, google, **names):
        service = google(_refuse_keywords(**names))
        plan_id = _keywords(config, "dentist", *(n.replace("_", " ") for n in names))
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        return service, plan_id

    def test_only_a_refused_plan_qualifies(self, config, google):
        google(lambda _i, _o: [])
        assert "No pending plan" in policy.draft_policy_exception(config, plan_id="nope")["error"]
        untested = _keywords(config, "dentist")
        assert "has not refused" in policy.draft_policy_exception(config, plan_id=untested)["error"]

    def test_the_new_plan_shows_the_request_and_needs_a_double_confirmation(self, config, google):
        _, plan_id = self._refused(config, google, ketamine_therapy=["pharma"])
        preview = policy.draft_policy_exception(config, plan_id=plan_id)

        assert preview["plan_id"] != plan_id
        assert preview["operation"] == "add_keywords"
        assert next(iter(preview["changes"])) == "policy_exceptions"
        assert preview["changes"]["policy_exceptions"] == [
            {"keyword": "ketamine therapy", "policy": "Healthcare and medicines", "text": "ketamine therapy"}]
        assert [k["text"] for k in preview["changes"]["keywords"]] == ["dentist", "ketamine therapy"]
        assert preview["requires_double_confirm"] is True
        assert "does not show it at first" in " ".join(preview["warnings"])

    def test_only_the_refused_keyword_carries_the_key(self, config, google):
        service, plan_id = self._refused(config, google, ketamine_therapy=["pharma"])
        exception = policy.draft_policy_exception(config, plan_id=plan_id)["plan_id"]

        assert write.confirm_and_apply(config, plan_id=exception, dry_run=True)["status"] == "DRY_RUN_SUCCESS"
        assert write.confirm_and_apply(config, plan_id=exception, dry_run=False)["status"] == "APPLIED"
        tested, applied = service.requests[-2:]
        assert (tested.validate_only, applied.validate_only) == (True, False)
        for request in (tested, applied):
            assert [_exempt(o) for o in request.operations] == [set(), {("pharma", "ketamine therapy")}]

    def test_a_second_finding_is_added_to_the_first(self, config, google):
        """Google can name another policy once the first is exempted."""
        def errors_for(index, operation):
            text = operation.create.keyword.text
            for name in ("pharma", "clinic"):
                if (name, text) not in _exempt(operation):
                    return [keyword_error(index, text, name=name)]
            return []

        service = google(errors_for)
        plan_id = _keywords(config, "ketamine")
        for _ in range(2):
            assert write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)["status"] == "DRY_RUN_FAILED"
            plan_id = policy.draft_policy_exception(config, plan_id=plan_id)["plan_id"]
        assert write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)["status"] == "DRY_RUN_SUCCESS"
        assert _exempt(service.requests[-1].operations[0]) == {("pharma", "ketamine"), ("clinic", "ketamine")}

    def test_a_plan_google_accepts_later_no_longer_qualifies(self, config, google):
        service, plan_id = self._refused(config, google, ketamine=["pharma"])
        service.errors_for = lambda _i, _o: []
        assert write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)["status"] == "DRY_RUN_SUCCESS"
        assert "has not refused" in policy.draft_policy_exception(config, plan_id=plan_id)["error"]

    def test_an_error_of_another_kind_clears_the_findings_as_well(self, config, google):
        service, plan_id = self._refused(config, google, ketamine=["pharma"])
        service.errors_for = lambda _i, _o: [E.GoogleAdsError(message="Ad group not found")]
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        assert "has not refused" in policy.draft_policy_exception(config, plan_id=plan_id)["error"]

    def test_a_finding_without_its_keyword_is_not_guessed(self, config, google):
        error = keyword_error(0, "ketamine")
        error.location = None
        google(lambda i, _o: [error] if i == 0 else [])
        plan_id = _keywords(config, "dentist", "ketamine")
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        assert "did not say which keyword" in policy.draft_policy_exception(config, plan_id=plan_id)["error"]


class TestExceptionForAds:
    def _errors(self, _index, operation):
        if "PHONE_NUMBER_IN_AD_TEXT" in operation.policy_validation_parameter.ignorable_policy_topics:
            return []
        return [ad_error(("PHONE_NUMBER_IN_AD_TEXT", ["030 1234567"]))]

    def test_a_new_ad_carries_the_topics_google_named(self, config, google):
        service = google(self._errors)
        plan_id = _rsa(config)
        assert write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)["status"] == "DRY_RUN_FAILED"
        preview = policy.draft_policy_exception(config, plan_id=plan_id)
        assert preview["changes"]["policy_exceptions"] == [
            {"policy": "PHONE_NUMBER_IN_AD_TEXT", "text": "030 1234567"}]
        assert "does not say in advance" in " ".join(preview["warnings"])

        assert write.confirm_and_apply(config, plan_id=preview["plan_id"], dry_run=True)["status"] == "DRY_RUN_SUCCESS"
        [operation] = service.requests[-1].operations
        assert list(operation.policy_validation_parameter.ignorable_policy_topics) == ["PHONE_NUMBER_IN_AD_TEXT"]

    def test_a_changed_ad_carries_them_too(self):
        service = _Google(self._errors)
        client = _FakeClient({"AdService": service})
        changes = {"ad_id": "77", "final_url": "https://example.com/new",
                   "policy_exemption": {"topics": ["PHONE_NUMBER_IN_AD_TEXT"]}}
        write._apply_update_rsa(client, CID, changes)
        [operation] = service.requests[-1].operations
        assert list(operation.policy_validation_parameter.ignorable_policy_topics) == ["PHONE_NUMBER_IN_AD_TEXT"]

    def test_a_finding_that_stays_is_refused_again(self, config, google):
        """Some topics accept no exception; the test run says so."""
        google(lambda _i, _o: [ad_error(("DESTINATION_NOT_WORKING", []))])
        plan_id = _rsa(config)
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        exception = policy.draft_policy_exception(config, plan_id=plan_id)["plan_id"]
        assert write.confirm_and_apply(config, plan_id=exception, dry_run=True)["status"] == "DRY_RUN_FAILED"


class TestLimits:
    def test_other_changes_get_the_findings_but_no_exception(self, config):
        plan = preview_store.ChangePlan(
            operation="create_ad_group", entity_type="ad_group", customer_id=CID,
            changes={"keywords": [{"text": "ketamine", "match_type": "EXACT"}]},
            policy_refusal=policy.policy_findings(failure(keyword_error(1, "ketamine"))),
        )
        preview_store.store_plan(plan)
        assert "draft_keywords afterwards" in policy.refusal_fields(plan)["policy_next_step"]
        assert "only be asked for" in policy.draft_policy_exception(config, plan_id=plan.plan_id)["error"]

    @pytest.mark.parametrize("blocked", ["request_policy_exception", "add_keywords"])
    def test_a_blocked_operation_stops_the_draft(self, config, google, blocked):
        google(_refuse_keywords(ketamine=["pharma"]))
        plan_id = _keywords(config, "ketamine")
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        config.safety.blocked_operations = [blocked]
        assert "blocked" in policy.draft_policy_exception(config, plan_id=plan_id)["error"]

    def test_blocking_it_later_stops_the_apply_of_the_request_only(self, config, google):
        service = google(_refuse_keywords(ketamine=["pharma"]))
        plan_id = _keywords(config, "ketamine")
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        exception = policy.draft_policy_exception(config, plan_id=plan_id)["plan_id"]
        config.safety.blocked_operations = ["request_policy_exception"]
        sent = len(service.requests)
        assert write.confirm_and_apply(config, plan_id=exception, dry_run=False)["status"] == "BLOCKED"
        assert len(service.requests) == sent
        assert write.confirm_and_apply(config, plan_id=_keywords(config, "ketamine"), dry_run=True)["status"] == "DRY_RUN_FAILED"

    def test_the_change_log_keeps_what_was_asked_for(self, config, google):
        google(_refuse_keywords(ketamine=["pharma"]))
        plan_id = _keywords(config, "ketamine")
        write.confirm_and_apply(config, plan_id=plan_id, dry_run=True)
        exception = policy.draft_policy_exception(config, plan_id=plan_id)["plan_id"]
        write.confirm_and_apply(config, plan_id=exception, dry_run=False)
        entry = json.loads(open(config.safety.log_file).read().splitlines()[-1])
        assert entry["changes"]["policy_exceptions"][0]["policy"] == "Healthcare and medicines"
