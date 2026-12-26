"""Pictures on the approval card: which ones a plan holds, where they stand, how the card loads them."""

from __future__ import annotations

import base64
import hashlib
import struct
from unittest.mock import patch

import pytest
from fastmcp import Client
from mcp.client import advertise

from adloop import runtime, server
from adloop.ads import image_fetch
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import card_pictures as cp
from adloop.safety.approval import META_KEY, UI_EXTENSION_ID, approval_code, card_html, with_card
from adloop.safety.preview import ChangePlan, store_plan

CARDS = [advertise(UI_EXTENSION_ID, {"mimeTypes": ["text/html;profile=mcp-app"]})]


def png(size: int = 100, width: int = 1200, height: int = 628) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"x" * size


@pytest.fixture(autouse=True)
def config(tmp_path):
    found = AdLoopConfig(ads=AdsConfig(customer_id="1234567890"),
                         safety=SafetyConfig(log_file=str(tmp_path / "audit.log")))
    runtime.set_default_config(found)
    yield found
    runtime.set_default_config(None)


@pytest.fixture
def web(monkeypatch):
    """Addresses that answer, and how often each was asked."""
    files: dict[str, bytes] = {}
    asked: list[str] = []

    def fetch(url):
        asked.append(url)
        if url not in files:
            raise image_fetch.ImageFetchError(f"{url} answered HTTP 404")
        return image_fetch.FetchedImage(url=url, final_url=url, data=files[url])

    monkeypatch.setattr(image_fetch, "fetch_image_bytes", fetch)
    return files, asked


def _plan(operation: str, changes: dict, **kwargs) -> ChangePlan:
    plan = ChangePlan(operation=operation, customer_id="1234567890", changes=changes, **kwargs)
    store_plan(plan)
    return plan


def _file(url: str, data: bytes, **extra) -> dict:
    return {"url": url, "sha256": hashlib.sha256(data).hexdigest(), "name": "x", "mime_type": "image/png",
            "width": 1200, "height": 628, "size_kb": 1.0, **extra}


def _reddit(kind: str, content: list, **post) -> ChangePlan:
    return _plan("reddit_create_ad", {"post": {"type": kind, "headline": "Drive the Westfjords", "content": content, **post},
                                      "ad": {}, "display": {"headline": "Drive the Westfjords"}}, platform="reddit")


ITEM = {"destination_url": "https://www.example.com/iceland?a=1", "call_to_action": "Learn More"}


# --- where the pictures stand ------------------------------------------------


