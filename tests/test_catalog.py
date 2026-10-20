"""Tests for the Display Catalog: fetching products, and reading the fields the tool needs."""

import urllib.parse
from datetime import UTC, datetime

import pytest

from tests.factories import SENTINEL_DATE, FakeClient, availability, dcat_product, sku
from xbox_wishlist.catalog import (
    CATALOG_URL,
    base_candidates,
    bundle_ids,
    fetch_products,
    is_bundle,
    is_game,
    is_preorder,
    is_purchasable,
    licence_unlocks,
    listing_date,
    own_unlock,
    product_kind,
    title,
)
from xbox_wishlist.http import FetchError
from xbox_wishlist.model import Unlock


def unlock(*parts):
    """An ``Unlock`` at ``datetime(*parts)`` in UTC."""
    return Unlock(datetime(*parts, tzinfo=UTC))


# --- fetch_products -----------------------------------------------------------


def requested_ids(url):
    """The IDs a catalog URL asks for, in order."""
    [value] = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["bigIds"]
    return value.split(",")


class StubClient:
    """Answers every request with one fixed body, or raises it if it is an exception."""

    def __init__(self, answer):
        self.answer = answer

    def get_json(self, url, *, emerald=False):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_fetch_products_batches():
    ids = [f"9TEST{n:07d}" for n in range(250)]
    gone = {ids[7], ids[199]}  # IDs the service does not know are dropped without a word
    known = {pid: dcat_product(pid, f"Example {pid}") for pid in ids if pid not in gone}
    client = FakeClient(catalog=known)

    found = fetch_products(client, ids[::-1] + ids[:40], "US", "en-US")  # reversed, 40 repeated

    batches = [requested_ids(url) for url, _ in client.calls]
    assert [len(batch) for batch in batches] == [100, 100, 50]
    assert [pid for batch in batches for pid in batch] == ids  # each ID once, in order
    assert all(emerald is False for _, emerald in client.calls)  # the catalog wants no MS-CV
    assert found == known  # keyed by ProductId; the two dropped IDs are simply absent


def test_fetch_products_url():
    client = FakeClient()

    found = fetch_products(client, ["9TESTPREM001", "9TESTBASE001", "9TESTBASE001"], "GB", "en-GB")

    assert found == {}  # a catalog that holds none of them is not an error
    assert client.calls == [
        (
            "https://displaycatalog.mp.microsoft.com/v7.0/products"
            "?bigIds=9TESTBASE001,9TESTPREM001&market=GB&languages=en-GB",
            False,
        )
    ]


def test_catalog_url_template():
    assert CATALOG_URL.format(comma_ids="A,B", market="US", locale="en-US") == (
        "https://displaycatalog.mp.microsoft.com/v7.0/products?bigIds=A,B&market=US&languages=en-US"
    )


def test_fetch_products_quotes_every_value():
    # An unquoted & or , would add a parameter or an ID, and a space or a line break makes
    # http.client refuse the request.
    client = FakeClient()

    fetch_products(client, ["id with space", "a,b&c"], "U S", "en-US\r\nX-Injected: 1")

    [(url, _)] = client.calls
    assert url == (
        "https://displaycatalog.mp.microsoft.com/v7.0/products"
        "?bigIds=a%2Cb%26c,id%20with%20space&market=U%20S&languages=en-US%0D%0AX-Injected%3A%201"
    )


def test_fetch_products_with_nothing_to_ask_makes_no_request():
    client = FakeClient()

    assert fetch_products(client, [], "US", "en-US") == {}
    assert client.calls == []


def test_fetch_products_batch_size():
    ids = [f"9TEST{n:07d}" for n in range(7)]
    client = FakeClient(catalog={pid: dcat_product(pid, pid) for pid in ids})

    found = fetch_products(client, ids, "US", "en-US", batch_size=3)

    assert [len(requested_ids(url)) for url, _ in client.calls] == [3, 3, 1]
    assert set(found) == set(ids)


@pytest.mark.parametrize("size", [0, -5])
def test_fetch_products_rejects_a_batch_size_below_one(size):
    client = FakeClient()

    with pytest.raises(ValueError, match="batch_size"):
        fetch_products(client, ["9TESTBASE001"], "US", "en-US", batch_size=size)

    assert client.calls == []


