"""LinkedIn Ads: config, sign-in, client and reads (no network)."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig, load_config
from adloop.linkedin_ads import auth as li_auth
from adloop.linkedin_ads import client as li_client
from adloop.linkedin_ads import read as li_read
from adloop.linkedin_ads.auth import LinkedInAdsApiError, LinkedInAdsAuthError, LinkedInCredentials


class FakeResponse:
    def __init__(self, status: int = 200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.content = json.dumps(self._payload).encode()

    def json(self):
        return self._payload


def _config(**kw) -> AdLoopConfig:
    return AdLoopConfig(linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="csecret-value", **kw))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_reads_the_linkedin_section(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "linkedin_ads:\n  client_id: abc\n  client_secret: s3cret\n"
        "  ad_account_id: urn:li:sponsoredAccount:512345\n  redirect_port: 9000\n"
    )
    cfg = load_config(str(path)).linkedin_ads
    assert (cfg.client_id, cfg.client_secret, cfg.ad_account_id, cfg.redirect_port) == (
        "abc", "s3cret", "512345", 9000)
    assert cfg.token_path == "~/.adloop/linkedin_token.json"


def test_config_refuses_a_privileged_port(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("linkedin_ads:\n  redirect_port: 80\n")
    with pytest.raises(ValueError, match="redirect_port"):
        load_config(str(path))


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------


def test_restli_values_keep_their_syntax_and_encode_urns():
    query = li_client.build_query({
        "q": "analytics",
        "dateRange": "(start:(year:2026,month:12,day:1))",
        "accounts": li_client.restli_list([li_client.urn("sponsoredAccount", "123")]),
        "search": "(" + li_client.search_values("status", ["ACTIVE", "PAUSED"]) + ")",
        "pageToken": "a b&c",
    })
    assert "dateRange=(start:(year:2026,month:12,day:1))" in query
    assert "accounts=List(urn%3Ali%3AsponsoredAccount%3A123)" in query
    assert "search=(status:(values:List(ACTIVE,PAUSED)))" in query
    assert "pageToken=a%20b%26c" in query


def test_urn_helpers():
    assert li_client.urn("sponsoredCampaign", "7") == "urn:li:sponsoredCampaign:7"
    assert li_client.urn("sponsoredCampaign", "urn:li:sponsoredCampaign:7") == "urn:li:sponsoredCampaign:7"
    assert li_client.urn_id("urn:li:sponsoredCampaign:7") == "7"


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def test_no_sign_in_says_how_to_sign_in():
    with pytest.raises(LinkedInAdsAuthError) as err:
        LinkedInCredentials(client_id="cid")
    assert err.value.error_code == "missing_token"


def test_a_fresh_access_token_is_used_without_a_refresh(monkeypatch):
    monkeypatch.setattr(li_auth, "_post_form", lambda *a: pytest.fail("no refresh expected"))
    creds = LinkedInCredentials(client_id="cid", access_token="tok", expires_at=time.time() + 3600)
    assert creds.token() == "tok"


def test_an_expired_token_is_renewed_and_persisted(monkeypatch):
    calls = []

    def post(url, data):
        calls.append((url, data))
        return 200, {"access_token": "new", "expires_in": 5184000, "refresh_token_expires_in": 1000}

    monkeypatch.setattr(li_auth, "_post_form", post)
    stored = []

    class Creds(LinkedInCredentials):
        def persist(self, s):
            stored.append(s)

    creds = Creds(client_id="cid", client_secret="sec", refresh_token="rt", access_token="old", expires_at=0)
    assert creds.token() == "new"
    assert calls[0][1]["grant_type"] == "refresh_token"
    assert creds.refresh_token == "rt"  # LinkedIn kept the refresh token
    assert stored and stored[0]["access_token"] == "new"
    assert creds.refresh_expires_at > time.time()


def test_an_expired_token_without_refresh_token_asks_for_a_new_sign_in():
    creds = LinkedInCredentials(client_id="cid", client_secret="s", access_token="old", expires_at=0)
    with pytest.raises(LinkedInAdsAuthError) as err:
        creds.token()
    assert err.value.error_code == "expired"


def test_a_refused_refresh_redacts_secrets(monkeypatch):
    monkeypatch.setattr(li_auth, "_post_form", lambda *a: (400, {
        "error": "invalid_grant", "error_description": "refresh token rt-secret-123 expired"}))
    creds = LinkedInCredentials(client_id="cid", client_secret="sec", refresh_token="rt-secret-123")
    with pytest.raises(LinkedInAdsAuthError) as err:
        creds.token()
    assert err.value.error_code == "invalid_grant"
    assert "rt-secret-123" not in str(err.value)


def test_local_credentials_read_the_token_file(tmp_path):
    li_auth.reset_credentials_cache()
    token = tmp_path / "li.json"
    token.write_text(json.dumps({"access_token": "a", "expires_at": time.time() + 999, "refresh_token": "r"}))
    creds = li_auth.local_credentials(_config(token_path=str(token)))
    assert creds.token() == "a"
    li_auth.reset_credentials_cache()


def test_missing_scopes():
    assert li_auth.missing_scopes("r_ads,r_ads_reporting,rw_ads") == []
    assert li_auth.missing_scopes("r_ads r_basicprofile") == ["r_ads_reporting", "rw_ads"]


def test_browser_login_stores_the_tokens(tmp_path, monkeypatch):
    li_auth.reset_credentials_cache()
    seen = {}

    def post(url, data):
        seen.update(data)
        return 200, {"access_token": "at", "expires_in": 100, "refresh_token": "rt",
                     "refresh_token_expires_in": 200, "scope": "r_ads,r_ads_reporting,rw_ads"}

    monkeypatch.setattr(li_auth, "_post_form", post)
    opened = []

    def listen(uri, state):
        return {"code": "the-code", "state": state}

    config = _config(token_path=str(tmp_path / "t.json"), redirect_port=8765)
    path = li_auth.browser_login(config, say=lambda _m: None, open_browser=opened.append, listen=listen)
    stored = json.loads(path.read_text())
    assert stored["refresh_token"] == "rt" and stored["access_token"] == "at"
    query = parse_qs(urlsplit(opened[0]).query)
    assert query["redirect_uri"] == ["http://localhost:8765/callback"]
    assert query["scope"] == ["r_ads r_ads_reporting rw_ads"]
    assert seen["code"] == "the-code" and seen["redirect_uri"] == "http://localhost:8765/callback"


def test_browser_login_refuses_a_forged_state(tmp_path, monkeypatch):
    monkeypatch.setattr(li_auth, "_post_form", lambda *a: pytest.fail("no exchange expected"))
    config = _config(token_path=str(tmp_path / "t.json"))
    with pytest.raises(LinkedInAdsAuthError) as err:
        li_auth.browser_login(config, say=lambda _m: None, open_browser=lambda _u: None,
                              listen=lambda uri, state: {"code": "c", "state": "other"})
    assert err.value.error_code == "state_mismatch"


def test_browser_login_refuses_a_token_without_the_ads_scopes(tmp_path, monkeypatch):
    monkeypatch.setattr(li_auth, "_post_form", lambda *a: (200, {"access_token": "a", "scope": "r_basicprofile"}))
    config = _config(token_path=str(tmp_path / "t.json"))
    with pytest.raises(LinkedInAdsAuthError) as err:
        li_auth.browser_login(config, say=lambda _m: None, open_browser=lambda _u: None,
                              listen=lambda uri, state: {"code": "c", "state": state})
    assert err.value.error_code == "missing_scope"
    assert not (tmp_path / "t.json").exists()


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class _Creds:
    def __init__(self):
        self.tokens = ["t1", "t2"]
        self.refresh_token = "refresh-secret"
        self.invalidated = 0

    def token(self):
        return self.tokens[min(self.invalidated, 1)]

    def invalidate(self):
        self.invalidated += 1


@pytest.fixture
def creds(monkeypatch):
    c = _Creds()
    monkeypatch.setattr(li_client, "_credentials", lambda config: c)
    return c


def test_li_get_sends_the_version_headers(monkeypatch, creds):
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, headers=headers)
        return FakeResponse(200, {"elements": []})

    monkeypatch.setattr("requests.get", get)
    li_client.li_get(_config(), "adAccounts", {"q": "search"}, finder=True)
    assert seen["url"] == "https://api.linkedin.com/rest/adAccounts?q=search"
    assert seen["headers"]["Linkedin-Version"] == li_client.DEFAULT_API_VERSION
    assert seen["headers"]["X-Restli-Protocol-Version"] == "2.0.0"
    assert seen["headers"]["X-RestLi-Method"] == "FINDER"
    assert seen["headers"]["Authorization"] == "Bearer t1"


def test_li_get_renews_the_token_once_on_401(monkeypatch, creds):
    answers = [FakeResponse(401, {"message": "expired"}), FakeResponse(200, {"ok": True})]
    monkeypatch.setattr("requests.get", lambda url, headers, timeout: answers.pop(0))
    assert li_client.li_get(_config(), "me") == {"ok": True}
    assert creds.invalidated == 1


def test_li_get_gives_up_after_a_second_401(monkeypatch, creds):
    monkeypatch.setattr("requests.get", lambda url, headers, timeout: FakeResponse(401, {"message": "no"}))
    with pytest.raises(LinkedInAdsAuthError):
        li_client.li_get(_config(), "me")


def test_li_get_reports_rate_limits(monkeypatch, creds):
    monkeypatch.setattr("requests.get", lambda url, headers, timeout: FakeResponse(
        429, {"message": "Resource level throttle limit"}, {"Retry-After": "60"}))
    with pytest.raises(LinkedInAdsApiError) as err:
        li_client.li_get(_config(), "adAnalytics")
    assert err.value.status == 429 and err.value.retry_after == 60


def test_li_get_scrubs_tokens_from_errors(monkeypatch, creds):
    monkeypatch.setattr("requests.get", lambda url, headers, timeout: FakeResponse(
        403, {"code": "ACCESS_DENIED", "message": "token t1 and refresh-secret rejected"}))
    with pytest.raises(LinkedInAdsApiError) as err:
        li_client.li_get(_config(), "adAccounts/1")
    assert "refresh-secret" not in str(err.value)
    assert err.value.code == "ACCESS_DENIED"


def test_paged_follows_the_page_token(monkeypatch):
    pages = [{"elements": [{"id": 1}], "metadata": {"nextPageToken": "n2"}}, {"elements": [{"id": 2}]}]
    seen = []

    def li_get(config, path, params, finder=False):
        seen.append(params.get("pageToken"))
        return pages.pop(0)

    monkeypatch.setattr(li_client, "li_get", li_get)
    assert [e["id"] for e in li_client.paged(_config(), "x", {"q": "search"})] == [1, 2]
    assert seen == [None, "n2"]


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


ACCOUNT = {"id": 512345, "name": "AdLoop", "currency": "EUR", "status": "ACTIVE", "type": "BUSINESS",
           "test": False, "reference": "urn:li:organization:147129196"}
GROUPS = [{"id": 11, "name": "Always on", "status": "ACTIVE", "servingStatuses": ["RUNNABLE"],
           "runSchedule": {"start": 1765000000000}}]
CAMPAIGNS = [
    {"id": 21, "name": "Agencies DACH", "status": "ACTIVE", "campaignGroup": "urn:li:sponsoredCampaignGroup:11",
     "type": "SPONSORED_UPDATES", "objectiveType": "WEBSITE_CONVERSIONS", "costType": "CPC",
     "dailyBudget": {"amount": "50.00", "currencyCode": "EUR"}, "unitCost": {"amount": "8.5", "currencyCode": "EUR"},
     "offsiteDeliveryEnabled": True, "servingStatuses": ["RUNNABLE"]},
    {"id": 22, "name": "Founders", "status": "ACTIVE", "campaignGroup": "urn:li:sponsoredCampaignGroup:11",
     "servingStatuses": ["ACCOUNT_SERVING_HOLD"]},
]


@pytest.fixture
def api(monkeypatch):
    calls = []

    def fake_get(config, path, params=None, finder=False):
        calls.append((path, params or {}))
        if path == "adAccounts/512345":
            return ACCOUNT
        if path == "adAccountUsers":
            return {"elements": [{"account": "urn:li:sponsoredAccount:512345", "role": "ACCOUNT_MANAGER"}]}
        if path == "adAccounts":
            assert params.get("q") == "search"
            return {"elements": [ACCOUNT]}
        if path.endswith("adCampaignGroups"):
            return {"elements": GROUPS}
        if path.endswith("adCampaigns"):
            return {"elements": CAMPAIGNS}
        if path.endswith("/creatives"):
            return {"elements": [{"id": "urn:li:sponsoredCreative:31", "campaign": "urn:li:sponsoredCampaign:21",
                                  "intendedStatus": "ACTIVE", "review": {"status": "REJECTED"},
                                  "content": {"standardUpdateAd": {"reference": "urn:li:share:9"}}}]}
        if path == "adAnalytics":
            return {"elements": [
                {"pivotValues": ["urn:li:sponsoredCampaign:21"], "impressions": 1000, "clicks": 20,
                 "costInLocalCurrency": "100.5", "externalWebsiteConversions": 2, "oneClickLeads": 0},
                {"pivotValues": ["urn:li:sponsoredCampaign:22"], "impressions": 500, "clicks": 5,
                 "costInLocalCurrency": "40", "externalWebsiteConversions": 0},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(li_read, "li_get", fake_get)
    monkeypatch.setattr(li_client, "li_get", fake_get)
    return calls


def test_list_accounts_joins_the_member_role(api):
    result = li_read.list_linkedin_ad_accounts(_config())
    assert result["accounts"][0]["ad_account_id"] == "512345"
    assert result["accounts"][0]["role"] == "ACCOUNT_MANAGER"
    assert result["accounts"][0]["currency"] == "EUR"


def test_account_id_is_required(api):
    with pytest.raises(ValueError, match="ad_account_id is required"):
        li_read.get_linkedin_campaigns(_config())


def test_campaigns_have_names_budgets_and_insights(api):
    result = li_read.get_linkedin_campaigns(_config(ad_account_id="512345"))
    first = result["campaigns"][0]
    assert first["campaign_group_name"] == "Always on"
    assert first["daily_budget"] == 50.0 and first["bid"] == 8.5
    assert any("cannot serve" in i and "Founders" in i for i in result["insights"])
    assert any("Audience Network" in i for i in result["insights"])


def test_creatives_flag_rejections(api):
    result = li_read.get_linkedin_creatives(_config(ad_account_id="512345"))
    assert result["creatives"][0]["creative_id"] == "31"
    assert result["creatives"][0]["campaign_name"] == "Agencies DACH"
    assert result["creatives"][0]["content_reference"] == "urn:li:share:9"
    assert any("rejected" in i for i in result["insights"])


def test_performance_joins_names_and_flags_spend_without_conversions(api):
    result = li_read.get_linkedin_performance(
        _config(ad_account_id="512345"), date_range_start="2026-11-01", date_range_end="2026-11-30")
    rows = result["rows"]
    assert rows[0]["campaign_name"] == "Agencies DACH"
    assert rows[0]["spend"] == 100.5 and rows[0]["cpa"] == 50.25
    assert result["totals"]["spend"] == 140.5 and result["currency"] == "EUR"
    assert any("Founders" in i for i in result["insights"])
    path, params = next(c for c in api if c[0] == "adAnalytics")
    assert params["pivot"] == "CAMPAIGN" and params["timeGranularity"] == "ALL"
    assert params["accounts"] == "List(urn%3Ali%3AsponsoredAccount%3A512345)"
    assert params["dateRange"] == "(start:(year:2026,month:11,day:1),end:(year:2026,month:11,day:30))"


def test_performance_narrowed_to_a_campaign_uses_the_campaign_facet(api):
    li_read.get_linkedin_performance(_config(ad_account_id="512345"), level="creative", campaign_id="21",
                                     date_range_start="2026-11-01", date_range_end="2026-11-30")
    _, params = next(c for c in api if c[0] == "adAnalytics")
    assert "accounts" not in params
    assert params["campaigns"] == "List(urn%3Ali%3AsponsoredCampaign%3A21)"


def test_performance_rejects_unknown_levels_and_future_dates(api):
    with pytest.raises(ValueError, match="level"):
        li_read.get_linkedin_performance(_config(ad_account_id="512345"), level="keyword")
    with pytest.raises(ValueError, match="future"):
        li_read.get_linkedin_performance(_config(ad_account_id="512345"), date_range_end="2999-01-01")


def test_spend_without_any_tracking_says_so(monkeypatch, api):
    original = li_read.li_get

    def no_conversions(config, path, params=None, finder=False):
        if path == "adAnalytics":
            return {"elements": [{"pivotValues": ["urn:li:sponsoredCampaign:21"], "impressions": 10,
                                  "clicks": 1, "costInLocalCurrency": "5"}]}
        return original(config, path, params, finder)

    monkeypatch.setattr(li_read, "li_get", no_conversions)
    result = li_read.get_linkedin_performance(_config(ad_account_id="512345"),
                                              date_range_start="2026-11-01", date_range_end="2026-11-02")
    assert any("Insight Tag" in i for i in result["insights"])
    assert not result.get("zero_conversion_spenders")


# ---------------------------------------------------------------------------
# Server errors
# ---------------------------------------------------------------------------


def test_structured_errors_give_linkedin_hints():
    from adloop.server import _structured_error

    auth = _structured_error("x", LinkedInAdsAuthError("expired", error_code="expired"))
    assert auth["auth_error"] == "LINKEDIN_ADS_EXPIRED" and "linkedin-login" in auth["hint"]
    limited = _structured_error("x", LinkedInAdsApiError("slow down", status=429, retry_after=30))
    assert limited["auth_error"] == "LINKEDIN_ADS_RATE_LIMITED" and limited["retry_after"] == 30
    denied = _structured_error("x", LinkedInAdsApiError("no", status=403, code="ACCESS_DENIED"))
    assert "role" in denied["hint"]
