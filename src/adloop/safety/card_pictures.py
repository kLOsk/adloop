"""The pictures of a plan, shown on its approval card.

An AI app draws the card in a frame that loads nothing from outside: only
addresses the card names beforehand are allowed, and an ad's picture can be
anywhere. So the preview carries no picture, only where one belongs (a row of
kind ``feed`` or ``pictures`` in the card's view), and the card then asks the
app-only tool ``load_card_picture`` for each one. The bytes go to the card and
never into the preview the model reads.

Only pictures a stored plan names can be loaded, by their number in
``plan_pictures`` and with the plan's approval code. They are read the way
the apply reads them: through the fetcher that refuses private addresses, and
with the sha256 of the preview where the plan keeps one, so a picture that
was swapped since is reported instead of shown.
"""

from __future__ import annotations

import base64
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig
    from adloop.safety.preview import ChangePlan

PICTURE_TOOL = "load_card_picture"
# One answer's share of a picture: apps limit the size of a tool result (the
# MCP Apps examples use 500 KB). Divisible by three, so the base64 parts of a
# picture join without padding in between.
CHUNK_BYTES = 510_000
MAX_PICTURE_BYTES = 5120 * 1024
_MAX_PICTURES = 40
_MAX_TEXT = 500
_ONE_COMBINATION = "one of the combinations Google can show"

# A slot of asset ids -> (label, width / height). Performance Max and Demand Gen.
_ASSET_SLOTS = {
    "marketing_image_asset_ids": ("Landscape", 1.91),
    "square_image_asset_ids": ("Square", 1.0),
    "portrait_image_asset_ids": ("Portrait", 0.8),
    "tall_portrait_image_asset_ids": ("Tall portrait", 9 / 16),
    "logo_asset_ids": ("Logo", 1.0),
    "landscape_logo_asset_ids": ("Landscape logo", 4.0),
}
_FIELD_TYPES = {
    "AD_IMAGE": "Image", "BUSINESS_LOGO": "Logo", "LOGO": "Logo", "LANDSCAPE_LOGO": "Landscape logo",
    "MARKETING_IMAGE": "Landscape", "SQUARE_MARKETING_IMAGE": "Square", "PORTRAIT_MARKETING_IMAGE": "Portrait",
    "TALL_PORTRAIT_MARKETING_IMAGE": "Tall portrait",
}


class PictureError(ValueError):
    """The picture cannot be shown; the message says why."""


class PictureChangedError(PictureError):
    """The address now serves another picture than the one in the preview."""


# ---------------------------------------------------------------------------
# Which pictures a plan holds
# ---------------------------------------------------------------------------


def picture(source: dict[str, Any], label: str = "", *, ratio: float = 0) -> dict[str, Any]:
    """One picture: where its bytes come from and what is known about it."""
    width, height = source.get("width"), source.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        ratio = width / height
    found: dict[str, Any] = {"source": source, "label": label, "ratio": round(ratio, 3)}
    if width and height:
        found["size"] = f"{width}x{height}"
    return found


def _dicts(value: Any) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _files(items: Any) -> list[dict]:
    return [picture(item, _FIELD_TYPES.get(str(item.get("field_type") or ""), "")) for item in _dicts(items)]


def _asset_slots(slots: dict) -> list[dict]:
    found = []
    for slot, (label, ratio) in _ASSET_SLOTS.items():
        for item in slots.get(slot) or []:
            asset_id = str(item.get("asset_id") if isinstance(item, dict) else item)
            entry = picture({"asset_id": asset_id}, label, ratio=ratio)
            if isinstance(item, dict) and item.get("size"):
                entry["size"] = str(item["size"])
            found.append(entry)
    return found


def _asset_group_update(plan: ChangePlan) -> list[dict]:
    removed = [
        picture({"asset_id": str(item.get("asset_id"))}, f"{_FIELD_TYPES[str(item['field_type'])]}, removed")
        for item in _dicts(plan.changes.get("remove"))
        if str(item.get("field_type")) in _FIELD_TYPES
    ]
    return _files(plan.changes.get("add_images")) + removed


