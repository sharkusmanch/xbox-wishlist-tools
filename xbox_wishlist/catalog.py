"""Microsoft's Display Catalog: fetching products, and reading the fields this tool needs from one.

The catalog is public: it takes no credentials and none of the emerald headers. A product is the
``dict`` the service returns, and each accessor here reads one without changing it. The service
leaves out whatever a product does not have, and raw JSON can hold any type, so an accessor
answers "nothing" (``""``, ``False``, ``[]`` or ``None``) for a field that is absent or odd
instead of raising.

Dates come back as ``Unlock`` values. The service writes "no date" as a far-future placeholder
rather than leaving the field out; ``parse_instant`` reads that as ``None``, so no function here
returns the placeholder as if it were a date.
"""

import urllib.parse
from collections.abc import Iterable, Iterator
from typing import Any

from xbox_wishlist.http import Client, FetchError
from xbox_wishlist.model import Unlock, parse_instant

# No `fieldsTemplate`: the "browse" template drops the related products and the pre-order dates.
CATALOG_URL = (
    "https://displaycatalog.mp.microsoft.com/v7.0/products"
    "?bigIds={comma_ids}&market={market}&languages={locale}"
)

# Relationships that point from an edition up to the game it belongs to.
_BASE_LINKS = ("Parent", "Extends")


# --- fetching ---------------------------------------------------------------------


