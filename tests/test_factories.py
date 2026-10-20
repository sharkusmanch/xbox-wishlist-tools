"""Tests for the shared test doubles.

Later tasks lean on ``FakeClient`` to stand in for the three services, so its routing is
pinned here: what it answers, what it refuses, and what it records.
"""

import pytest

from tests.factories import (
    SENTINEL_DATE,
    TEST_LIST_ID,
    FakeClient,
    availability,
    dcat_product,
    emerald_product,
    sku,
    summary,
    wishlist_payload,
)
from xbox_wishlist.http import FetchError, NotFound
from xbox_wishlist.wishlist import parse_wishlist, parse_wishlist_id

WISHLIST_URL = (
    f"https://emerald.xboxservices.com/xboxcomfd/wishlist/{TEST_LIST_ID}?locale=en-US&details=true"
)
CATALOG_URL = (
    "https://displaycatalog.mp.microsoft.com/v7.0/products?bigIds={ids}&market=US&languages=en-US"
)
PASS_URL = "https://emerald.xboxservices.com/xboxcomfd/products/{pid}?locale=en-US"

BASE = {"ProductId": "9TESTBASE001", "kind": "base"}
PREMIUM = {"ProductId": "9TESTPREM001", "kind": "premium"}

# --- builders -----------------------------------------------------------------


def test_test_list_id_is_a_valid_invented_id():
    assert len(TEST_LIST_ID) == 65
    assert parse_wishlist_id(TEST_LIST_ID) == TEST_LIST_ID


def test_wishlist_payload_is_what_parse_wishlist_reads():
    summaries = [summary("9TEST0000001", "Example Quest")]
    payload = wishlist_payload(
        [
            ("9TEST0000001", "0010", "2026-10-19T08:00:00Z"),
            ("9TEST0000002", "0020", "2026-10-20T08:00:00Z"),
        ],
        summaries,
    )

    [wishlist] = payload["wishlists"]
    assert wishlist["id"] == TEST_LIST_ID
    assert wishlist["isDefault"] is True
    assert wishlist["products"][0]["productId"] == "9TEST0000001"
    assert wishlist["products"][0]["skuId"] == "0010"
    assert wishlist["products"][0]["addedDate"] == "2026-10-19T08:00:00Z"
    assert payload["productSummaries"] == summaries
    assert [item.product_id for item in parse_wishlist(payload)] == ["9TEST0000001", "9TEST0000002"]


def test_wishlist_payload_list_id_and_defaults():
    payload = wishlist_payload([], list_id="OTHERLIST")

    assert payload["wishlists"][0]["id"] == "OTHERLIST"
    assert payload["wishlists"][0]["products"] == []
    assert payload["productSummaries"] == []


def test_summary_defaults_and_options():
    plain = summary("9TEST0000001", "Example Quest")
    assert plain["productId"] == "9TEST0000001"
    assert plain["title"] == "Example Quest"
    assert plain["productKind"] == "Game"
    assert plain["availableOn"] == ["XboxSeriesX", "PC"]
    assert "releaseDate" not in plain  # a product with no purchasable SKU has none

    dated = summary(
        "9TEST0000002",
        "Example Quest II",
        release_date="2027-01-15T05:00:00Z",
        kind="Durable",
        available_on=("XboxOne",),
    )
    assert dated["releaseDate"] == "2027-01-15T05:00:00Z"
    assert dated["productKind"] == "Durable"
    assert dated["availableOn"] == ["XboxOne"]


def test_availability_defaults_and_options():
    assert availability() == {"Actions": ["Details", "Purchase"], "Properties": {}}

    full = availability(
        ("License", "Details"),
        preorder_date="2027-02-18T16:00:00.0000000Z",
        orig="2027-02-23T00:00:00.0000000Z",
        licence=[
            ("big:9TESTBASE001:0017", "2027-02-19T04:00:00.0000000Z"),
            ("big:9TESTPREM001:0017", None),
        ],
    )
    assert full == {
        "Actions": ["License", "Details"],
        "Properties": {
            "PreOrderReleaseDate": "2027-02-18T16:00:00.0000000Z",
            "OriginalReleaseDate": "2027-02-23T00:00:00.0000000Z",
        },
        "LicensingData": {
            "SatisfyingEntitlementKeys": [
                {
                    "EntitlementKeys": ["big:9TESTBASE001:0017"],
                    "PreOrderReleaseDate": "2027-02-19T04:00:00.0000000Z",
                },
                {"EntitlementKeys": ["big:9TESTPREM001:0017"]},  # a key with no date
            ]
        },
    }