def _reddit_ad(plan: ChangePlan) -> list[dict]:
    post = plan.changes.get("post") if isinstance(plan.changes.get("post"), dict) else {}
    if post.get("type") == "VIDEO":
        links = [post.get("thumbnail_url")]
    else:
        links = [item.get("media_url") for item in _dicts(post.get("content"))]
    return [picture({"link": str(link)}) for link in links if link]


def _meta_ad(plan: ChangePlan) -> list[dict]:
    creative = plan.apply_only_payload.get("creative")
    return _files(creative.get("images")) if isinstance(creative, dict) else []


def _meta_new_picture(plan: ChangePlan) -> list[dict]:
    new = plan.apply_only_payload.get("picture")
    return [picture(new, "New picture")] if isinstance(new, dict) else []


_PICTURES: dict[str, Callable[[ChangePlan], list[dict]]] = {
    "create_image_assets": lambda plan: _files(plan.changes.get("images")),
    "create_library_image_assets": lambda plan: _files(plan.changes.get("images")),
    "update_asset_group_assets": _asset_group_update,
    "create_pmax_campaign": lambda plan: _asset_slots(plan.changes.get("images") or {}),
    "create_asset_group": lambda plan: _asset_slots(plan.changes.get("images") or {}),
    "create_demand_gen_ad": lambda plan: _asset_slots(plan.changes),
    "reddit_create_ad": _reddit_ad,
    "microsoft_add_image_extension": lambda plan: _files(plan.apply_only_payload.get("image_payloads")),
    "meta_create_ad": _meta_ad,
    "meta_update_ad": _meta_new_picture,
}


def plan_pictures(plan: ChangePlan) -> list[dict]:
    """The plan's pictures in a fixed order; the card asks for them by position."""
    read = _PICTURES.get(plan.operation)
    return read(plan)[:_MAX_PICTURES] if read else []


# ---------------------------------------------------------------------------
# Where they stand on the card
# ---------------------------------------------------------------------------


