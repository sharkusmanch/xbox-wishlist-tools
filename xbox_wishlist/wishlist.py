"""Reading the wishlist: finding its ID, fetching it, and turning the response into items.

The list is served by xbox.com's private store API ("emerald"). When its visibility is Public it
can be read anonymously, given the ID that sits in the link behind the Share button.
"""

import re
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from xbox_wishlist.http import Client
from xbox_wishlist.model import parse_instant

WISHLIST_URL = (
    "https://emerald.xboxservices.com/xboxcomfd/wishlist/{wishlist_id}"
    "?locale={locale}&details=true"
)

_WISHLIST_ID = re.compile(r"[0-9A-Za-z_-]{16,128}")
_SHARE_HINT = "use the link from the Share button on xbox.com/wishlist"
_EARLIEST = datetime.min.replace(tzinfo=UTC)  # sorts before any real date; see _by_added_then_id


class WishlistIdError(ValueError):
    """What was given is not a wishlist ID, nor a link that holds one."""


class WishlistFormatError(Exception):
    """The wishlist response does not have the shape this tool reads."""


@dataclass(frozen=True)
class WishlistItem:
    """One product on the wishlist, with the store's summary of it.

    ``added`` is when it went onto the list, ``None`` if the response gave no usable date.
    ``summary`` is the response's ``productSummaries`` entry for the product, ``{}`` if it has none.
    """

    product_id: str
    sku_id: str
    added: datetime | None
    summary: dict


def parse_wishlist_id(value: str | None) -> str:
    """The wishlist ID in ``value``: a bare ID, or the link from the Share button.

    The ID is the path segment after ``wishlist/`` in a link such as
    ``https://www.xbox.com/en-US/wishlist/<id>?...``; the locale, a trailing slash, the query
    and a fragment do not matter. The plain wishlist page (``.../wishlist``, which is what the
    address bar shows) has no ID in it and is rejected. ``None`` and blank text count as
    "nothing given".

    Raises ``WishlistIdError``. Its message never repeats ``value``: a rejected value can be a
    mistyped real ID, and the message ends up in logs.
    """
    text = (value or "").strip()
    if not text:
        raise WishlistIdError(f"no wishlist ID given; {_SHARE_HINT}")
    candidate = _id_in_link(text) if "/" in text else text
    if candidate is None:
        raise WishlistIdError(
            f"that link has no wishlist ID in it (the plain wishlist page has none); {_SHARE_HINT}"
        )
    if not _WISHLIST_ID.fullmatch(candidate):
        raise WishlistIdError(f"that is not a wishlist ID; {_SHARE_HINT}")
    return candidate


def _id_in_link(link: str) -> str | None:
    """The path segment after ``wishlist`` in ``link``, or ``None`` if there is not one."""
    path = re.split(r"[?#]", link, maxsplit=1)[0]
    segments = [segment for segment in path.split("/") if segment]
    for position, segment in enumerate(segments[:-1]):
        if segment.lower() == "wishlist":
            return segments[position + 1]
    return None


def fetch_wishlist(client: Client, wishlist_id: str, locale: str) -> dict:
    """GET the wishlist, with its product summaries, as the decoded JSON response.

    ``wishlist_id`` and ``locale`` go into the URL percent-encoded, so neither can add a
    parameter, cut the path short, or make the request line invalid. Failures surface as the
    client's ``FetchError``.
    """
    url = WISHLIST_URL.format(
        wishlist_id=urllib.parse.quote(wishlist_id, safe=""),
        locale=urllib.parse.quote(locale, safe=""),
    )
    return client.get_json(url, emerald=True)


def parse_wishlist(payload: dict) -> list[WishlistItem]:
    """The products in a wishlist response, one item per product, oldest addition first.

    Reads the list marked ``isDefault``, else the first. A product listed more than once keeps
    its earliest entry (an entry with a known ``addedDate`` beats one without; a tie goes to the
    entry that comes first). Items are ordered by ``added`` and then ``product_id``; those with
    no usable date come last. A product with no summary of its own gets ``{}``.

    Raises ``WishlistFormatError`` if the response lacks the expected keys, or any product entry
    has no ``productId``. An entry is never skipped: that would quietly shorten the calendar.
    It also raises if the list has products but the response has no usable ``productSummaries``
    (the key is missing or empty, or holds no entry with a ``productId``), or has summaries only
    for products that are not on the list: the summaries are what the cross-check that spots a
    change in the catalog's format compares against, and without them it would be switched off
    without a word. A list with no products needs none, and a product may lack a summary of its
    own as long as another on the list has one.
    """
    products = _chosen_list(payload)["products"]
    summaries = _summaries_by_product(payload)
    if products and not summaries:
        raise WishlistFormatError(
            "the wishlist response lists products but has no usable 'productSummaries'"
        )
    kept: dict[str, WishlistItem] = {}
    for entry in products:
        item = _item_of(entry, summaries)
        earlier = kept.get(item.product_id)
        if earlier is None or _added_before(item, earlier):
            kept[item.product_id] = item
    if kept and not any(product_id in summaries for product_id in kept):
        raise WishlistFormatError(
            "the wishlist response's 'productSummaries' describe none of the products it lists"
        )
    return sorted(kept.values(), key=_by_added_then_id)


def _chosen_list(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise WishlistFormatError("the wishlist response is not a JSON object")
    lists = payload.get("wishlists")
    if not isinstance(lists, list) or not lists:
        raise WishlistFormatError("the wishlist response has no 'wishlists' entry")
    chosen = next(
        (entry for entry in lists if isinstance(entry, dict) and entry.get("isDefault") is True),
        lists[0],
    )
    if not isinstance(chosen, dict) or not isinstance(chosen.get("products"), list):
        raise WishlistFormatError("the wishlist response has no 'products' list")
    return chosen


def _summaries_by_product(payload: dict) -> dict[str, dict]:
    summaries: dict[str, dict] = {}
    listed = payload.get("productSummaries")
    if isinstance(listed, list):
        for entry in listed:
            if isinstance(entry, dict) and isinstance(entry.get("productId"), str):
                summaries.setdefault(entry["productId"], entry)
    return summaries


def _item_of(entry: Any, summaries: dict[str, dict]) -> WishlistItem:
    product_id = entry.get("productId") if isinstance(entry, dict) else None
    if not isinstance(product_id, str) or not product_id:
        raise WishlistFormatError("a product on the wishlist has no productId")
    sku_id = entry.get("skuId")
    return WishlistItem(
        product_id=product_id,
        sku_id=sku_id if isinstance(sku_id, str) else "",
        added=parse_instant(entry.get("addedDate")),
        summary=summaries.get(product_id, {}),
    )


def _added_before(item: WishlistItem, other: WishlistItem) -> bool:
    """Whether ``item`` was added strictly before ``other``; an unknown date is never earlier."""
    return item.added is not None and (other.added is None or item.added < other.added)


def _by_added_then_id(item: WishlistItem) -> tuple[bool, datetime, str]:
    # Unknown dates sort last; the placeholder is only ever compared with other placeholders.
    added = item.added if item.added is not None else _EARLIEST
    return (item.added is None, added, item.product_id)