def test_fetch_products_lets_failures_through():
    failure = FetchError("HTTP 503 from displaycatalog.mp.microsoft.com", status=503)

    with pytest.raises(FetchError) as excinfo:
        fetch_products(StubClient(failure), ["9TESTBASE001"], "US", "en-US")

    assert excinfo.value is failure


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "text",
        {},
        {"Products": None},
        {"Products": {"ProductId": "9TESTBASE001"}},
        {"Products": ["9TESTBASE001"]},
        {"Products": [{"LocalizedProperties": []}]},
        {"Products": [{"ProductId": 7}]},
        {"Products": [{"ProductId": ""}]},
    ],
)
def test_fetch_products_fails_on_a_response_of_the_wrong_shape(body):
    # An answer that is not a list of products is a change of format. Reading it as "the catalog
    # has none of them" would make every game look delisted and the run would still succeed.
    with pytest.raises(FetchError) as excinfo:
        fetch_products(StubClient(body), ["9TESTBASE001"], "US", "en-US")

    assert "displaycatalog.mp.microsoft.com" in str(excinfo.value)
    assert excinfo.value.status is None


# --- kinds and titles ---------------------------------------------------------


def test_kinds():
    game = dcat_product("9TESTBASE001", "Example Quest", kind="Game")
    addon = dcat_product("9TESTADDON01", "Example Quest Cosmetic Pack", kind="Durable")
    game_pass = dcat_product("9TESTPASS001", "Example Pass", kind="PASS")

    assert [product_kind(p) for p in (game, addon, game_pass)] == ["Game", "Durable", "PASS"]
    assert [is_game(p) for p in (game, addon, game_pass)] == [True, False, False]
    assert is_game(dcat_product("9TESTBASE002", "Example Quest II", kind="GAME")) is True


def test_title_is_stripped():
    assert title(dcat_product("9TESTBASE001", "  Example Quest \n")) == "Example Quest"


# --- own_unlock, is_purchasable, is_preorder, listing_date ----------------------


def test_own_unlock_preorder():
    p = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        skus=[
            sku(
                "0017",
                preorder=True,
                availabilities=[availability(preorder_date="2027-02-18T16:00:00.0000000Z")],
            )
        ],
    )

    assert own_unlock(p) == unlock(2027, 2, 18, 16)  # the product's own date is the placeholder
    assert is_preorder(p) is True
    assert is_purchasable(p) is True


def test_own_unlock_on_sale():
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        skus=[sku(availabilities=[availability(orig="2024-10-11T00:00:00.0000000Z")])],
    )

    result = own_unlock(p)

    assert result == unlock(2024, 10, 11)
    assert result.date_only is True
    assert is_purchasable(p) is True
    assert is_preorder(p) is False


def test_own_unlock_none_when_not_purchasable():
    # Dates on an availability that cannot be bought (a licence, or a listing that is only shown)
    # are not a moment the customer can play, even on a SKU that is a pre-order.
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        orig="2027-03-01T00:00:00.0000000Z",
        skus=[
            sku(
                "0017",
                preorder=True,
                availabilities=[
                    availability(
                        ("License", "Details"),
                        preorder_date="2027-02-18T16:00:00.0000000Z",
                        orig="2027-03-01T00:00:00.0000000Z",
                    )
                ],
            )
        ],
    )

    assert own_unlock(p) is None
    assert is_purchasable(p) is False
    assert is_preorder(p) is False
    assert listing_date(p) == unlock(2027, 3, 1)


def test_sentinel_on_sale():
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        skus=[sku(availabilities=[availability(preorder_date=SENTINEL_DATE, orig=SENTINEL_DATE)])],
    )

    assert is_purchasable(p) is True
    assert own_unlock(p) is None
    assert listing_date(p) is None


