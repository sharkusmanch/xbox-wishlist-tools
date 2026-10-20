"""Builders and test doubles shared by the test modules.

Everything here is invented: product IDs such as ``9TEST0000001``, titles such as "Example Quest",
and one made-up 65-character wishlist ID. This is a public repository, so tests never use a real
wishlist ID, a real wishlist's contents or a real person's details.

The builders produce the JSON shapes the services return, but only the fields the tool reads.
"""

import copy
import urllib.parse
from collections.abc import Iterable
from typing import Any

from xbox_wishlist.http import FetchError, NotFound

TEST_LIST_ID = "0123456789ABCDEF" * 4 + "0"

# What the Display Catalog writes where a product has no date.
SENTINEL_DATE = "9998-12-30T00:00:00.0000000Z"

_EMERALD_HOST = "emerald.xboxservices.com"
_CATALOG_HOST = "displaycatalog.mp.microsoft.com"
_WISHLIST_PATH = "/xboxcomfd/wishlist/"
_PASS_PRODUCT_PATH = "/xboxcomfd/products/"
_CATALOG_PATH = "/v7.0/products"


def wishlist_payload(
    products: list[tuple[str, str, str]],
    summaries: Iterable[dict] = (),
    *,
    list_id: str = TEST_LIST_ID,
) -> dict:
    """A wishlist response holding one list.

    ``products`` are ``(productId, skuId, addedDate)`` tuples; ``summaries`` become
    ``productSummaries``. ``parse_wishlist`` rejects a response that lists products but has no
    summaries, so pass at least one whenever ``products`` is not empty.
    """
    return {
        "wishlists": [
            {
                "id": list_id,
                "isDefault": True,
                "name": "Example wishlist",
                "settings": {"visibility": "Public"},
                "products": [
                    {"productId": product_id, "skuId": sku_id, "addedDate": added}
                    for product_id, sku_id, added in products
                ],
            }
        ],
        "productSummaries": list(summaries),
    }


def summary(
    pid: str,
    title: str,
    *,
    release_date: str | None = None,
    kind: str = "Game",
    available_on: Iterable[str] = ("XboxSeriesX", "PC"),
) -> dict:
    """A ``productSummaries`` entry.

    ``releaseDate`` is left out when ``release_date`` is ``None``, as the store does for a
    product with no purchasable SKU.
    """
    entry: dict[str, Any] = {
        "productId": pid,
        "title": title,
        "productKind": kind,
        "availableOn": list(available_on),
    }
    if release_date is not None:
        entry["releaseDate"] = release_date
    return entry


def availability(
    actions: Iterable[str] = ("Details", "Purchase"),
    *,
    preorder_date: str | None = None,
    orig: str | None = None,
    licence: Iterable[tuple[str, str | None]] = (),
) -> dict:
    """One entry of a Display Catalog SKU's ``Availabilities``.

    Only an availability with ``"Purchase"`` among its ``actions`` can be bought. ``preorder_date``
    and ``orig`` become ``Properties.PreOrderReleaseDate`` and ``Properties.OriginalReleaseDate``,
    and are left out when ``None``. ``licence`` holds ``(entitlement_key, date)`` pairs for
    ``LicensingData.SatisfyingEntitlementKeys``; a ``None`` date leaves ``PreOrderReleaseDate``
    off that key.
    """
    properties: dict[str, Any] = {}
    if preorder_date is not None:
        properties["PreOrderReleaseDate"] = preorder_date
    if orig is not None:
        properties["OriginalReleaseDate"] = orig
    entry: dict[str, Any] = {"Actions": list(actions), "Properties": properties}
    keys = []
    for entitlement_key, date in licence:
        satisfying: dict[str, Any] = {"EntitlementKeys": [entitlement_key]}
        if date is not None:
            satisfying["PreOrderReleaseDate"] = date
        keys.append(satisfying)
    if keys:
        entry["LicensingData"] = {"SatisfyingEntitlementKeys": keys}
    return entry


def sku(
    sku_id: str = "0010",
    *,
    preorder: bool = False,
    bundled: Iterable[tuple[str, bool]] = (),
    availabilities: Iterable[dict] = (),
) -> dict:
    """One entry of a Display Catalog product's ``DisplaySkuAvailabilities``: a SKU and its offers.

    ``preorder`` is the SKU's ``IsPreOrder``. ``bundled`` holds ``(BigId, IsPrimary)`` pairs for
    ``BundledSkus``, which the store leaves out for a SKU that bundles nothing, as this does.
    """
    properties: dict[str, Any] = {"IsPreOrder": preorder}
    bundled_skus = [{"BigId": big_id, "IsPrimary": primary} for big_id, primary in bundled]
    if bundled_skus:
        properties["BundledSkus"] = bundled_skus
    return {
        "Sku": {"SkuId": sku_id, "Properties": properties},
        "Availabilities": list(availabilities),
    }