def test_sku_defaults_and_options():
    assert sku() == {
        "Sku": {"SkuId": "0010", "Properties": {"IsPreOrder": False}},  # no BundledSkus key at all
        "Availabilities": [],
    }

    bundle = sku(
        "0017",
        preorder=True,
        bundled=[("9TESTBASE001", True), ("9TESTADDON01", False)],
        availabilities=[availability()],
    )
    assert bundle == {
        "Sku": {
            "SkuId": "0017",
            "Properties": {
                "IsPreOrder": True,
                "BundledSkus": [
                    {"BigId": "9TESTBASE001", "IsPrimary": True},
                    {"BigId": "9TESTADDON01", "IsPrimary": False},
                ],
            },
        },
        "Availabilities": [availability()],
    }


def test_dcat_product_defaults_and_options():
    assert SENTINEL_DATE == "9998-12-30T00:00:00.0000000Z"
    assert dcat_product("9TESTBASE001", "Example Quest") == {
        "ProductId": "9TESTBASE001",
        "ProductKind": "Game",
        "LocalizedProperties": [{"ProductTitle": "Example Quest"}],
        "MarketProperties": [{"OriginalReleaseDate": SENTINEL_DATE}],
        "DisplaySkuAvailabilities": [],
    }

    full = dcat_product(
        "9TESTPREM001",
        "Example Quest Premium Edition",
        kind="Durable",
        orig="2027-02-18T16:00:00.0000000Z",
        related=[("9TESTBASE001", "Parent"), ("9TESTSTD0001", "Bundle")],
        skus=[sku()],
    )
    assert full == {
        "ProductId": "9TESTPREM001",
        "ProductKind": "Durable",
        "LocalizedProperties": [{"ProductTitle": "Example Quest Premium Edition"}],
        "MarketProperties": [
            {
                "OriginalReleaseDate": "2027-02-18T16:00:00.0000000Z",
                "RelatedProducts": [
                    {"RelatedProductId": "9TESTBASE001", "RelationshipType": "Parent"},
                    {"RelatedProductId": "9TESTSTD0001", "RelationshipType": "Bundle"},
                ],
            }
        ],
        "DisplaySkuAvailabilities": [sku()],
    }
    # `orig=None` leaves the date out, as the store does for a product with none.
    assert dcat_product("9TESTBASE001", "Example Quest", orig=None)["MarketProperties"] == [{}]


def test_emerald_product():
    product = emerald_product(
        "9TESTBASE001",
        {
            "9TESTPASS001": ("2027-02-23T16:00:00Z", "2027-03-01T00:00:00Z"),
            "9TESTPASS002": ("2027-02-23T16:00:00Z", None),  # no exit planned: the key is absent
            "9TESTPASS003": (None, None),
        },
    )

    assert product == {
        "productSummaries": [
            {
                "productId": "9TESTBASE001",
                "passMetadataByPassProductId": {
                    "9TESTPASS001": {
                        "entryDateUTC": "2027-02-23T16:00:00Z",
                        "exitDateUTC": "2027-03-01T00:00:00Z",
                    },
                    "9TESTPASS002": {"entryDateUTC": "2027-02-23T16:00:00Z"},
                    "9TESTPASS003": {},
                },
            }
        ]
    }
    assert emerald_product("9TESTBASE001", {})["productSummaries"][0] == {
        "productId": "9TESTBASE001",
        "passMetadataByPassProductId": {},
    }


# --- FakeClient: wishlist route -------------------------------------------------