@pytest.mark.parametrize(
    ("preorder_sku", "preorder_date", "sale_date", "listing", "expected"),
    [
        pytest.param(
            True,
            "2027-04-07T04:00:00Z",
            "2027-04-08T00:00:00Z",
            "2027-04-08T00:00:00Z",
            "2027-04-07T04:00Z",
            id="a-preorders-own-date-wins",
        ),
        pytest.param(
            True,
            None,
            "2027-04-08T04:00:00Z",
            "2027-04-08T00:00:00Z",
            "2027-04-08T04:00Z",
            id="then-the-availability-date",
        ),
        pytest.param(
            True,
            SENTINEL_DATE,
            "2027-04-08T04:00:00Z",
            SENTINEL_DATE,
            "2027-04-08T04:00Z",
            id="a-placeholder-preorder-date-is-skipped",
        ),
        pytest.param(
            False, None, "2024-10-11T00:00:00Z", "2024-10-12T00:00:00Z", "2024-10-11", id="on-sale"
        ),
        pytest.param(
            False, None, None, "2024-10-12T00:00:00Z", "2024-10-12", id="then-the-listing-date"
        ),
        pytest.param(
            False,
            None,
            SENTINEL_DATE,
            "2024-10-12T00:00:00Z",
            "2024-10-12",
            id="a-placeholder-availability-date-is-skipped",
        ),
        pytest.param(
            False,
            "2027-01-01T05:00:00Z",
            None,
            "2024-10-12T00:00:00Z",
            "2024-10-12",
            id="a-preorder-date-counts-only-on-a-preorder-sku",
        ),
    ],
)
def test_own_unlock_precedence(preorder_sku, preorder_date, sale_date, listing, expected):
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        orig=listing,
        skus=[
            sku(
                preorder=preorder_sku,
                availabilities=[availability(preorder_date=preorder_date, orig=sale_date)],
            )
        ],
    )

    assert own_unlock(p).iso() == expected


def test_own_unlock_takes_the_earliest_of_several_dates():
    # Availabilities for different platforms or prices can disagree; the first moment anyone can
    # play is the one to report, whatever order the store lists them in.
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        skus=[
            sku(
                "0017",
                preorder=True,
                availabilities=[
                    availability(preorder_date="2027-02-23T16:00:00.0000000Z"),
                    availability(preorder_date=SENTINEL_DATE),
                    availability(preorder_date="2027-02-18T16:00:00.0000000Z"),
                ],
            )
        ],
    )

    assert own_unlock(p) == unlock(2027, 2, 18, 16)


def test_a_launched_game_is_no_longer_a_preorder():
    # After launch the pre-order SKU stays in the catalog but loses its Purchase action, and the
    # regular SKU sells. The spent SKU's date (here an early unlock) must not leak into the answer.
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        orig="2026-10-06T15:00:00.0000000Z",
        skus=[
            sku("0010", availabilities=[availability(orig="2026-10-06T15:00:00.0000000Z")]),
            sku(
                "0017",
                preorder=True,
                availabilities=[
                    availability(("Details",), preorder_date="2026-10-01T15:00:00.0000000Z")
                ],
            ),
        ],
    )

    assert is_purchasable(p) is True
    assert is_preorder(p) is False
    assert own_unlock(p) == unlock(2026, 10, 6, 15)


# --- is_bundle, bundle_ids, base_candidates -------------------------------------


def test_bundle_and_candidates():
    related = [("9TESTADDON01", "Parent"), ("9TESTBASE001", "Parent")]
    bundle = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        related=related,
        skus=[sku(bundled=[("9TESTADDON01", False), ("9TESTBASE001", False)])],
    )
    primary = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        related=related,
        skus=[sku(bundled=[("9TESTADDON01", False), ("9TESTBASE001", True)])],
    )
    plain = dcat_product("9TESTBASE001", "Example Quest")

    assert is_bundle(bundle) is True
    assert base_candidates(bundle) == ["9TESTADDON01", "9TESTBASE001"]
    assert base_candidates(primary) == ["9TESTBASE001", "9TESTADDON01"]  # the primary comes first
    assert is_bundle(plain) is False  # a base game bundles nothing
    assert base_candidates(plain) == []


def test_base_candidates_skip_the_product_itself_and_other_links():
    p = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        related=[
            ("9TESTSELL001", "SellableBy"),
            ("9TESTPREM001", "Parent"),
            ("9TESTEXT0001", "Extends"),
            ("9TESTADDON01", "addOnParent"),
            ("9TESTSTD0001", "Bundle"),
        ],
        skus=[sku(bundled=[("9TESTPREM001", False), ("9TESTBASE001", False)])],
    )

    # Parent and Extends links, then the rest of what the SKU bundles; never the product itself.
    assert base_candidates(p) == ["9TESTEXT0001", "9TESTBASE001"]


def test_base_candidates_ignore_bundled_entries_without_a_usable_id():
    p = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        skus=[sku(bundled=[("9TESTBASE001", False)])],
    )
    bundled = p["DisplaySkuAvailabilities"][0]["Sku"]["Properties"]["BundledSkus"]
    bundled += [{"IsPrimary": True}, {"BigId": 7, "IsPrimary": True}, {"BigId": ""}, {"BigId": 0}]

    assert is_bundle(p) is True  # the SKU still says it bundles something
    assert base_candidates(p) == ["9TESTBASE001"]