def test_a_reddit_ad_is_shown_with_its_picture():
    rows = cp.picture_rows(_reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.jpg"}], body="Ten days."))
    assert rows == [{
        "label": "Example", "kind": "feed", "text": "Drive the Westfjords · Ten days.", "title": "Drive the Westfjords",
        "message": "Ten days.", "pictures": [{"n": 0}], "button": "Learn More", "url": "example.com"}]


def test_a_reddit_video_shows_its_thumbnail_and_a_text_ad_no_picture():
    video = _reddit("VIDEO", [{**ITEM, "media_url": "https://e.com/v.mp4"}], thumbnail_url="https://e.com/t.jpg")
    assert [p["source"] for p in cp.plan_pictures(video)] == [{"link": "https://e.com/t.jpg"}]
    assert cp.picture_rows(video)[0]["video"] == 1
    text = cp.picture_rows(_reddit("TEXT", [], body="Ask us."))
    assert text[0]["kind"] == "feed" and "pictures" not in text[0]


def test_a_reddit_carousel_shows_every_card_with_its_caption():
    plan = _reddit("CAROUSEL", [{**ITEM, "media_url": f"https://e.com/{i}.jpg", "caption": f"Card {i}"} for i in range(3)])
    row = cp.picture_rows(plan)[0]
    assert [(p["n"], p["headline"], p["button"]) for p in row["pictures"]] == [
        (0, "Card 0", "Learn More"), (1, "Card 1", "Learn More"), (2, "Card 2", "Learn More")]
    assert "button" not in row


def test_performance_max_shows_one_combination_and_the_pictures_it_leaves_out():
    plan = _plan("create_pmax_campaign", {
        "headlines": ["Iceland by car", "Second"], "descriptions": ["Small hotels."], "business_name": "Acme Travel",
        "final_url": "https://www.example.com/iceland",
        "images": {"marketing_image_asset_ids": [{"asset_id": "11", "size": "1200x628"}, {"asset_id": "12", "size": "1200x628"}],
                   "square_image_asset_ids": [{"asset_id": "13", "size": "300x300"}],
                   "logo_asset_ids": [{"asset_id": "14", "size": "128x128"}],
                   "landscape_logo_asset_ids": [{"asset_id": "15", "size": "512x128"}]}})
    example, rest = cp.picture_rows(plan)
    assert example["name"] == "Acme Travel" and example["logo"] == 3 and example["url"] == "example.com"
    assert example["headline"] == "Iceland by car" and example["description"] == "Small hotels."
    assert example["pictures"] == [{"n": 0, "ratio": 1.91, "label": "Landscape", "size": "1200x628"}]
    assert "combinations Google can show" in example["hint"]
    assert rest["label"] == "More pictures"
    assert [(p["n"], p["label"]) for p in rest["pictures"]] == [(1, "Landscape"), (2, "Square"), (4, "Landscape logo")]
    # A card that does not know the kind falls back to words.
    assert rest["text"] == "Landscape 1200x628, Square 300x300, Landscape logo 512x128"


def test_a_demand_gen_ad_takes_its_asset_ids_from_the_slots():
    plan = _plan("create_demand_gen_ad", {
        "headlines": ["Iceland"], "descriptions": ["Go."], "business_name": "Acme", "final_url": "https://example.com",
        "portrait_image_asset_ids": ["21"], "logo_asset_ids": ["22"], "call_to_action": "Book now"})
    row, = cp.picture_rows(plan)
    assert row["pictures"] == [{"n": 0, "ratio": 0.8, "label": "Portrait"}]
    assert row["logo"] == 1 and row["button"] == "Book now"


def test_uploaded_images_and_removed_ones_are_named():
    data = png()
    plan = _plan("update_asset_group_assets", {
        "add_images": [_file("https://e.com/a.png", data, field_type="SQUARE_MARKETING_IMAGE")],
        "remove": [{"asset_id": "31", "field_type": "LOGO"}, {"asset_id": "32", "field_type": "HEADLINE", "text": "Old"}]})
    row, = cp.picture_rows(plan)
    assert row["label"] == "Pictures"
    assert [(p["label"], p.get("size")) for p in row["pictures"]] == [("Square", "1200x628"), ("Logo, removed", None)]


def test_microsoft_images_come_from_the_payload_the_preview_leaves_out():
    plan = _plan("microsoft_add_image_extension", {"images": ["a.png"]}, platform="microsoft",
                 apply_only_payload={"image_payloads": [_file("https://e.com/a.png", png())]})
    row, = cp.picture_rows(plan)
    assert row["label"] == "Picture" and row["pictures"][0]["size"] == "1200x628"


def test_other_changes_have_no_pictures():
    assert cp.picture_rows(_plan("pause_entity", {"images": ["https://e.com/a.png"]})) == []


def _card(plan: ChangePlan) -> dict:
    with patch("adloop.safety.approval.client_shows_cards", return_value=True):
        return with_card(plan.to_preview()).meta[META_KEY]


def test_the_card_puts_the_ad_first_and_names_the_tool_only_when_there_are_pictures():
    meta = _card(_plan("create_demand_gen_ad", {
        "headlines": ["Iceland"], "descriptions": ["Go."], "final_url": "https://example.com", "square_image_asset_ids": ["21"]}))
    assert meta["picture_tool"] == cp.PICTURE_TOOL
    kinds = [row["kind"] for row in meta["view"]["rows"]]
    assert kinds[0] == "feed" and "ad" not in kinds  # not a second, text-only example
    assert "picture_tool" not in _card(_plan("pause_entity", {"current_status": "ENABLED"}, entity_type="campaign"))


def test_the_card_does_not_repeat_a_files_raw_data_next_to_its_picture():
    image = _file("https://e.com/a.png", png(), field_type="AD_IMAGE")
    meta = _card(_plan("create_image_assets", {
        "campaign_id": "7", "images": [image], "summary": ["https://e.com/a.png (PNG 1200x628)"], "field_types": ["AD_IMAGE"]}))
    labels = [row["label"] for row in meta["view"]["rows"]]
    assert labels[0] == "Picture" and "Summary" in labels
    assert "Images" not in labels and "Field types" not in labels


def test_a_plan_whose_pictures_cannot_be_read_still_gets_its_rows(monkeypatch):
    monkeypatch.setattr("adloop.safety.approval.picture_rows", lambda plan: 1 / 0)
    meta = _card(_plan("create_image_assets", {"campaign_id": "7", "images": [], "summary": ["a.png"]}))
    assert meta["view"]["rows"] and "picture_tool" not in meta


# --- loading one ---------------------------------------------------------------


def test_a_picture_arrives_in_parts_that_join_and_is_fetched_once(config, web):
    files, asked = web
    data = png(cp.CHUNK_BYTES * 2 + 7)
    files["https://e.com/a.png"] = data
    plan = _reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.png"}])
    parts, offset = [], 0
    while offset is not None:
        part = cp.load_picture(config, plan, 0, offset)
        assert part["status"] == "OK" and part["mime_type"] == "image/png" and part["bytes"] == len(data)
        parts.append(part["data"])
        offset = part.get("next_offset")
    assert len(parts) == 3
    # The card joins the text, so no part but the last may be padded.
    assert base64.b64decode("".join(parts), validate=True) == data
    # Drawing the card again within a minute asks the advertiser's server no second time.
    cp.load_picture(config, plan, 0)
    assert asked == ["https://e.com/a.png"]


def test_a_picture_swapped_since_the_preview_is_reported(config, web):
    files, _asked = web
    files["https://e.com/a.png"] = png(50)
    plan = _plan("create_image_assets", {"images": [_file("https://e.com/a.png", png(60))]})
    with pytest.raises(cp.PictureChangedError):
        cp.load_picture(config, plan, 0)


def test_asset_ids_are_looked_up_in_one_query(config, web):
    files, _asked = web
    files["https://tpc.example/1"], files["https://tpc.example/2"] = png(1), png(2)
    plan = _plan("create_demand_gen_ad", {"headlines": ["a"], "square_image_asset_ids": ["21", "22", "23"]})
    rows = [{"asset.id": 21, "asset.image_asset.full_size.url": "https://tpc.example/1"},
            {"asset.id": 22, "asset.image_asset.full_size.url": "https://tpc.example/2"}]
    with patch("adloop.ads.gaql.execute_query", return_value=rows) as query:
        assert cp.load_picture(config, plan, 0)["bytes"] == len(png(1))
        assert cp.load_picture(config, plan, 1)["bytes"] == len(png(2))
        with pytest.raises(cp.PictureError, match="no address"):
            cp.load_picture(config, plan, 2)
    assert query.call_count == 1
    assert "asset.id IN (21, 22, 23)" in query.call_args.args[2]


@pytest.mark.parametrize("data", [b"<html>not a picture</html>", b"<svg xmlns='http://www.w3.org/2000/svg'/>"])
def test_only_real_pictures_reach_the_card(config, web, data):
    files, _asked = web
    files["https://e.com/a.png"] = data
    with pytest.raises(cp.PictureError):
        cp.load_picture(config, _reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.png"}]), 0)


@pytest.mark.parametrize("url", ["http://127.0.0.1/a.png", "http://169.254.169.254/latest", "http://[::1]/a.png"])
def test_a_private_address_is_refused(config, url):
    with pytest.raises(cp.PictureError, match="non-public"):
        cp.load_picture(config, _reddit("IMAGE", [{**ITEM, "media_url": url}]), 0)


def test_only_the_plans_own_pictures_have_a_number(config):
    plan = _reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.png"}])
    for n in (-1, 1, 99):
        with pytest.raises(cp.PictureError, match="no picture"):
            cp.load_picture(config, plan, n)


def test_the_store_between_parts_stays_small():
    recent = cp._Recent(limit=10, seconds=60)
    recent.put(("a",), "a", 6)
    recent.put(("b",), "b", 6)
    assert recent.get(("a",)) is None and recent.get(("b",)) == "b"
    recent.put(("c",), "c", 11)
    assert recent.get(("c",)) is None
    late = cp._Recent(limit=10, seconds=-1)
    late.put(("a",), "a", 1)
    assert late.get(("a",)) is None


# --- the tool --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_picture_goes_to_the_card_and_not_into_the_text(web):
    files, _asked = web
    files["https://e.com/a.png"] = png()
    plan = _reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.png"}])
    async with Client(server.mcp, extensions=CARDS) as client:
        tool = {t.name: t for t in await client.list_tools()}[cp.PICTURE_TOOL]
        assert tool.meta["ui"]["visibility"] == ["app"] and tool.annotations.readOnlyHint is True
        result = await client.call_tool(cp.PICTURE_TOOL, {"plan_id": plan.plan_id, "code": approval_code(plan)})
    data = result.structured_content["data"]
    assert base64.b64decode(data) == png()
    assert data not in result.content[0].text


@pytest.mark.asyncio
async def test_a_picture_needs_the_plans_code_and_a_plan_that_is_still_open(web):
    plan = _reddit("IMAGE", [{**ITEM, "media_url": "https://e.com/a.png"}])
    # The Claude iOS app sends a card's calls without declaring MCP Apps.
    async with Client(server.mcp) as client:
        assert cp.PICTURE_TOOL not in [t.name for t in await client.list_tools()]

        async def ask(**arguments):
            result = await client.call_tool(cp.PICTURE_TOOL, arguments, raise_on_error=False)
            return result.structured_content

        assert "does not match" in (await ask(plan_id=plan.plan_id, code="0" * 32))["error"]
        assert await ask(plan_id="gone", code="x") == {"status": "NOT_PENDING"}
        missing = await ask(plan_id=plan.plan_id, code=approval_code(plan))
        assert missing["status"] == "UNAVAILABLE" and "404" in missing["message"]


def test_health_check_does_not_offer_the_picture_tool():
    assert cp.PICTURE_TOOL not in server._offered_tool_names()


def test_the_card_shows_pictures_only_as_data_addresses():
    html = card_html()
    assert 'row.kind === "feed"' in html and 'row.kind === "pictures"' in html
    assert '"data:" + mime + ";base64,"' in html
    assert "/^image\\/(png|jpeg|gif)$/" in html
    assert "innerHTML" not in html