def dcat_product(
    pid: str,
    title: str,
    *,
    kind: str = "Game",
    orig: str | None = SENTINEL_DATE,
    related: Iterable[tuple[str, str]] = (),
    skus: Iterable[dict] = (),
) -> dict:
    """A Display Catalog product.

    ``kind`` is the ``ProductKind``: ``"Game"``, ``"Durable"`` (an add-on) or ``"PASS"``. ``orig``
    is ``MarketProperties[0].OriginalReleaseDate``, the placeholder unless given, and is left out
    when ``None``. ``related`` holds ``(RelatedProductId, RelationshipType)`` pairs and ``skus``
    the ``sku(...)`` entries.
    """
    market: dict[str, Any] = {}
    if orig is not None:
        market["OriginalReleaseDate"] = orig
    related_products = [
        {"RelatedProductId": related_id, "RelationshipType": relationship}
        for related_id, relationship in related
    ]
    if related_products:
        market["RelatedProducts"] = related_products
    return {
        "ProductId": pid,
        "ProductKind": kind,
        "LocalizedProperties": [{"ProductTitle": title}],
        "MarketProperties": [market],
        "DisplaySkuAvailabilities": list(skus),
    }


def emerald_product(pid: str, passes: dict[str, tuple[str | None, str | None]]) -> dict:
    """A response from xbox.com's product endpoint, which Game Pass dates are read from.

    ``passes`` maps each Game Pass product ID to ``(entryDateUTC, exitDateUTC)``. A ``None`` is
    left out, as the store leaves out an exit date while none is planned.
    """
    metadata: dict[str, dict[str, str]] = {}
    for pass_id, (entry, exit_) in passes.items():
        dates: dict[str, str] = {}
        if entry is not None:
            dates["entryDateUTC"] = entry
        if exit_ is not None:
            dates["exitDateUTC"] = exit_
        metadata[pass_id] = dates
    return {"productSummaries": [{"productId": pid, "passMetadataByPassProductId": metadata}]}


class FakeClient:
    """Stands in for ``http.Client``: answers the three services from in-memory tables.

    * Wishlist (``emerald.../xboxcomfd/wishlist/{id}``): ``wishlists[id]``. An unlisted ID is a
      ``FetchError`` with status 401, as an unreadable list is.
    * Display Catalog (``displaycatalog.../v7.0/products?bigIds=...``):
      ``{"Products": [catalog[id] for each requested ID that is in catalog]}``. IDs the catalog
      does not hold are dropped without a word, like the real service.
    * Game Pass product (``emerald.../xboxcomfd/products/{id}``): ``emerald_products[id]``. An
      unlisted ID is a ``NotFound``.

    A table value that is an ``Exception`` is raised instead of returned. Answers are deep
    copies, as a fresh HTTP response would be. A request to either emerald route made without
    ``emerald=True`` fails with status 400, as the service does when ``MS-CV`` is missing, and a
    URL that matches no route raises ``AssertionError``. Every call is appended to ``calls`` as
    ``(url, emerald)`` before it is answered.

    The tables are kept by reference, so a test may change them between calls.
    """

    def __init__(
        self,
        *,
        wishlists: dict[str, dict | Exception] | None = None,
        catalog: dict[str, dict] | None = None,
        emerald_products: dict[str, dict | Exception] | None = None,
    ) -> None:
        self.wishlists = {} if wishlists is None else wishlists
        self.catalog = {} if catalog is None else catalog
        self.emerald_products = {} if emerald_products is None else emerald_products
        self.calls: list[tuple[str, bool]] = []

    def get_json(self, url: str, *, emerald: bool = False) -> Any:
        self.calls.append((url, emerald))
        parts = urllib.parse.urlsplit(url)
        host, path = parts.hostname, parts.path
        if parts.scheme == "https" and host == _EMERALD_HOST:
            if path.startswith(_WISHLIST_PATH):
                self._require_emerald_headers(url, emerald)
                key = urllib.parse.unquote(path.removeprefix(_WISHLIST_PATH))
                if key not in self.wishlists:
                    raise FetchError(f"HTTP 401 from {host}", status=401, url=url)
                return self._answer(self.wishlists[key])
            if path.startswith(_PASS_PRODUCT_PATH):
                self._require_emerald_headers(url, emerald)
                key = urllib.parse.unquote(path.removeprefix(_PASS_PRODUCT_PATH))
                if key not in self.emerald_products:
                    raise NotFound(f"HTTP 404 from {host}", url=url)
                return self._answer(self.emerald_products[key])
        if parts.scheme == "https" and host == _CATALOG_HOST and path == _CATALOG_PATH:
            requested = urllib.parse.parse_qs(parts.query).get("bigIds", [])
            ids = [part for value in requested for part in value.split(",") if part]
            return self._answer({"Products": [self.catalog[i] for i in ids if i in self.catalog]})
        raise AssertionError(f"FakeClient has no route for {url}")

    @staticmethod
    def _require_emerald_headers(url: str, emerald: bool) -> None:
        if not emerald:
            raise FetchError("HTTP 400 from emerald.xboxservices.com", status=400, url=url)

    @staticmethod
    def _answer(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)