def test_bundle_ids_keep_their_order_without_repeats():
    base = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        related=[
            ("9TESTSTD0001", "Bundle"),
            ("9TESTADDON01", "addOnParent"),
            ("9TESTPREM001", "Bundle"),
            ("9TESTSTD0001", "Bundle"),
            ("9TESTSELL001", "SellableBy"),
        ],
    )

    assert bundle_ids(base) == ["9TESTSTD0001", "9TESTPREM001"]
    assert bundle_ids(dcat_product("9TESTBASE002", "Example Quest II")) == []


# --- licence_unlocks ------------------------------------------------------------


def test_licence_unlocks():
    # Several keys usually share one unlock (the Standard and Deluxe editions and the passes), and
    # the store writes the same instant with and without the fraction.
    p = dcat_product(
        "9TESTBASE001",
        "Example Quest",
        skus=[
            sku(
                availabilities=[
                    availability(
                        ("License", "Browse", "Details"),
                        licence=[
                            ("big:9TESTSTD0001:0017", "2027-05-19T04:00:00.0000000Z"),
                            ("big:9TESTDLX0001:0017", "2027-05-19T04:00:00Z"),
                            ("big:9TESTPREM001:0017", "2027-05-15T04:00:00.0000000Z"),
                        ],
                    ),
                    availability(
                        ("License",), licence=[("big:9TESTPASS001:0001", "2027-05-19T04:00:00Z")]
                    ),
                    availability(("License",), licence=[("big:9TESTLATE001:0001", SENTINEL_DATE)]),
                    availability(("License",), licence=[("big:9TESTNONE001:0001", None)]),
                    availability(("Details",)),
                ]
            )
        ],
    )

    assert licence_unlocks(p) == [unlock(2027, 5, 15, 4), unlock(2027, 5, 19, 4)]
    assert licence_unlocks(dcat_product("9TESTBASE002", "Example Quest II")) == []


# --- tolerance of the service's data --------------------------------------------

ODD_PRODUCTS = {
    "nothing": {},
    "nulls": {
        "ProductId": None,
        "ProductKind": None,
        "LocalizedProperties": None,
        "MarketProperties": None,
        "DisplaySkuAvailabilities": None,
    },
    "wrong-types": {
        "ProductKind": 7,
        "LocalizedProperties": [None, {"ProductTitle": 7}],
        "MarketProperties": ["text"],
        "DisplaySkuAvailabilities": "text",
    },
    "junk-inside": {
        "LocalizedProperties": [{"ProductTitle": None}],
        "MarketProperties": [
            {
                "OriginalReleaseDate": 5,
                "RelatedProducts": [
                    None,
                    "text",
                    {},
                    {"RelatedProductId": 7, "RelationshipType": "Bundle"},
                    {"RelatedProductId": "9TESTBASE001", "RelationshipType": None},
                ],
            }
        ],
        "DisplaySkuAvailabilities": [
            None,
            {"Sku": None, "Availabilities": None},
            {"Sku": {"Properties": {"BundledSkus": [None, "text"], "IsPreOrder": "true"}}},
            {
                "Sku": {"Properties": None},
                "Availabilities": [
                    None,
                    {"Actions": None, "Properties": None, "LicensingData": None},
                    {
                        "Properties": {"PreOrderReleaseDate": 5},
                        "LicensingData": {
                            "SatisfyingEntitlementKeys": [None, {"PreOrderReleaseDate": 5}]
                        },
                    },
                ],
            },
        ],
    },
}


@pytest.mark.parametrize("p", ODD_PRODUCTS.values(), ids=list(ODD_PRODUCTS))
def test_accessors_tolerate_missing_and_odd_fields(p):
    # The service leaves out whatever a product does not have, and raw JSON can hold any type:
    # every accessor answers "nothing" rather than raising.
    assert title(p) == ""
    assert product_kind(p) == ""
    assert is_game(p) is False
    assert is_bundle(p) is False
    assert bundle_ids(p) == []
    assert base_candidates(p) == []
    assert is_purchasable(p) is False
    assert is_preorder(p) is False
    assert own_unlock(p) is None
    assert listing_date(p) is None
    assert licence_unlocks(p) == []


# --- the response as the service serves it --------------------------------------
# Hand-written in the service's own shape (invented IDs, titles and dates), so the accessors
# are checked against the real layout and not only against the builders that mirror it.

