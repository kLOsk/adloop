"""Meta Ads: config, token sign-in, client and reads (no network).

A fake Graph API answers at the ``requests`` level, so every test sees the
real URLs, headers and parameters.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import stat
import time
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import adloop.auth as adloop_auth
from adloop import runtime, server
from adloop.config import AdLoopConfig, MetaAdsConfig, load_config
from adloop.meta_ads import auth as meta_auth
from adloop.meta_ads import client as meta_client
from adloop.meta_ads import read as meta_read
from adloop.meta_ads.auth import MetaAdsApiError, MetaAdsAuthError, MetaCredentials

TOKEN = "EAAtest0token1secret2value3"
APP_SECRET = "0123456789abcdef-app-secret"
WRITING = {"pause_meta_entity", "enable_meta_entity", "update_meta_campaign", "update_meta_ad_set",
           "draft_meta_campaign", "draft_meta_ad_set", "draft_meta_ad", "update_meta_ad_set_audience", "update_meta_ad",
           "copy_meta_entity", "draft_meta_budget_increase", "draft_meta_audience", "draft_meta_custom_conversion",
           "draft_meta_ab_test", "end_meta_ab_test", "end_meta_budget_increase"}
WINDOW = {"date_range_start": "2026-11-01", "date_range_end": "2026-11-30"}


class FakeResponse:
    def __init__(self, payload=None, status: int = 200, headers=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.content = json.dumps(self._payload).encode()

    def json(self):
        return self._payload


def graph_error(code: int, message: str = "Nope", *, subcode: int = 0, status: int = 400, headers=None, **more):
    return FakeResponse({"error": {"message": message, "type": "OAuthException", "code": code,
                                   "error_subcode": subcode, "fbtrace_id": "TrAcE", **more}}, status, headers)


class FakeGraph:
    """Answers by path. A route is a payload, a response, a function of the
    parameters, or a list of those used one after the other."""

    def __init__(self):
        self.routes: dict[tuple[str, str], object] = {}
        self.calls: list[dict] = []

    def on(self, path: str, answer, method: str = "GET"):
        self.routes[(method, path)] = answer

    def _answer(self, method, url, params, headers, **options):
        assert options["allow_redirects"] is False and options["timeout"]
        assert url.startswith("https://graph.facebook.com/v27.0/"), url
        path = url.removeprefix("https://graph.facebook.com/v27.0/")
        self.calls.append({"method": method, "url": url, "path": path, "params": dict(params or {}),
                           "headers": headers})
        answer = self.routes.get((method, path))
        if isinstance(answer, list):
            answer = answer.pop(0)
        if callable(answer):
            answer = answer(dict(params or {}))
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise AssertionError(f"unexpected {method} {path}")
        return answer if isinstance(answer, FakeResponse) else FakeResponse(answer)

    def get(self, url, params=None, headers=None, **options):
        return self._answer("GET", url, params, headers, **options)

    def post(self, url, data=None, headers=None, **options):
        return self._answer("POST", url, data, headers, **options)

    def params(self, path: str, index: int = 0) -> dict:
        return [c for c in self.calls if c["path"] == path][index]["params"]


def account(**kw):
    return {"id": "act_100", "account_id": "100", "name": "Shop", "currency": "EUR",
            "timezone_name": "Europe/Berlin", "account_status": 1, "spend_cap": "0", **kw}


@pytest.fixture
def graph(monkeypatch):
    fake = FakeGraph()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(meta_client.time, "sleep", lambda _s: None)
    monkeypatch.setattr(meta_read, "_today", lambda _zone: (date(2026, 12, 25), "Europe/Berlin"))
    fake.on("act_100", account())
    return fake


def store_token(config: AdLoopConfig, **data):
    path = meta_auth._token_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"access_token": TOKEN, **data}))
    return path


@pytest.fixture
def config():
    cfg = AdLoopConfig(meta_ads=MetaAdsConfig(ad_account_id="100", app_id="55", app_secret=APP_SECRET))
    store_token(cfg)
    return cfg


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_reads_the_meta_section(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("meta_ads:\n  app_id: 55\n  app_secret: s3cret\n  ad_account_id: act_100\n  api_version: v28.0\n")
    cfg = load_config(str(path)).meta_ads
    assert (cfg.app_id, cfg.app_secret, cfg.ad_account_id, cfg.api_version) == ("55", "s3cret", "100", "v28.0")
    assert cfg.token_path == "~/.adloop/meta_token.json"


def test_api_version_default_and_override():
    assert meta_client.api_version(AdLoopConfig()) == "v27.0"
    assert meta_client.api_version(AdLoopConfig(meta_ads=MetaAdsConfig(api_version="28.0"))) == "v28.0"
    with pytest.raises(ValueError, match="api_version"):
        meta_client.api_version(AdLoopConfig(meta_ads=MetaAdsConfig(api_version="v27.0/../me")))


def test_a_second_wizard_run_keeps_the_platforms_it_does_not_ask_about():
    import yaml

    from adloop import cli

    old = {"meta_ads": {"ad_account_id": "100", "app_secret": 'qu"ote\\'}, "linkedin_ads": {"client_id": "li"}}
    kept = cli._kept_sections(lambda section, key, fallback="": str(old.get(section, {}).get(key, fallback)))
    text = cli._generate_config_yaml(
        project_id="p", credentials_path="", property_id="", developer_token="", customer_id="",
        login_customer_id="", max_daily_budget=50, require_dry_run=True, kept_sections=kept)
    written = yaml.safe_load(text)
    assert written["meta_ads"] == old["meta_ads"] and written["linkedin_ads"] == {"client_id": "li"}
    assert "microsoft_ads" not in written and written["safety"]["max_daily_budget"] == 50


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def test_no_token_says_how_to_get_one():
    with pytest.raises(MetaAdsAuthError) as err:
        meta_auth.local_credentials(AdLoopConfig())
    assert err.value.error_code == "missing_token" and "meta-login" in str(err.value)


def test_the_proof_is_the_hmac_of_the_token():
    creds = MetaCredentials(access_token=TOKEN, app_secret=APP_SECRET)
    assert creds.proof() == hmac.new(APP_SECRET.encode(), TOKEN.encode(), hashlib.sha256).hexdigest()
    assert MetaCredentials(access_token=TOKEN).proof() == ""


def test_an_expired_token_is_not_sent():
    with pytest.raises(MetaAdsAuthError) as err:
        MetaCredentials(access_token=TOKEN, expires_at=time.time() - 1).token()
    assert err.value.error_code == "expired"


def test_the_warning_comes_in_the_last_days_only():
    def note(days):
        return MetaCredentials(access_token=TOKEN, expires_at=time.time() + days * 86400).expiry_note()

    assert MetaCredentials(access_token=TOKEN).expiry_note() is None  # a system user token
    assert note(30) is None
    assert "expires in 3 days" in note(2.5)
    assert "expires in 1 day " in note(0.5)


def test_a_new_login_takes_effect_without_a_restart(config):
    assert meta_auth.local_credentials(config).token() == TOKEN
    store_token(config, access_token="EAAanother")
    assert meta_auth.local_credentials(config).token() == "EAAanother"


@pytest.mark.parametrize("content", ["not json", "[]", "{}"])
def test_a_broken_token_file_asks_for_a_new_login(config, content):
    meta_auth._token_path(config).write_text(content)
    with pytest.raises(MetaAdsAuthError) as err:
        meta_auth.local_credentials(config)
    assert err.value.error_code == "missing_token"


def login(config, answer="1", token=TOKEN):
    lines: list[str] = []
    path = meta_auth.token_login(config, say=lines.append, ask=lambda _q: answer, ask_token=lambda _q: f" {token}\n")
    return path, "\n".join(lines)


def test_login_stores_a_system_user_token_for_its_owner_only(graph):
    config = AdLoopConfig()
    graph.on("me/permissions", {"data": [{"permission": "ads_read", "status": "granted"}]})
    graph.on("me/adaccounts", {"data": [account(name="Shop\x1b[31m")]})
    path, said = login(config)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = json.loads(path.read_text())
    assert stored == {"access_token": TOKEN, "expires_at": 0.0, "kind": "system_user"}
    assert "100" in said and "ad_account_id" in said
    assert "\x1b" not in said and TOKEN not in said


def test_login_exchanges_a_user_token_when_the_app_is_known(graph):
    config = AdLoopConfig(meta_ads=MetaAdsConfig(app_id="55", app_secret=APP_SECRET))
    graph.on("oauth/access_token", {"access_token": "EAAlonglivedtokenvalue", "expires_in": 5184000}, "POST")
    graph.on("me/permissions", {"data": []})
    graph.on("me/adaccounts", {"data": []})
    path, said = login(config, answer="3")
    stored = json.loads(path.read_text())
    assert stored["access_token"] == "EAAlonglivedtokenvalue" and stored["kind"] == "user"
    assert stored["expires_at"] == pytest.approx(time.time() + 5184000, abs=60)
    assert "expires on" in said and "reaches no ad account" in said
    exchange = next(c for c in graph.calls if c["path"] == "oauth/access_token")
    assert exchange["params"]["fb_exchange_token"] == TOKEN
    assert TOKEN not in exchange["url"] and APP_SECRET not in exchange["url"]



def test_login_keeps_a_user_token_meta_does_not_exchange(graph):
    config = AdLoopConfig(meta_ads=MetaAdsConfig(app_id="55", app_secret=APP_SECRET))
    graph.on("oauth/access_token", graph_error(100, f"Bad token {TOKEN}"), "POST")
    graph.on("me/permissions", graph_error(100))
    graph.on("me/adaccounts", {"data": [account()]})
    path, said = login(config, answer="3")
    assert json.loads(path.read_text())["access_token"] == TOKEN
    assert "hour or two" in said and TOKEN not in said


@pytest.mark.parametrize(("routes", "code"), [
    ({"me/permissions": {"data": [{"permission": "pages_show_list", "status": "granted"}]}}, "missing_scope"),
    ({"me/permissions": {"data": []}, "me/adaccounts": graph_error(200)}, "check_failed"),
    ({"me/permissions": graph_error(190, status=401)}, "invalid_token"),
])
def test_login_stores_nothing_when_the_token_cannot_read(graph, routes, code):
    config = AdLoopConfig()
    for path, answer in routes.items():
        graph.on(path, answer)
    with pytest.raises(MetaAdsAuthError) as err:
        login(config)
    assert err.value.error_code == code
    assert not meta_auth._token_path(config).exists()


@pytest.mark.parametrize("token", ["", "two words", "tökenvalue"])
def test_login_refuses_what_is_no_token(graph, token):
    with pytest.raises(MetaAdsAuthError):
        login(AdLoopConfig(), token=token)
    assert not graph.calls


def test_the_command_reads_the_token_from_a_hidden_prompt(graph, monkeypatch, capsys):
    import getpass

    import adloop

    graph.on("me/permissions", {"data": []})
    graph.on("me/adaccounts", {"data": [account()]})
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: TOKEN)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    monkeypatch.setattr(adloop.sys, "argv", ["adloop", "meta-login"])
    adloop.main()
    out = capsys.readouterr().out
    assert "Token saved" in out and TOKEN not in out


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def test_the_token_travels_in_the_header_only(graph, config):
    graph.on("act_100/campaigns", {"data": []})
    meta_read.get_meta_campaigns(config)
    assert graph.calls
    for call in graph.calls:
        assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in call["url"] and TOKEN not in json.dumps(call["params"])
        assert APP_SECRET not in json.dumps(call["params"])
        assert call["params"]["appsecret_proof"] == meta_auth.appsecret_proof(TOKEN, APP_SECRET)


def test_no_proof_without_an_app_secret(graph):
    config = AdLoopConfig(meta_ads=MetaAdsConfig(ad_account_id="100"))
    store_token(config)
    graph.on("act_100/campaigns", {"data": []})
    meta_read.get_meta_campaigns(config)
    assert all("appsecret_proof" not in c["params"] for c in graph.calls)


def test_paging_never_requests_metas_own_next_link(graph, config):
    link = f"https://graph.facebook.com/v27.0/x/y?access_token={TOKEN}&limit=2&after="
    graph.on("x/y", [
        {"data": [{"id": 1}], "paging": {"cursors": {"after": "c1"}, "next": link + "c1"}},
        # Some edges name the cursor in the link only.
        {"data": [{"id": 2}], "paging": {"next": link + "c2"}},
        {"data": [{"id": 3}], "paging": {"cursors": {"after": "c3"}}},
    ])
    assert [r["id"] for r in meta_client.paged(config, "x/y", {"fields": "id"}, limit=2)] == [1, 2, 3]
    assert [c["params"].get("after") for c in graph.calls] == [None, "c1", "c2"]
    assert all(TOKEN not in c["url"] + json.dumps(c["params"]) for c in graph.calls)


def test_a_cursor_that_does_not_move_ends_the_list(graph, config):
    graph.on("x/y", lambda _p: {"data": [{"id": 1}], "paging": {"cursors": {"after": "same"}, "next": "https://n"}})
    assert len(list(meta_client.paged(config, "x/y", {}, limit=2))) == 2


def test_a_page_that_is_too_large_is_read_in_smaller_ones(graph, config):
    def answer(params):
        if int(params["limit"]) > 50:
            return graph_error(1, "Please reduce the amount of data you're asking for, then retry your request",
                               status=500)
        return {"data": [{"id": 1}]}

    graph.on("x/y", answer)
    assert len(list(meta_client.paged(config, "x/y", {}, limit=200))) == 1
    assert [c["params"]["limit"] for c in graph.calls] == ["200", "100", "50"]


def test_reading_stops_at_the_row_limit(graph, config):
    def answer(params):
        page = int(params.get("after") or 0)
        return {"data": [{"id": page * 2 + k} for k in range(2)],
                "paging": {"cursors": {"after": str(page + 1)}, "next": "https://n"}}

    graph.on("x/y", answer)
    found = meta_client.read_rows(config, "x/y", {}, fields=("id",), max_rows=5)
    assert len(found.rows) == 5 and found.truncated
    assert len(graph.calls) == 3


def test_a_field_the_api_does_not_know_is_left_out(graph, config):
    def answer(params):
        if "novelty" in params["fields"]:
            return graph_error(100, "(#100) Tried accessing nonexisting field (novelty) on node type (AdSet)")
        return {"data": [{"id": "1"}]}

    graph.on("x/y", answer)
    found = meta_client.read_rows(config, "x/y", {}, fields=("id",), optional=("novelty", "issues_info"))
    assert found.refused_fields == ["novelty"]
    assert graph.calls[-1]["params"]["fields"] == "id,issues_info"


def test_a_required_field_that_fails_is_an_error(graph, config):
    graph.on("x/y", graph_error(100, "(#100) id is wrong"))
    with pytest.raises(MetaAdsApiError):
        meta_client.read_rows(config, "x/y", {}, fields=("id",), optional=("issues_info",))


@pytest.mark.parametrize(("response", "kind"), [
    (graph_error(17, "User request limit reached"), "rate_limited"),
    (graph_error(80000, "Too many calls"), "rate_limited"),
    (graph_error(80004, "Too many calls"), "rate_limited"),
    (graph_error(4, subcode=1504022), "rate_limited"),
    (FakeResponse({}, 429), "rate_limited"),
    (graph_error(100, subcode=1487534), "too_much_data"),
    (graph_error(200, "Ad account owner has NOT grant ads_read permission", status=403), "permission"),
    (graph_error(294), "permission"),
    (graph_error(100, "Unsupported get request", subcode=33), "not_found"),
    (graph_error(3018, "The start date of the time range cannot be beyond 37 months"), "invalid_request"),
    (graph_error(2, status=500), "temporary"),
    (FakeResponse({}, 502), "temporary"),
    (graph_error(2635, "You are calling a deprecated version"), "version"),
])
def test_error_kinds(graph, config, response, kind):
    graph.on("x", response)
    with pytest.raises(MetaAdsApiError) as err:
        meta_client.meta_get(config, "x")
    assert err.value.kind == kind
    assert len(graph.calls) == 1  # nothing is retried


@pytest.mark.parametrize(("response", "code"), [
    (graph_error(190, "Session has expired", subcode=463, status=401), "expired"),
    (graph_error(190, "Malformed access token", status=400), "invalid_token"),
    (graph_error(100, "Invalid appsecret_proof provided in the API argument"), "wrong_app_secret"),
])
def test_token_errors(graph, config, response, code):
    graph.on("x", response)
    with pytest.raises(MetaAdsAuthError) as err:
        meta_client.meta_get(config, "x")
    assert err.value.error_code == code


class NotedCredentials(MetaCredentials):
    """What a credentials provider does with a token that no longer works."""

    def __init__(self, **kwargs):
        super().__init__(access_token=TOKEN, app_secret=APP_SECRET, **kwargs)
        self.noted: list[MetaAdsAuthError] = []

    def rejected(self, error):
        self.noted.append(error)


@pytest.mark.parametrize("response", [
    graph_error(190, "Error validating access token: Session has expired", subcode=463),
    graph_error(190, "The user has not authorized application 1", status=401),
    graph_error(102, "Session key invalid"),
])
def test_a_refused_token_is_reported_once_and_still_raised(graph, config, response):
    graph.on("x", response)
    creds = NotedCredentials()
    with pytest.raises(MetaAdsAuthError) as err:
        meta_client.meta_get(config, "x", credentials=creds)
    assert creds.noted == [err.value] and TOKEN not in str(err.value)


def test_a_token_past_its_end_is_reported_without_a_request(graph, config):
    creds = NotedCredentials(expires_at=time.time() - 1)
    with pytest.raises(MetaAdsAuthError):
        meta_client.meta_get(config, "x", credentials=creds)
    assert [e.error_code for e in creds.noted] == ["expired"] and not graph.calls


@pytest.mark.parametrize("response", [
    graph_error(100, "Invalid appsecret_proof provided in the API argument"),
    graph_error(200, "Permission denied", status=403), graph_error(17, "Rate limit"),
    graph_error(2, "Service temporarily unavailable", status=500), requests.ConnectionError("down"),
    requests.Timeout("slow"),
])
def test_other_errors_say_nothing_about_the_token(graph, config, response):
    graph.on("x", response)
    creds = NotedCredentials()
    with pytest.raises((MetaAdsAuthError, MetaAdsApiError)):
        meta_client.meta_get(config, "x", credentials=creds)
    assert not creds.noted


def test_a_failure_while_reporting_never_replaces_metas_error(graph, config):
    class Broken(NotedCredentials):
        def rejected(self, error):
            raise RuntimeError("the database is down")

    graph.on("x", graph_error(190, "Malformed access token"))
    with pytest.raises(MetaAdsAuthError) as err:
        meta_client.meta_get(config, "x", credentials=Broken())
    assert err.value.error_code == "invalid_token" and "Malformed" in str(err.value)
    assert "database" not in f"{err.value}{err.value.__cause__}{err.value.__context__}"


def test_errors_never_show_a_secret(graph, config):
    proof = meta_auth.appsecret_proof(TOKEN, APP_SECRET)
    graph.on("x", graph_error(100, f"token {TOKEN} proof {proof} secret {APP_SECRET} other EAAsomebodyelses1234567890"))
    with pytest.raises(MetaAdsApiError) as err:
        meta_client.meta_get(config, "x")
    for secret in (TOKEN, proof, APP_SECRET, "EAAsomebodyelses"):
        assert secret not in str(err.value)


def test_a_connection_error_does_not_show_the_url(graph, config):
    graph.on("x", requests.ConnectionError("https://graph.facebook.com/x?appsecret_proof=abc failed"))
    with pytest.raises(MetaAdsApiError) as err:
        meta_client.meta_get(config, "x")
    assert "appsecret_proof" not in str(err.value) and "ConnectionError" in str(err.value)


@pytest.mark.parametrize(("headers", "seconds"), [
    ({"X-Business-Use-Case-Usage": json.dumps({"9": [{"type": "ads_insights", "estimated_time_to_regain_access": 5},
                                                     {"estimated_time_to_regain_access": 0}]})}, 300),
    ({"X-Ad-Account-Usage": json.dumps({"acc_id_util_pct": 100, "reset_time_duration": 90})}, 90),
    ({"X-Business-Use-Case-Usage": "not json"}, None),
    ({}, None),
])
def test_the_wait_comes_from_metas_usage_headers(graph, config, headers, seconds):
    graph.on("x", graph_error(80004, headers=headers))
    with pytest.raises(MetaAdsApiError) as err:
        meta_client.meta_get(config, "x")
    assert err.value.retry_after == seconds


# ---------------------------------------------------------------------------
# Accounts and structure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "currency", "expected"), [
    ("5000", "EUR", 50.0), ("5000", "JPY", 5000.0), ("5000", "HUF", 5000.0), (1250, "usd", 12.5),
    ("0", "EUR", 0.0), (None, "EUR", None), ("", "EUR", None),
])
def test_budgets_come_in_the_smallest_unit(raw, currency, expected):
    assert meta_read.from_minor(raw, currency) == expected


def test_accounts_say_why_one_cannot_deliver(graph, config):
    graph.on("me/adaccounts", {"data": [
        account(account_id="200", name="Blocked", account_status=2, disable_reason=1),
        account(spend_cap="100000"),
    ]})
    result = meta_read.list_meta_ad_accounts(config)
    first, second = result["accounts"]
    assert first["ad_account_id"] == "100" and first["account_spending_limit"] == 1000.0
    assert second["status"] == "DISABLED" and second["disable_reason"] == "ADS_INTEGRITY_POLICY"
    assert any("Blocked (DISABLED)" in i for i in result["insights"])


@pytest.mark.parametrize("value", ["abc", "100/../me", "１００"])
def test_ids_are_digits(graph, config, value):
    with pytest.raises(ValueError, match="number"):
        meta_read.get_meta_campaigns(config, ad_account_id=value)
    with pytest.raises(ValueError, match="digits"):
        meta_read.get_meta_ads(config, campaign_id=value)
    assert not graph.calls


def test_an_account_is_needed(graph):
    with pytest.raises(ValueError, match="list_meta_ad_accounts"):
        meta_read.get_meta_campaigns(AdLoopConfig())


def campaign(**kw):
    return {"id": "1", "name": "Sale", "status": "ACTIVE", "effective_status": "ACTIVE",
            "objective": "OUTCOME_SALES", "daily_budget": "2500", "special_ad_categories": [], **kw}


def test_campaigns_show_budgets_and_problems(graph, config):
    graph.on("act_100/campaigns", {"data": [
        campaign(budget_remaining="1200"),
        campaign(id="2", name="Split", daily_budget="0", lifetime_budget=None),
        campaign(id="3", name="Stuck", effective_status="WITH_ISSUES",
                 issues_info=[{"error_summary": "Payment failed"}]),
        campaign(id="4", name="Old", stop_time="2026-12-01T00:00:00+0100"),
        campaign(id="5", name="Gone", effective_status="ARCHIVED"),
    ]})
    result = meta_read.get_meta_campaigns(config, ad_account_id="act_100")
    rows = {r["name"]: r for r in result["campaigns"]}
    assert rows["Sale"]["daily_budget"] == 25.0 and rows["Sale"]["budget_remaining"] == 12.0
    assert rows["Sale"]["budget_level"] == "campaign"
    assert rows["Split"]["budget_level"] == "ad_set" and rows["Split"]["daily_budget"] is None
    assert "Gone" not in rows and result["total"] == 4
    assert any("Stuck (Payment failed)" in i for i in result["insights"])
    assert any("past their end date: Old" in i for i in result["insights"])
    assert "effective_status" not in graph.params("act_100/campaigns")


def test_archived_campaigns_are_asked_for_by_status(graph, config):
    graph.on("act_100/campaigns", {"data": [campaign(effective_status="ARCHIVED")]})
    assert meta_read.get_meta_campaigns(config, include_archived=True)["total"] == 1
    assert "ARCHIVED" in json.loads(graph.params("act_100/campaigns")["effective_status"])


def test_a_long_list_is_cut_and_says_so(graph, config, monkeypatch):
    monkeypatch.setattr(meta_client, "MAX_LIST_ROWS", 2)
    graph.on("act_100/campaigns", {"data": [campaign(id=str(k)) for k in range(3)]})
    found = meta_client.read_rows(config, "act_100/campaigns", {}, fields=("id",), max_rows=2)
    assert found.truncated
    monkeypatch.setattr(meta_read, "read_rows", lambda *a, **k: found)
    result = meta_read.get_meta_campaigns(config)
    assert result["truncated"] is True and result["total"] == 2 and "more" in result["truncated_note"]


def ad_set(**kw):
    return {
        "id": "11", "name": "Women DACH", "campaign_id": "1", "status": "ACTIVE", "effective_status": "ACTIVE",
        "optimization_goal": "OFFSITE_CONVERSIONS", "bid_amount": 900, "daily_budget": "3000",
        "promoted_object": {"pixel_id": "7", "custom_event_type": "PURCHASE"},
        "attribution_spec": [{"event_type": "CLICK_THROUGH", "window_days": 7},
                             {"event_type": "VIEW_THROUGH", "window_days": 1}],
        "learning_stage_info": {"status": "LEARNING"},
        "targeting": {"geo_locations": {"countries": ["DE", "AT"]}, "age_min": 25, "age_max": 65, "genders": [2],
                      "flexible_spec": [{"interests": [{"id": "9", "name": "Yoga"}]}],
                      "excluded_custom_audiences": [{"id": "8", "name": "Buyers"}],
                      "targeting_automation": {"advantage_audience": 1}},
        **kw,
    }


def test_ad_sets_that_share_their_budget_do_not_look_used_up(graph, config):
    """Meta reports 0 left for each of them and keeps the rest on the campaign."""
    sharing = {"is_adset_budget_sharing_enabled": True}
    graph.on("act_100/adsets", {"data": [
        ad_set(budget_remaining="0", campaign=sharing), ad_set(id="12", name="Alone", budget_remaining="0")]})
    graph.on("act_100/campaigns", {"data": [campaign(daily_budget="0", budget_remaining="1600", **sharing)]})
    shared, alone = meta_read.get_meta_ad_sets(config)["ad_sets"]
    assert shared["budget_remaining"] is None and "get_meta_campaigns" in shared["shares_budget"]
    assert alone["budget_remaining"] == 0.0 and "shares_budget" not in alone
    (row,) = meta_read.get_meta_campaigns(config)["campaigns"]
    assert row["budget_remaining"] == 16.0 and row["ad_sets_share_budget"] is True


def test_the_window_for_delivery_is_not_passed_off_as_the_one_for_results(graph, config):
    """Meta allows an ad set that optimizes for clicks 1-day click only, while
    its results are counted with 7-day click and 1-day view."""
    clicks = {"optimization_goal": "LANDING_PAGE_VIEWS", "promoted_object": None}
    graph.on("act_100/adsets", {"data": [
        ad_set(attribution_spec=[{"event_type": "CLICK_THROUGH", "window_days": 1}], **clicks),
        ad_set(id="12", attribution_spec=None, **clicks)]})
    result = meta_read.get_meta_ad_sets(config)
    assert [r["optimization_window"] for r in result["ad_sets"]] == ["1-day click", None]
    assert not any("attribution_setting" in r for r in result["ad_sets"])
    assert "get_meta_performance" in result["note"]


def test_ad_sets_in_words(graph, config):
    graph.on("act_100/adsets", {"data": [ad_set(), ad_set(id="12", name="No budget", daily_budget="0",
                                                          learning_stage_info={"status": "FAIL"}, targeting=None)]})
    result = meta_read.get_meta_ad_sets(config)
    row, other = result["ad_sets"]
    assert row["daily_budget"] == 30.0 and row["bid"] == 9.0 and row["conversion_event"] == "PURCHASE"
    assert row["optimization_window"] == "7-day click, 1-day view"
    assert row["targeting_summary"] == (
        "Locations: DE, AT. Age 25 to 65+. Only women. Interests and behaviors: Yoga. "
        "Placements: chosen by Meta. Excluding: Buyers.")
    assert "targeting" not in row
    assert other["budget_level"] == "campaign" and other["targeting_summary"] is None
    text = " ".join(result["insights"])
    assert "learning phase: Women DACH" in text and "learning limited" in text and "Advantage+" in text


def test_every_kind_of_place_is_named():
    summary = meta_read.targeting_summary({"geo_locations": {
        "location_types": ["home"],
        "medium_geo_areas": [{"key": "2790125", "name": "Westchester County", "country": "US"}],
        "custom_locations": [{"address_string": "Marienplatz, Munich", "radius": 10}],
    }})
    assert summary == "Locations: Westchester County; Marienplatz, Munich. Placements: chosen by Meta."


def test_a_campaign_of_another_account_is_refused(graph, config):
    graph.on("77", {"id": "77", "account_id": "999"})
    for call in (
        lambda: meta_read.get_meta_ad_sets(config, campaign_id="77"),
        lambda: meta_read.get_meta_ads(config, ad_set_id="77"),
        lambda: meta_read.get_meta_performance(config, level="ad", campaign_id="77"),
    ):
        with pytest.raises(ValueError, match="does not belong to ad account 100"):
            call()
    assert {c["path"] for c in graph.calls} == {"act_100", "77"}


def ad(**kw):
    return {"id": "21", "name": "Video A", "campaign_id": "1", "adset_id": "11", "status": "ACTIVE",
            "effective_status": "ACTIVE", **kw}


def test_ads_say_why_meta_rejected_them(graph, config):
    graph.on("act_100/ads", {"data": [
        ad(effective_status="DISAPPROVED", ad_review_feedback={"global": {"Before and after": "Not allowed"}}),
        ad(id="22", name="Video B", effective_status="PENDING_REVIEW"),
    ]})
    result = meta_read.get_meta_ads(config)
    assert result["ads"][0]["review_feedback"] == ["Before and after: Not allowed"]
    assert "creative" not in result["ads"][0]
    assert "creative" not in graph.params("act_100/ads")["fields"]
    assert any("Video A (Before and after: Not allowed)" in i for i in result["insights"])
    assert any("in review: Video B" in i for i in result["insights"])


def test_ad_copy_from_both_kinds_of_creative(graph, config):
    graph.on("act_100/ads", {"data": [
        ad(creative={"id": "31", "object_type": "SHARE", "body": "Buy now", "object_story_spec": {"link_data": {
            "message": "Buy now", "name": "Winter sale", "link": "https://shop.example/x",
            "call_to_action": {"type": "SHOP_NOW"}}}}),
        ad(id="22", creative={"id": "32", "asset_feed_spec": {
            "bodies": [{"text": "One"}, {"text": "Two"}], "titles": [{"text": "T" * 900}],
            "link_urls": [{"website_url": "https://shop.example/y"}], "call_to_action_types": ["LEARN_MORE"]}}),
    ]})
    first, second = (a["creative"] for a in meta_read.get_meta_ads(config, include_copy=True)["ads"])
    assert first["primary_texts"] == ["Buy now"] and first["headlines"] == ["Winter sale"]
    assert first["links"] == ["https://shop.example/x"] and first["call_to_action"] == "SHOP_NOW"
    assert second["primary_texts"] == ["One", "Two"] and second["call_to_action"] == "LEARN_MORE"
    assert len(second["headlines"][0]) == 601 and second["links"] == ["https://shop.example/y"]


def test_ad_copy_without_access_to_the_page(graph, config):
    def answer(params):
        if "object_story_spec" in params["fields"]:
            return graph_error(10, "Requires pages_read_engagement")
        return {"data": [ad(creative={"id": "31", "body": "Buy now"})]}

    graph.on("act_100/ads", answer)
    result = meta_read.get_meta_ads(config, include_copy=True)
    assert result["ads"][0]["creative"]["primary_texts"] == ["Buy now"]
    assert any("page" in n for n in result["notes"])


# ---------------------------------------------------------------------------
# Insights
# ---------------------------------------------------------------------------


def results(kind="actions:offsite_conversion.fb_pixel_purchase", value="4"):
    return [{"indicator": kind, "values": [{"value": "99", "attribution_windows": ["1d_view"]},
                                           {"value": value, "attribution_windows": ["default"]}]}]


def insight(**kw):
    return {
        "campaign_id": "1", "campaign_name": "Sale", "impressions": "10000", "reach": "5000", "frequency": "2",
        "clicks": "300", "inline_link_clicks": "200", "spend": "100.50", "date_start": "2026-11-01",
        "date_stop": "2026-11-30", "attribution_setting": "7d_click_1d_view",
        "actions": [
            {"action_type": "omni_purchase", "value": "5"},
            {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "4"},
            {"action_type": "onsite_conversion.purchase", "value": "1"},
            {"action_type": "landing_page_view", "value": "150"},
        ],
        "action_values": [{"action_type": "omni_purchase", "value": "402.00"},
                          {"action_type": "offsite_conversion.fb_pixel_purchase", "value": "300.00"}],
        "results": results(),
        "cost_per_result": results(value="25.125"),
        **kw,
    }


def _serve(graph, rows, totals=None, *, path="act_100"):
    """Rows for the report, one row for the totals request."""
    graph.on(f"{path}/insights",
             lambda p: {"data": rows if "level" in p else [totals or insight(reach="7000", frequency="1.9")]})
    graph.on("act_100/campaigns", {"data": [{"id": "1", "effective_status": "ACTIVE"},
                                            {"id": "2", "effective_status": "PAUSED"}]})


def test_performance_counts_each_conversion_once(graph, config):
    _serve(graph, [insight()])
    result = meta_read.get_meta_performance(config, **WINDOW)
    (row,) = result["rows"]
    assert row["purchases"] == 5  # omni_purchase, not 5 + 4 + 1
    assert result["action_types"]["purchases"] == ["omni_purchase"]
    assert row["purchase_value"] == 402.0 and row["purchase_roas"] == 4.0 and row["cost_per_purchase"] == 20.1
    assert row["results"] == 4 and row["cost_per_result"] == 25.12
    assert row["result_type"] == "offsite_conversion.fb_pixel_purchase"
    assert row["leads"] == 0 and row["landing_page_views"] == 150


def test_insights_money_is_not_divided(graph):
    config = AdLoopConfig(meta_ads=MetaAdsConfig(ad_account_id="100"))
    store_token(config)
    graph.on("act_100", account(currency="JPY"))
    _serve(graph, [insight(spend="12000")])
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["rows"][0]["spend"] == 12000.0 and result["currency"] == "JPY"


def test_what_the_report_asks_for(graph, config):
    _serve(graph, [insight()])
    result = meta_read.get_meta_performance(config)
    params = graph.params("act_100/insights")
    assert json.loads(params["time_range"]) == {"since": "2026-11-25", "until": "2026-12-24"}
    assert params["level"] == "campaign" and json.loads(params["sort"]) == ["spend_descending"]
    assert params["use_unified_attribution_setting"] == "true"
    assert "time_increment" not in params and "breakdowns" not in params
    assert result["date_range"] == {"start": "2026-11-25", "end": "2026-12-24", "time_zone": "Europe/Berlin"}
    assert result["attribution_settings"] == ["7d_click_1d_view"]
    assert "separately" in result["note"]
    assert any("28 days" in n for n in result["notes"])


def test_totals_come_from_meta_not_from_adding_rows(graph, config):
    _serve(graph, [insight(), insight(campaign_id="2", campaign_name="Brand", spend="50")],
           insight(spend="150.50", reach="7000", frequency="2.86"))
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["totals"]["reach"] == 7000 and result["totals"]["spend"] == 150.5
    assert result["totals"]["currency"] == "EUR"
    assert result["rows"][1]["campaign_status"] == "PAUSED"
    assert any("paused or archived now" in i for i in result["insights"])


def test_the_account_level_needs_no_second_report(graph, config):
    graph.on("act_100/insights", {"data": [insight()]})
    result = meta_read.get_meta_performance(config, level="account", **WINDOW)
    assert result["totals"]["reach"] == 5000 and result["total_rows"] == 1
    assert len([c for c in graph.calls if c["path"] == "act_100/insights"]) == 1


def test_several_goals_have_no_single_result(graph, config):
    mixed = [*results(), *results("actions:lead", "7")]
    _serve(graph, [insight(results=mixed)])
    (row,) = meta_read.get_meta_performance(config, **WINDOW)["rows"]
    assert row["results"] is None and row["result_type"] == "several" and row["cost_per_result"] is None
    assert row["results_by_type"] == [
        {"result_type": "offsite_conversion.fb_pixel_purchase", "results": 4}, {"result_type": "lead", "results": 7}]


@pytest.mark.parametrize(("raw", "expected"), [
    ([{"indicator": "actions:lead"}], (0, "lead", None)),
    ([{"indicator": "reach", "values": [{"value": "5000"}]}], (5000, "reach", None)),
    ([{"action_type": "lead", "value": "2"}], (2, "lead", 50.25)),
    ("nonsense", (None, None, None)),
    (None, (None, None, None)),
])
def test_results_in_every_shape(raw, expected):
    row = meta_read._metrics(insight(results=raw, cost_per_result=None), {})
    assert (row["results"], row["result_type"], row["cost_per_result"]) == expected


def test_spend_without_a_result_is_flagged(graph, config):
    quiet = insight(campaign_id="2", campaign_name="Quiet", spend="40", actions=[], action_values=[],
                    results=[{"indicator": "actions:lead"}])
    _serve(graph, [insight(), quiet])
    result = meta_read.get_meta_performance(config, compact=True, **WINDOW)
    assert any("40.0 EUR without a result: Quiet" in i for i in result["insights"])
    assert [r["campaign_name"] for r in result["zero_result_spenders"]] == ["Quiet"]
    assert "rows" not in result and len(result["rows_top_spend"]) == 2


def test_no_conversions_at_all_points_at_tracking(graph, config):
    empty = insight(actions=[], action_values=[], results=None)
    _serve(graph, [empty], empty)
    insights = meta_read.get_meta_performance(config, **WINDOW)["insights"]
    assert any("Events Manager" in i for i in insights)
    assert not any("without a" in i for i in insights)


def test_no_delivery(graph, config):
    _serve(graph, [])
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["rows"] == [] and result["insights"] == ["No delivery in this window."]
    assert result["totals"]["spend"] == 0.0


def idle(**kw):
    """What Meta sends for a campaign or ad that did nothing in the window."""
    return insight(**{**dict(impressions="0", reach="0", clicks="0", inline_link_clicks="0", spend="0", actions=[],
                             action_values=[], results=results(value="0"), cost_per_result=[],
                             attribution_setting="na"), **kw})


def test_rows_without_delivery_are_left_out(graph, config):
    _serve(graph, [insight(), idle(campaign_id="2", campaign_name="Ended in 2019")])
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert [r["campaign_name"] for r in result["rows"]] == ["Sale"] and result["total_rows"] == 1
    assert any("1 row(s) without any delivery" in n for n in result["notes"])
    assert result["attribution_settings"] == ["7d_click_1d_view"]
    assert "attribution" not in " ".join(result["insights"])


def test_a_late_conversion_without_spend_stays(graph, config):
    _serve(graph, [idle(results=results(value="2"))])
    assert meta_read.get_meta_performance(config, **WINDOW)["rows"][0]["results"] == 2


def test_only_idle_rows_mean_no_delivery(graph, config):
    _serve(graph, [idle()])
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["rows"] == [] and result["insights"] == ["No delivery in this window."]
    assert result["totals"]["spend"] == 0.0


def test_a_day_per_row(graph, config):
    _serve(graph, [insight(date_start="2026-11-02"), insight(date_start="2026-11-01", spend="5")])
    result = meta_read.get_meta_performance(config, breakdown="date", **WINDOW)
    assert graph.params("act_100/insights")["time_increment"] == "1"
    assert [r["date"] for r in result["rows"]] == ["2026-11-01", "2026-11-02"]


@pytest.mark.parametrize(("breakdown", "sent"), [
    ("age", "age"), ("gender", "gender"), ("age_gender", "age,gender"), ("country", "country"),
    ("region", "region"), ("placement", "publisher_platform,platform_position"), ("device", "device_platform"),
])
def test_breakdowns(graph, config, breakdown, sent):
    dimensions = {name: "x" for name in sent.split(",")}
    _serve(graph, [insight(**dimensions)])
    result = meta_read.get_meta_performance(config, breakdown=breakdown, **WINDOW)
    assert graph.params("act_100/insights")["breakdowns"] == sent
    assert all(result["rows"][0][name] == "x" for name in dimensions)
    assert "campaign_status" not in result["rows"][0]


def test_a_region_without_conversions_is_unknown_not_zero(graph, config):
    _serve(graph, [insight(region="Bavaria", actions=[], action_values=[])])
    result = meta_read.get_meta_performance(config, breakdown="region", **WINDOW)
    assert result["rows"][0]["purchases"] is None and result["rows"][0]["leads"] is None
    assert result["totals"]["purchases"] == 5
    assert any("unknown, not zero" in n for n in result["notes"])


def test_the_audience_network_share_is_named(graph, config):
    _serve(graph, [insight(publisher_platform="audience_network", platform_position="classic", spend="25"),
                   insight(publisher_platform="instagram", platform_position="feed", spend="75")],
           insight(spend="100"))
    insights = meta_read.get_meta_performance(config, breakdown="placement", **WINDOW)["insights"]
    assert any("25% of the spend" in i and "Audience Network" in i for i in insights)


def test_ads_ranked_below_average_and_mixed_attribution(graph, config):
    _serve(graph, [
        insight(ad_id="21", ad_name="Worn", quality_ranking="BELOW_AVERAGE_10", frequency="6.2"),
        insight(ad_id="22", ad_name="Fine", quality_ranking="UNKNOWN", attribution_setting="1d_click"),
    ])
    result = meta_read.get_meta_performance(config, level="ad", **WINDOW)
    text = " ".join(result["insights"])
    assert "below average" in text and "Worn (6.2)" in text and "different attribution settings" in text
    assert "quality_ranking" not in result["rows"][1]
    assert result["rows"][0]["ad_id"] == "21"


def test_a_field_insights_does_not_know_is_reported(graph, config):
    def answer(params):
        if "results" in params["fields"].split(","):
            return graph_error(100, "(#100) results is not valid for fields param. please check the docs")
        return {"data": [insight(results=None, cost_per_result=None)]}

    _serve(graph, [])
    graph.on("act_100/insights", answer)
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["rows"][0]["purchases"] == 5 and result["rows"][0]["results"] is None
    assert any("missing here: results" in n for n in result["notes"])


def test_a_report_too_large_for_one_request_is_prepared_by_meta(graph, config):
    _serve(graph, [])
    graph.on("act_100/insights", lambda p: graph_error(100, subcode=1487534) if "level" in p else {"data": [insight()]})
    graph.on("act_100/insights", {"report_run_id": "555"}, "POST")
    graph.on("555", [{"async_status": "Job Running"}, {"async_status": "Job Completed"}])
    graph.on("555/insights", {"data": [insight()]})
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert len(result["rows"]) == 1
    started = next(c for c in graph.calls if c["method"] == "POST")
    assert started["params"]["level"] == "campaign" and TOKEN not in json.dumps(started["params"])


def test_a_report_meta_cannot_build(graph, config):
    graph.on("act_100/insights", requests.Timeout("slow"))
    graph.on("act_100/insights", {"report_run_id": "555"}, "POST")
    graph.on("555", {"async_status": "Job Failed", "error_user_msg": "Too many rows"})
    with pytest.raises(MetaAdsApiError, match="Too many rows.*shorter date range"):
        meta_read.get_meta_performance(config, **WINDOW)


@pytest.mark.parametrize("sorted_by_meta", [True, False])
def test_a_large_report_keeps_the_rows_with_the_most_spend(graph, config, monkeypatch, sorted_by_meta):
    monkeypatch.setattr(meta_read, "MAX_REPORT_ROWS", 3)
    spends = ["9", "8", "7", "6"] if sorted_by_meta else ["1", "8", "2", "6"]
    _serve(graph, [insight(spend=s) for s in spends], insight(spend="999"))
    result = meta_read.get_meta_performance(config, **WINDOW)
    assert result["truncated"] is True and len(result["rows"]) == 3 and result["total_rows"] is None
    assert result["totals"]["spend"] == 999.0
    assert ("most spend" in result["truncated_note"]) is sorted_by_meta


def test_narrowing_to_a_campaign(graph, config):
    graph.on("1", {"id": "1", "account_id": "100"})
    _serve(graph, [insight(ad_id="21", ad_name="A")], path="1")
    result = meta_read.get_meta_performance(config, level="ad", campaign_id="1", **WINDOW)
    assert result["rows"][0]["ad_name"] == "A"


@pytest.mark.parametrize("kwargs", [
    {"level": "keyword"}, {"breakdown": "dma"}, {"level": "account", "campaign_id": "1"},
    {"level": "campaign", "ad_set_id": "11"}, {"level": "ad", "campaign_id": "1", "ad_set_id": "11"},
    {"date_range_start": "2026-12-24", "date_range_end": "2026-12-01"}, {"date_range_end": "2027-01-01"},
    {"date_range_start": "01.12.2026"}, {"date_range_start": "2023-11-24", "date_range_end": "2023-12-24"},
])
def test_wrong_arguments_are_refused_before_a_report(graph, config, kwargs):
    with pytest.raises(ValueError):
        meta_read.get_meta_performance(config, **kwargs)
    assert all(not c["path"].endswith("insights") for c in graph.calls)


def test_months_back_at_the_end_of_a_month():
    assert meta_read._months_back(date(2026, 3, 31), 13) == date(2025, 2, 28)
    assert meta_read._months_back(date(2026, 12, 25), 37) == date(2023, 11, 25)


def test_today_follows_the_accounts_time_zone():
    today, zone = meta_read._today("Pacific/Kiritimati")
    assert zone == "Pacific/Kiritimati" and today == (datetime.now(timezone.utc) + timedelta(hours=14)).date()
    assert meta_read._today("Not/AZone")[1] == "UTC" and meta_read._today(None)[1] == "UTC"


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


@pytest.fixture
def served(graph, config):
    runtime.set_default_config(config)
    yield graph
    runtime.set_default_config(None)


def test_the_meta_tools():
    names = {name for name, tags in server._TOOL_TAGS.items() if "meta_ads" in tags}
    assert names == {"list_meta_ad_accounts", "get_meta_campaigns", "get_meta_ad_sets", "get_meta_ads",
                     "get_meta_performance", "get_meta_change_history", "get_meta_conversion_setup",
                     "get_meta_audiences", "search_meta_targeting", "estimate_meta_audience",
                     "get_meta_recommendations", "list_meta_pages", "get_meta_automation", "get_meta_ab_tests", *WRITING}


@pytest.mark.asyncio
async def test_only_the_changing_tools_are_annotated_as_writing():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    names = {name for name, tags in server._TOOL_TAGS.items() if "meta_ads" in tags}
    assert {n for n in names if not tools[n].annotations.read_only_hint} == WRITING


def test_the_tools_pass_their_arguments_on(served):
    _serve(served, [insight()])
    result = server.get_meta_performance(level="campaign", compact=True, **WINDOW)
    assert result["compact"] is True and result["rows_top_spend"][0]["campaign_name"] == "Sale"


@pytest.mark.parametrize(("response", "auth_error", "hint"), [
    (graph_error(190, status=401), "META_ADS_INVALID_TOKEN", "meta-login"),
    (graph_error(17), "META_ADS_RATE_LIMITED", "do not retry"),
    (graph_error(200, status=403), "META_ADS_PERMISSION_DENIED", "assign the ad account"),
    (graph_error(100, "Invalid appsecret_proof provided"), "META_ADS_WRONG_APP_SECRET", "app_secret"),
    (graph_error(100, subcode=33), None, "get_meta_campaigns"),
])
def test_errors_come_with_a_hint(served, response, auth_error, hint):
    served.on("act_100", response)
    result = server.get_meta_campaigns()
    assert result.get("auth_error") == auth_error and hint in result["hint"]
    assert result["tool"] == "get_meta_campaigns" and TOKEN not in json.dumps(result)


def _health(monkeypatch):
    import adloop.ads.gaql as gaql
    import adloop.ga4.reports as reports

    monkeypatch.setattr(gaql, "execute_query", lambda *_a, **_k: [])
    monkeypatch.setattr(reports, "get_account_summaries", lambda _c: {"accounts": [], "total_properties": 0})
    monkeypatch.setattr(reports, "probe_data_api", lambda _c, _p: None)
    return server.health_check()


def test_health_check_names_the_account_and_the_expiry(served, config, monkeypatch):
    store_token(config, expires_at=time.time() + 2 * 86400 - 60)
    status = _health(monkeypatch)
    assert status["meta_ads"] == "ok" and status["meta_ads_account_name"] == "Shop"
    assert "expires in 2 days" in status["meta_ads_token_note"]


def test_health_check_reports_a_refused_token(served, monkeypatch):
    served.on("act_100", graph_error(190, status=401))
    status = _health(monkeypatch)
    assert status["meta_ads"] == "error" and status["meta_ads_auth_error"] == "META_ADS_INVALID_TOKEN"


def test_health_check_without_an_account_says_so(served, config, monkeypatch):
    config.meta_ads.ad_account_id = ""
    served.on("me/adaccounts", {"data": [{"id": "act_100"}]})
    status = _health(monkeypatch)
    assert status["meta_ads"] == "ok" and "meta_ads.ad_account_id" in status["meta_ads_note"]


def test_health_check_when_meta_is_not_set_up(graph, monkeypatch):
    runtime.set_default_config(AdLoopConfig())
    try:
        assert _health(monkeypatch)["meta_ads"] == "not_configured"
    finally:
        runtime.set_default_config(None)
    assert not graph.calls


def test_a_stored_token_is_enough_to_show_the_tools(config):
    assert server._meta_ads_set_up(AdLoopConfig())  # the fixture stored one in this home
    meta_auth._token_path(config).unlink()
    assert not server._meta_ads_set_up(AdLoopConfig())
    assert server._meta_ads_set_up(AdLoopConfig(meta_ads=MetaAdsConfig(ad_account_id="1")))


class TestHosted:
    @pytest.fixture
    def hosted(self, monkeypatch, config):
        monkeypatch.setattr(runtime, "_deployment_mode", "server")
        monkeypatch.setattr(runtime, "current_config", lambda: config, raising=False)
        monkeypatch.setattr(server, "current_config", lambda: config)

    def test_a_provider_without_meta_refuses_politely(self, hosted, graph, monkeypatch):
        monkeypatch.setattr(adloop_auth, "_active_provider", object())
        result = server.list_meta_ad_accounts()
        assert "does not support Meta Ads" in result["error"]
        assert server._meta_ads_configured() is False
        assert not graph.calls

    def test_the_local_token_is_never_used(self, hosted, graph):
        result = server.list_meta_ad_accounts()
        assert "error" in result and not graph.calls

    def test_the_providers_token_is_used(self, hosted, graph, monkeypatch):
        class Provider:
            def meta_ads_credentials(self, _config):
                return MetaCredentials(access_token="EAAtenanttoken000", app_secret="platform-secret")

        monkeypatch.setattr(adloop_auth, "_active_provider", Provider())
        graph.on("me/adaccounts", {"data": [account()]})
        assert server.list_meta_ad_accounts()["total"] == 1
        assert graph.calls[0]["headers"]["Authorization"] == "Bearer EAAtenanttoken000"
        assert server._meta_ads_configured() is True

    def test_hints_name_the_dashboard(self, hosted, monkeypatch):
        error = server._structured_error("x", MetaAdsAuthError("gone", error_code="expired"))
        assert "Settings → Meta Ads" in error["hint"] and "meta-login" not in error["hint"]

    @pytest.mark.parametrize("code", ["missing_client", "wrong_app_secret"])
    def test_a_deployment_without_a_working_app_asks_nobody_to_reconnect(self, hosted, code):
        error = server._structured_error("x", MetaAdsAuthError("no app", error_code=code))
        assert "not enabled" in error["hint"] and "Reconnect" not in error["hint"]


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def test_the_rules_keep_meta_apart_and_the_hosted_plugins_leave_it_out():
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    rules = (root / ".cursor" / "rules" / "adloop.mdc").read_text()
    section = rules[rules.index("### Meta Ads Tools"):]
    section = section[:section.index("\n### ")]
    assert "Report Meta on its own" in section
    for name, tags in server._TOOL_TAGS.items():
        if "meta_ads" in tags:
            assert f"`{name}`" in section, name

    spec = importlib.util.spec_from_file_location("sync_skill", root / "scripts" / "plugins" / "sync_skill.py")
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    hosted = sync.to_cloud(sync.strip_frontmatter(rules))
    assert "Meta Ads" not in hosted and "meta_ads" not in hosted