def fetch_products(
    client: Client,
    ids: Iterable[str],
    market: str,
    locale: str,
    batch_size: int = 100,
) -> dict[str, dict]:
    """The catalog's products for ``ids``, keyed by ``ProductId``.

    Each distinct ID is asked for once, in sorted order, ``batch_size`` to a request. The service
    drops IDs it does not know without a word, so an ID asked for can be missing from the result;
    it is for the caller to compare. Each ID, the market and the locale go into the URL
    percent-encoded, so none can add a parameter or an ID, or make the request line invalid.

    Failures surface as the client's ``FetchError``, and so does an answer that is not a list of
    products: that is a change of format, and must not read as "the catalog has none of them".
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    wanted = sorted(set(ids))
    market_part = urllib.parse.quote(market, safe="")
    locale_part = urllib.parse.quote(locale, safe="")
    found: dict[str, dict] = {}
    for start in range(0, len(wanted), batch_size):
        batch = wanted[start : start + batch_size]
        url = CATALOG_URL.format(
            comma_ids=",".join(urllib.parse.quote(pid, safe="") for pid in batch),
            market=market_part,
            locale=locale_part,
        )
        found.update(_products_in(client.get_json(url, emerald=False), url))
    return found


def _products_in(payload: Any, url: str) -> dict[str, dict]:
    host = urllib.parse.urlsplit(url).hostname or "the server"
    listed = payload.get("Products") if isinstance(payload, dict) else None
    if not isinstance(listed, list):
        raise FetchError(f"unexpected response from {host}: no list of products", url=url)
    products: dict[str, dict] = {}
    for product in listed:
        product_id = product.get("ProductId") if isinstance(product, dict) else None
        if not isinstance(product_id, str) or not product_id:
            # Never skipped: a product dropped here would look delisted, not unreadable.
            message = f"unexpected response from {host}: a product has no ProductId"
            raise FetchError(message, url=url)
        products[product_id] = product
    return products


# --- identity ---------------------------------------------------------------------


def title(p: dict) -> str:
    """The store title, without surrounding whitespace; ``""`` if there is none."""
    text = _first(p.get("LocalizedProperties")).get("ProductTitle")
    return text.strip() if isinstance(text, str) else ""


def product_kind(p: dict) -> str:
    """The ``ProductKind``; ``""`` if there is none.

    ``"Game"`` for base games and edition bundles alike, ``"Durable"`` for an add-on and
    ``"PASS"`` for a Game Pass product.
    """
    kind = p.get("ProductKind")
    return kind if isinstance(kind, str) else ""


def is_game(p: dict) -> bool:
    """Whether the product is of kind ``"Game"``, in any letter case."""
    return product_kind(p).lower() == "game"


# --- editions ---------------------------------------------------------------------


def is_bundle(p: dict) -> bool:
    """Whether any SKU bundles other products. Editions do; a base game does not."""
    return bool(_bundled_skus(p))


def bundle_ids(p: dict) -> list[str]:
    """The bundles (editions) this product is part of, in the order listed, without repeats."""
    return _unique(related_id for related_id, kind in _related(p) if kind == "Bundle")


def base_candidates(p: dict) -> list[str]:
    """Products that may be the base game of the bundle ``p``, most likely first.

    First what its SKUs bundle as the primary product, then the products it is related to as
    ``Parent`` or ``Extends``, then the rest of what its SKUs bundle. Without repeats, and never
    ``p`` itself. A candidate is only a guess: a bundle can list a bonus item as its primary
    product, so the caller checks that it is a game.
    """
    bundled = [
        (entry["BigId"], entry.get("IsPrimary") is True)
        for entry in _bundled_skus(p)
        if isinstance(entry.get("BigId"), str) and entry["BigId"]
    ]
    primary = [big_id for big_id, is_primary in bundled if is_primary]
    linked = [related_id for related_id, kind in _related(p) if kind in _BASE_LINKS]
    others = [big_id for big_id, is_primary in bundled if not is_primary]
    return [pid for pid in _unique(primary + linked + others) if pid != p.get("ProductId")]


# --- what can be bought, and when it unlocks --------------------------------------


def is_purchasable(p: dict) -> bool:
    """Whether the product can be bought or pre-ordered: an availability offers ``Purchase``."""
    return bool(_purchases(p))


def is_preorder(p: dict) -> bool:
    """Whether the product is on pre-order: it can be bought on a SKU that is a pre-order.

    After launch the pre-order SKU stays in the catalog but stops offering ``Purchase``, so it no
    longer counts.
    """
    return any(_is_preorder(properties) for properties, _ in _purchases(p))


def own_unlock(p: dict) -> Unlock | None:
    """When this product itself can first be played, or ``None`` if the store gives no moment.

    Only a product that can be bought or pre-ordered has one. The first of these steps to find a
    real date decides, and where it finds several (availabilities for other platforms or prices
    can disagree), the earliest is taken:

    1. a pre-order's ``PreOrderReleaseDate``, on a Purchase availability of a pre-order SKU;
    2. the ``OriginalReleaseDate`` of a Purchase availability;
    3. the product's own ``OriginalReleaseDate``, as ``listing_date`` reads it.

    A product that cannot be bought (a licence for a base game, or a listing that is not on sale
    yet) has none, whatever dates it carries.
    """
    purchases = _purchases(p)
    if not purchases:
        return None
    preorders = [availability for properties, availability in purchases if _is_preorder(properties)]
    sources = (
        [_property(availability, "PreOrderReleaseDate") for availability in preorders],
        [_property(availability, "OriginalReleaseDate") for _, availability in purchases],
        [_market(p).get("OriginalReleaseDate")],
    )
    for dates in sources:
        found = _earliest(dates)
        if found is not None:
            return found
    return None


def listing_date(p: dict) -> Unlock | None:
    """The date on the product's listing (``OriginalReleaseDate``), whether or not it is on sale.

    Not a moment the customer can play: for a product that cannot be bought yet it may be a
    placeholder day.
    """
    return _unlock(_market(p).get("OriginalReleaseDate"))


def licence_unlocks(p: dict) -> list[Unlock]:
    """When each licence unlocks, earliest first, without repeats.

    A base game lists, per edition that satisfies its licence, the moment that edition unlocks;
    early access shows up here as an earlier moment than the standard launch. Many editions share
    one moment, so there are usually far fewer unlocks than keys.
    """
    found = {
        unlock
        for _, a in _availabilities(p)
        for key in _dicts(_dict(a.get("LicensingData")).get("SatisfyingEntitlementKeys"))
        if (unlock := _unlock(key.get("PreOrderReleaseDate"))) is not None
    }
    return sorted(found, key=lambda unlock: unlock.instant)


# --- reading the JSON ---------------------------------------------------------------


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _dicts(value: Any) -> Iterator[dict]:
    return (item for item in _list(value) if isinstance(item, dict))


def _first(value: Any) -> dict:
    """The first element of a JSON list, if it is an object."""
    items = _list(value)
    return _dict(items[0]) if items else {}


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _market(p: dict) -> dict:
    return _first(p.get("MarketProperties"))


def _related(p: dict) -> Iterator[tuple[str, str]]:
    """``(RelatedProductId, RelationshipType)`` for each usable entry of ``RelatedProducts``."""
    for entry in _dicts(_market(p).get("RelatedProducts")):
        related_id, kind = entry.get("RelatedProductId"), entry.get("RelationshipType")
        if isinstance(related_id, str) and related_id and isinstance(kind, str):
            yield related_id, kind


def _sku_properties(entry: dict) -> dict:
    return _dict(_dict(entry.get("Sku")).get("Properties"))


def _bundled_skus(p: dict) -> list[dict]:
    return [
        bundled
        for entry in _dicts(p.get("DisplaySkuAvailabilities"))
        for bundled in _dicts(_sku_properties(entry).get("BundledSkus"))
    ]


def _availabilities(p: dict) -> Iterator[tuple[dict, dict]]:
    """Each availability of each SKU, as ``(the SKU's Properties, the availability)``."""
    for entry in _dicts(p.get("DisplaySkuAvailabilities")):
        properties = _sku_properties(entry)
        for availability in _dicts(entry.get("Availabilities")):
            yield properties, availability


def _purchases(p: dict) -> list[tuple[dict, dict]]:
    """The availabilities offering ``Purchase``, shaped as ``_availabilities`` gives them.

    A pre-order offers it too: it is bought now and unlocks later.
    """
    return [
        (properties, availability)
        for properties, availability in _availabilities(p)
        if "Purchase" in _list(availability.get("Actions"))
    ]


def _is_preorder(sku_properties: dict) -> bool:
    return sku_properties.get("IsPreOrder") is True


def _property(availability: dict, name: str) -> Any:
    return _dict(availability.get("Properties")).get(name)


def _unlock(value: Any) -> Unlock | None:
    instant = parse_instant(value)
    return Unlock(instant) if instant is not None else None


def _earliest(values: Iterable[Any]) -> Unlock | None:
    """The earliest of the instants in ``values`` that are real dates, or ``None`` if none is."""
    unlocks = [unlock for unlock in map(_unlock, values) if unlock is not None]
    return min(unlocks, key=lambda unlock: unlock.instant) if unlocks else None