def _clip(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= _MAX_TEXT else text[: _MAX_TEXT - 1] + "…"


def _host(url: Any) -> str:
    host = re.sub(r"^[a-z]+://", "", str(url or "").strip(), flags=re.I).split("/")[0].split("?")[0]
    return host[4:] if host.lower().startswith("www.") else host


def _shown(pictures: list[dict], n: int, **texts: Any) -> dict:
    """The card's view of picture ``n``: its number and what to write next to it."""
    known = {key: pictures[n][key] for key in ("ratio", "label", "size") if pictures[n].get(key)}
    return {"n": n, **known, **{key: text for key, value in texts.items() if (text := _clip(value))}}


def feed(**parts: Any) -> dict:
    """A row that shows an ad the way a feed does: name, texts, picture, link bar.

    ``text`` repeats the words in one line for a card that does not know the kind.
    """
    row = {key: value if isinstance(value, (list, int)) else _clip(value) for key, value in parts.items()}
    words = [row.get(key) for key in ("title", "message", "headline", "description")]
    row = {"label": "Example", "kind": "feed", "text": " · ".join(str(w) for w in words if w), **row}
    return {key: value for key, value in row.items() if value not in ("", None, [])}


def _google_example(plan: ChangePlan, pictures: list[dict]) -> dict | None:
    """The first picture, logo and texts of a Performance Max or Demand Gen ad."""
    changes = plan.changes
    logos = [n for n, p in enumerate(pictures) if "logo" in p["label"].lower()]
    images = [n for n in range(len(pictures)) if n not in logos]
    headlines, descriptions = changes.get("headlines") or [], changes.get("descriptions") or []
    if not images or not headlines:
        return None
    square = [n for n in logos if pictures[n]["label"] == "Logo"]
    row = feed(name=changes.get("business_name"), pictures=[_shown(pictures, images[0])], url=_host(changes.get("final_url")),
               headline=headlines[0], description=descriptions[0] if descriptions else "",
               button=changes.get("call_to_action"), hint=_ONE_COMBINATION)
    if square:
        row["logo"] = square[0]
    return row


def _reddit_example(plan: ChangePlan, pictures: list[dict]) -> dict | None:
    post = plan.changes.get("post") if isinstance(plan.changes.get("post"), dict) else {}
    if not post.get("headline"):
        return None
    items = _dicts(post.get("content"))
    first = items[0] if items else {}
    shared = {"title": post["headline"], "message": post.get("body")}
    if post.get("type") == "CAROUSEL":
        cards = [
            _shown(pictures, n, headline=item.get("caption"), button=item.get("call_to_action"))
            for n, item in enumerate(items[: len(pictures)])
        ]
        return feed(**shared, pictures=cards, url=first.get("display_url") or _host(first.get("destination_url")))
    row = feed(**shared, pictures=[_shown(pictures, 0)] if pictures else [], button=first.get("call_to_action"),
               url=first.get("display_url") or _host(first.get("destination_url")))
    if post.get("type") == "VIDEO":
        row["video"] = 1
    return row


def _button(call_to_action: Any) -> str:
    """'LEARN_MORE' -> 'Learn more'."""
    return str(call_to_action or "").replace("_", " ").capitalize()


def _meta_example(plan: ChangePlan, pictures: list[dict]) -> dict | None:
    creative = plan.apply_only_payload.get("creative")
    if not isinstance(creative, dict) or creative.get("existing_post"):
        return None  # Meta shows the post as it is; the plan holds only its id
    page = re.sub(r"\s*\(\d+\)$", "", str(plan.changes.get("page") or ""))
    shared = {"name": page if not page.isdigit() else "", "message": creative.get("message")}
    if creative.get("format") == "carousel":
        cards = _dicts(creative.get("cards"))
        return feed(**shared, pictures=[
            _shown(pictures, n, headline=card.get("headline"), description=card.get("description"),
                   button=_button(card.get("call_to_action")))
            for n, card in enumerate(cards[: len(pictures)])
        ])
    row = feed(**shared, pictures=[_shown(pictures, 0)] if pictures else [], url=_host(creative.get("link")),
               headline=creative.get("headline"), description=creative.get("description"),
               button=_button(creative.get("call_to_action")))
    if creative.get("format") == "video":
        row["video"] = 1
    return row


_EXAMPLES: dict[str, Callable[[ChangePlan, list[dict]], dict | None]] = {
    "create_pmax_campaign": _google_example,
    "create_asset_group": _google_example,
    "create_demand_gen_ad": _google_example,
    "reddit_create_ad": _reddit_example,
    "meta_create_ad": _meta_example,
}


def picture_rows(plan: ChangePlan) -> list[dict]:
    """The card's first rows: the ad with its picture, then the pictures it does not show."""
    pictures = plan_pictures(plan)
    make = _EXAMPLES.get(plan.operation)
    example = make(plan, pictures) if make else None
    used = {entry["n"] for entry in (example or {}).get("pictures", [])}
    if example and "logo" in example:
        used.add(example["logo"])
    rest = [_shown(pictures, n) for n in range(len(pictures)) if n not in used]
    rows = [example] if example else []
    if rest:
        rows.append({
            "label": "More pictures" if used else "Pictures" if len(rest) > 1 else "Picture",
            "kind": "pictures", "pictures": rest,
            "text": ", ".join(" ".join(str(p[key]) for key in ("label", "size") if key in p) for p in rest),
        })
    return rows


# ---------------------------------------------------------------------------
# Loading one
# ---------------------------------------------------------------------------


class _Recent:
    """A small store for what the next call needs again, bounded in size and time."""

    def __init__(self, limit: int, seconds: float) -> None:
        self._limit, self._seconds = limit, seconds
        self._entries: OrderedDict[tuple, tuple[float, int, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple) -> Any:
        with self._lock:
            entry = self._entries.get(key)
            return entry[2] if entry and entry[0] > time.monotonic() else None

    def put(self, key: tuple, value: Any, size: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries.pop(key, None)
            for old in [k for k, entry in self._entries.items() if entry[0] <= now]:
                del self._entries[old]
            while self._entries and sum(e[1] for e in self._entries.values()) + size > self._limit:
                self._entries.popitem(last=False)
            if size <= self._limit:
                self._entries[key] = (now + self._seconds, size, value)

    def drop(self, key: tuple) -> None:
        with self._lock:
            self._entries.pop(key, None)


# Pictures of more than one part, so the advertiser's server is asked once.
_loaded = _Recent(limit=3 * MAX_PICTURE_BYTES, seconds=60)
# Where Google keeps the pictures of a plan's asset ids.
_addresses = _Recent(limit=200, seconds=300)


def _asset_address(config: AdLoopConfig, plan: ChangePlan, asset_id: str, key: tuple) -> str:
    known = _addresses.get(key)
    if known is None:
        from adloop.ads.gaql import execute_query

        ids = sorted({
            str(p["source"]["asset_id"]) for p in plan_pictures(plan) if str(p["source"].get("asset_id") or "").isdigit()
        })
        rows = execute_query(
            config, plan.customer_id,
            "SELECT asset.id, asset.image_asset.full_size.url FROM asset "
            f"WHERE asset.type = 'IMAGE' AND asset.id IN ({', '.join(ids)})",
        ) if ids else []
        known = {str(row.get("asset.id")): str(row.get("asset.image_asset.full_size.url") or "") for row in rows}
        _addresses.put(key, known, 1)
    if not known.get(asset_id):
        raise PictureError(f"Google Ads gives no address for image asset {asset_id}.")
    return known[asset_id]


def _read(config: AdLoopConfig, plan: ChangePlan, source: dict, key: tuple) -> bytes:
    from adloop.ads.image_fetch import fetch_image_bytes
    from adloop.ads.write import load_image_bytes
    from adloop.uploads import current_tenant, get_upload_store, upload_ref

    if asset_id := source.get("asset_id"):
        return fetch_image_bytes(_asset_address(config, plan, str(asset_id), key)).data
    if link := source.get("link"):
        if upload_id := upload_ref(str(link)):
            return get_upload_store().get(current_tenant(), upload_id, kind="image")[1]
        return fetch_image_bytes(str(link)).data
    try:
        return load_image_bytes(source)[0]
    except ValueError as exc:
        if "changed since the preview" in str(exc):
            raise PictureChangedError(str(exc)) from exc
        raise


def load_picture(config: AdLoopConfig, plan: ChangePlan, n: int, offset: int = 0) -> dict[str, Any]:
    """One part of picture ``n``: ``data`` (base64), ``mime_type`` and ``next_offset`` while more follows."""
    from adloop.ads.write import _detect_image_type_and_size
    from adloop.runtime import current_tenant

    pictures = plan_pictures(plan)
    if not 0 <= n < len(pictures):
        raise PictureError(f"This change has no picture {n}.")
    plan_key = (current_tenant(), plan.plan_id, plan.created_at)
    key = (*plan_key, n)
    found = _loaded.get(key)
    if found is None:
        try:
            data = _read(config, plan, pictures[n]["source"], plan_key)
            if len(data) > MAX_PICTURE_BYTES:
                raise PictureError(f"The picture is larger than {MAX_PICTURE_BYTES // 1024} KB.")
            found = (_detect_image_type_and_size(data)[0], data)
        except PictureError:
            raise
        except Exception as exc:  # noqa: BLE001 - a picture that cannot be read must not look like a broken card
            raise PictureError(str(exc)) from exc
        if len(data) > CHUNK_BYTES:
            _loaded.put(key, found, len(data))
    mime_type, data = found
    start = max(offset, 0)
    end = start + CHUNK_BYTES
    part: dict[str, Any] = {
        "status": "OK", "picture": n, "mime_type": mime_type, "bytes": len(data),
        "data": base64.b64encode(data[start:end]).decode("ascii"),
    }
    if end < len(data):
        part["next_offset"] = end
    else:
        _loaded.drop(key)
    return part