def test_fake_serves_a_registered_wishlist():
    payload = wishlist_payload([("9TEST0000001", "0010", "2026-10-19T08:00:00Z")])
    client = FakeClient(wishlists={TEST_LIST_ID: payload})

    assert client.get_json(WISHLIST_URL, emerald=True) == payload


def test_fake_wishlist_missing_is_401():
    client = FakeClient()

    with pytest.raises(FetchError) as excinfo:
        client.get_json(WISHLIST_URL, emerald=True)

    assert excinfo.value.status == 401
    assert not isinstance(excinfo.value, NotFound)
    assert excinfo.value.url == WISHLIST_URL
    assert TEST_LIST_ID not in str(excinfo.value)  # like the real client, the message omits the URL


def test_fake_wishlist_exception_value_is_raised():
    failure = FetchError("HTTP 503 from emerald.xboxservices.com", status=503)
    client = FakeClient(wishlists={TEST_LIST_ID: failure})

    with pytest.raises(FetchError) as excinfo:
        client.get_json(WISHLIST_URL, emerald=True)

    assert excinfo.value is failure


def test_fake_wishlist_id_is_decoded_from_the_path():
    client = FakeClient(wishlists={"id/with?odd chars": {"wishlists": []}})

    url = "https://emerald.xboxservices.com/xboxcomfd/wishlist/id%2Fwith%3Fodd%20chars?locale=en-US"
    assert client.get_json(url, emerald=True) == {"wishlists": []}


# --- FakeClient: catalog route --------------------------------------------------


def test_fake_catalog_returns_known_products_and_drops_unknown_ids():
    client = FakeClient(catalog={"9TESTBASE001": BASE, "9TESTPREM001": PREMIUM})

    result = client.get_json(CATALOG_URL.format(ids="9TESTPREM001,9TESTGONE001,9TESTBASE001"))

    assert result == {"Products": [PREMIUM, BASE]}  # requested order, the unknown ID silently gone


def test_fake_catalog_reads_ids_however_the_commas_are_written():
    client = FakeClient(catalog={"9TESTBASE001": BASE, "9TESTPREM001": PREMIUM})

    literal = client.get_json(CATALOG_URL.format(ids="9TESTBASE001,9TESTPREM001"))
    encoded = client.get_json(CATALOG_URL.format(ids="9TESTBASE001%2C9TESTPREM001"))

    assert literal == encoded == {"Products": [BASE, PREMIUM]}


def test_fake_catalog_with_nothing_found_or_asked_is_an_empty_list():
    client = FakeClient(catalog={"9TESTBASE001": BASE})

    assert client.get_json(CATALOG_URL.format(ids="9TESTGONE001")) == {"Products": []}
    no_ids = "https://displaycatalog.mp.microsoft.com/v7.0/products?market=US&languages=en-US"
    assert client.get_json(no_ids) == {"Products": []}


def test_fake_catalog_needs_no_emerald_headers():
    client = FakeClient(catalog={"9TESTBASE001": BASE})

    plain = client.get_json(CATALOG_URL.format(ids="9TESTBASE001"), emerald=False)
    flagged = client.get_json(CATALOG_URL.format(ids="9TESTBASE001"), emerald=True)

    assert plain == flagged == {"Products": [BASE]}


# --- FakeClient: Game Pass product route ---------------------------------------


def test_fake_serves_a_registered_game_pass_product():
    product = {"productSummaries": [{"productId": "9TESTBASE001"}]}
    client = FakeClient(emerald_products={"9TESTBASE001": product})

    assert client.get_json(PASS_URL.format(pid="9TESTBASE001"), emerald=True) == product


def test_fake_game_pass_missing_is_404():
    client = FakeClient()
    url = PASS_URL.format(pid="9TESTBASE001")

    with pytest.raises(NotFound) as excinfo:
        client.get_json(url, emerald=True)

    assert excinfo.value.status == 404
    assert excinfo.value.url == url