PREORDER_AS_SERVED = {
    "ProductId": "9TESTPREORD1",
    "ProductKind": "Game",
    "LocalizedProperties": [{"ProductTitle": "Example Quest"}],
    "MarketProperties": [
        {
            "OriginalReleaseDate": "2027-06-10T17:00:00.0000000Z",
            "RelatedProducts": [{"RelatedProductId": "9TESTBASE001", "RelationshipType": "Parent"}],
        }
    ],
    "DisplaySkuAvailabilities": [
        {
            "Sku": {
                "SkuId": "0017",
                "Properties": {
                    "IsPreOrder": True,
                    "XboxXPA": False,
                    "BundledSkus": [
                        {"BigId": "9TESTBASE001", "IsPrimary": True},
                        {"BigId": "9TESTBONUS01", "IsPrimary": False},
                    ],
                },
                "MarketProperties": [{"FirstAvailableDate": "2027-06-10T17:00:00.0000000Z"}],
            },
            "Availabilities": [
                {
                    "Actions": ["Details", "Purchase", "Browse", "Curate", "Redeem"],
                    "Conditions": {
                        "StartDate": "2026-12-01T04:00:00.0000000Z",
                        "EndDate": "2027-06-10T16:59:59.0000000Z",
                    },
                    "Properties": {
                        "PreOrderReleaseDate": "2027-06-10T17:00:00.0000000Z",
                        "OriginalReleaseDate": "2027-06-10T17:00:00.0000000Z",
                    },
                    "OrderManagementData": {"Price": {"ListPrice": 59.99, "CurrencyCode": "USD"}},
                }
            ],
        }
    ],
}

BASE_AS_SERVED = {
    "ProductId": "9TESTBASE001",
    "ProductKind": "Game",
    "LocalizedProperties": [{"ProductTitle": "Example Quest"}],
    "MarketProperties": [
        {
            "OriginalReleaseDate": "9998-12-30T00:00:00.0000000Z",
            "RelatedProducts": [
                {"RelatedProductId": "9TESTSTD0001", "RelationshipType": "Bundle"},
                {"RelatedProductId": "9TESTPREM001", "RelationshipType": "Bundle"},
            ],
        }
    ],
    "DisplaySkuAvailabilities": [
        {
            "Sku": {"SkuId": "0010", "Properties": {"IsPreOrder": False}},
            "Availabilities": [
                {
                    "Actions": ["License", "Browse", "Details"],
                    "Conditions": {
                        "StartDate": "2026-12-01T04:00:00.0000000Z",
                        "EndDate": "9998-12-30T00:00:00.0000000Z",
                    },
                    "LicensingData": {
                        "SatisfyingEntitlementKeys": [
                            {
                                "EntitlementKeys": ["big:9TESTSTD0001:0017"],
                                "PreOrderReleaseDate": "2027-06-10T17:00:00.0000000Z",
                            }
                        ]
                    },
                },
                {
                    "Actions": ["License", "Browse", "Details"],
                    "LicensingData": {
                        "SatisfyingEntitlementKeys": [
                            {
                                "EntitlementKeys": ["big:9TESTPREM001:0017"],
                                "PreOrderReleaseDate": "2027-06-08T17:00:00.0000000Z",
                            }
                        ]
                    },
                },
            ],
        }
    ],
}


def test_reads_a_preorder_as_the_store_serves_it():
    p = PREORDER_AS_SERVED

    assert (title(p), product_kind(p), is_game(p)) == ("Example Quest", "Game", True)
    assert is_preorder(p) is True
    assert is_purchasable(p) is True
    assert own_unlock(p) == unlock(2027, 6, 10, 17)
    assert listing_date(p) == unlock(2027, 6, 10, 17)
    assert is_bundle(p) is True
    assert base_candidates(p) == ["9TESTBASE001", "9TESTBONUS01"]
    assert licence_unlocks(p) == []


def test_reads_a_base_game_as_the_store_serves_it():
    p = BASE_AS_SERVED

    assert is_bundle(p) is False
    assert bundle_ids(p) == ["9TESTSTD0001", "9TESTPREM001"]
    assert licence_unlocks(p) == [unlock(2027, 6, 8, 17), unlock(2027, 6, 10, 17)]
    assert is_purchasable(p) is False
    assert own_unlock(p) is None
    assert listing_date(p) is None