def test_fake_game_pass_exception_value_is_raised():
    failure = FetchError("HTTP 503 from emerald.xboxservices.com", status=503)
    client = FakeClient(emerald_products={"9TESTBASE001": failure, "9TESTPREM001": NotFound()})

    with pytest.raises(FetchError) as excinfo:
        client.get_json(PASS_URL.format(pid="9TESTBASE001"), emerald=True)
    assert excinfo.value is failure
    with pytest.raises(NotFound):
        client.get_json(PASS_URL.format(pid="9TESTPREM001"), emerald=True)


# --- FakeClient: behaviour common to every route ---------------------------------


@pytest.mark.parametrize("url", [WISHLIST_URL, PASS_URL.format(pid="9TESTBASE001")])
def test_fake_refuses_emerald_requests_sent_without_the_emerald_headers(url):
    # The real service answers 400 "Header MS-CV is missing" to a request without them.
    client = FakeClient(
        wishlists={TEST_LIST_ID: wishlist_payload([])},
        emerald_products={"9TESTBASE001": {}},
    )

    with pytest.raises(FetchError) as excinfo:
        client.get_json(url)

    assert excinfo.value.status == 400
    assert client.calls == [(url, False)]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/xboxcomfd/wishlist/x",
        "https://example.test/xboxcomfd/products/x",
        "https://example.test/v7.0/products?bigIds=x",
        "https://emerald.xboxservices.com/xboxcomfd/other/x",
        "https://displaycatalog.mp.microsoft.com/v7.0/other?bigIds=x",
        "http://emerald.xboxservices.com/xboxcomfd/wishlist/x",
        "http://displaycatalog.mp.microsoft.com/v7.0/products?bigIds=x",
    ],
)
def test_fake_fails_loudly_on_a_url_it_cannot_route(url):
    client = FakeClient()

    with pytest.raises(AssertionError, match="no route"):
        client.get_json(url, emerald=True)

    assert client.calls == [(url, True)]  # still recorded


def test_fake_records_every_call_in_order():
    client = FakeClient(catalog={"9TESTBASE001": BASE})
    catalog_url = CATALOG_URL.format(ids="9TESTBASE001")
    pass_url = PASS_URL.format(pid="9TESTBASE001")

    client.get_json(catalog_url)
    with pytest.raises(FetchError):
        client.get_json(WISHLIST_URL, emerald=True)  # failures are recorded too
    with pytest.raises(NotFound):
        client.get_json(pass_url, emerald=True)

    assert client.calls == [(catalog_url, False), (WISHLIST_URL, True), (pass_url, True)]


def test_fake_hands_out_copies_like_a_fresh_http_response():
    payload = wishlist_payload([("9TEST0000001", "0010", "2026-10-19T08:00:00Z")])
    client = FakeClient(
        wishlists={TEST_LIST_ID: payload},
        catalog={"9TESTBASE001": BASE},
    )

    first = client.get_json(WISHLIST_URL, emerald=True)
    first["wishlists"][0]["products"].clear()
    client.get_json(CATALOG_URL.format(ids="9TESTBASE001"))["Products"][0]["kind"] = "changed"

    assert client.get_json(WISHLIST_URL, emerald=True)["wishlists"][0]["products"] != []
    assert client.get_json(CATALOG_URL.format(ids="9TESTBASE001")) == {"Products": [BASE]}
    assert BASE["kind"] == "base"


def test_fake_clients_do_not_share_state():
    first, second = FakeClient(), FakeClient()

    first.wishlists["x"] = {}
    first.catalog["y"] = {}
    first.emerald_products["z"] = {}
    first.calls.append(("https://example.test/", False))

    assert second.wishlists == {}
    assert second.catalog == {}
    assert second.emerald_products == {}
    assert second.calls == []


def test_fake_tables_can_be_changed_between_calls():
    wishlists = {}
    client = FakeClient(wishlists=wishlists)

    with pytest.raises(FetchError):
        client.get_json(WISHLIST_URL, emerald=True)
    wishlists[TEST_LIST_ID] = wishlist_payload([])  # the list becomes readable

    assert client.get_json(WISHLIST_URL, emerald=True) == wishlist_payload([])
