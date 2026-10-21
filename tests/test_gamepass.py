"""Tests for Game Pass windows read from xbox.com's product endpoint."""

import logging
from datetime import UTC, datetime

import pytest

from tests.factories import FakeClient, emerald_product
from xbox_wishlist.gamepass import GAMEPASS_URL, PassEntry, fetch_pass_entries
from xbox_wishlist.http import FetchError, NotFound

PRODUCTS_URL = "https://emerald.xboxservices.com/xboxcomfd/products"

ENTERS = datetime(2027, 2, 23, 16, tzinfo=UTC)


def summary_of(product_id, passes):
    """The one ``productSummaries`` entry ``emerald_product`` builds for ``product_id``."""
    return emerald_product(product_id, passes)["productSummaries"][0]


def test_pass_entries():
    enters = "2027-02-23T16:00:00Z"
    product = emerald_product(
        "9TESTBASE001",
        {
            "9TESTPASS003": (enters, None),
            "9TESTPASS001": (enters, "2027-03-01T00:00:00Z"),
            "9TESTPASS002": (enters, None),
        },
    )
    client = FakeClient(emerald_products={"9TESTBASE001": product})

    entries = fetch_pass_entries(client, "9TESTBASE001", "en-US")

    assert entries == [
        PassEntry("9TESTPASS001", ENTERS, datetime(2027, 3, 1, tzinfo=UTC)),
        PassEntry("9TESTPASS002", ENTERS, None),
        PassEntry("9TESTPASS003", ENTERS, None),
    ]
    assert client.calls == [(f"{PRODUCTS_URL}/9TESTBASE001?locale=en-US", True)]


def test_pass_entries_not_found_is_empty():
    # A product emerald does not know simply has no Game Pass information.
    client = FakeClient(emerald_products={"9TESTBASE002": NotFound()})

    assert fetch_pass_entries(FakeClient(), "9TESTBASE001", "en-US") == []
    assert fetch_pass_entries(client, "9TESTBASE002", "en-US") == []


def test_pass_entries_not_found_is_logged(caplog):
    # A gap in the data is only a gap, but not a silent one. The warning names the product, and
    # carries neither the URL nor anything else the request held.
    known = emerald_product("9TESTBASE001", {"9TESTPASS001": ("2027-02-23T16:00:00Z", None)})
    client = FakeClient(emerald_products={"9TESTBASE001": known})

    with caplog.at_level(logging.WARNING):
        fetch_pass_entries(client, "9TESTBASE001", "en-US")
        assert caplog.records == []  # a product that is found has nothing to warn about
        fetch_pass_entries(client, "9TESTBASE002", "en-US")

    [record] = caplog.records
    assert (record.name, record.levelno) == ("xbox_wishlist.gamepass", logging.WARNING)
    assert "9TESTBASE002" in record.getMessage()
    assert "http" not in record.getMessage().lower()


def test_pass_entries_other_failures_propagate():
    failure = FetchError("HTTP 503 from emerald.xboxservices.com", status=503)
    client = FakeClient(emerald_products={"9TESTBASE001": failure})

    with pytest.raises(FetchError) as excinfo:
        fetch_pass_entries(client, "9TESTBASE001", "en-US")

    assert excinfo.value is failure
    assert not isinstance(excinfo.value, NotFound)


def test_gamepass_url_template():
    assert GAMEPASS_URL.format(product_id="9TESTBASE001", locale="en-US") == (
        f"{PRODUCTS_URL}/9TESTBASE001?locale=en-US"
    )


def test_fetch_pass_entries_quotes_the_id_and_the_locale():
    client = FakeClient()

    assert fetch_pass_entries(client, "id/with?odd chars", "en US&x=1") == []

    assert client.calls == [
        (f"{PRODUCTS_URL}/id%2Fwith%3Fodd%20chars?locale=en%20US%26x%3D1", True)
    ]


def test_pass_entries_as_the_store_serves_them():
    # Hand-written in the service's own shape (invented IDs, titles and dates).
    served = {
        "productSummaries": [
            {
                "productId": "9TESTBASE001",
                "title": "Example Quest",
                "productKind": "Game",
                "availableOn": ["XboxSeriesX", "PC"],
                "includedWithPassesProductIds": [],
                "passMetadataByPassProductId": {
                    "9TESTPASS002": {
                        "entryDateUTC": "2027-06-10T17:00:00Z",
                        "exitDateUTC": "2028-01-01T00:00:00Z",
                    },
                    "9TESTPASS001": {"entryDateUTC": "2027-06-10T17:00:00Z"},
                },
                "preferredSkuId": "0010",
            }
        ],
        "skuSummaries": [],
        "availabilitySummaries": [],
    }
    client = FakeClient(emerald_products={"9TESTBASE001": served})

    assert fetch_pass_entries(client, "9TESTBASE001", "en-US") == [
        PassEntry("9TESTPASS001", datetime(2027, 6, 10, 17, tzinfo=UTC), None),
        PassEntry(
            "9TESTPASS002", datetime(2027, 6, 10, 17, tzinfo=UTC), datetime(2028, 1, 1, tzinfo=UTC)
        ),
    ]


def test_pass_entries_read_the_summary_for_the_product_else_the_first():
    mine = summary_of("9TESTBASE001", {"9TESTPASS001": ("2027-02-23T16:00:00Z", None)})
    other = summary_of("9TESTOTHER01", {"9TESTPASS009": ("2027-01-01T00:00:00Z", None)})
    client = FakeClient(
        emerald_products={
            "9TESTBASE001": {"productSummaries": [other, mine]},
            "9TESTBASE002": {"productSummaries": [other, mine]},
        }
    )

    [matched] = fetch_pass_entries(client, "9TESTBASE001", "en-US")
    [first] = fetch_pass_entries(client, "9TESTBASE002", "en-US")  # no summary for this ID

    assert (matched.pass_id, matched.entry) == ("9TESTPASS001", ENTERS)
    assert (first.pass_id, first.entry) == ("9TESTPASS009", datetime(2027, 1, 1, tzinfo=UTC))


def test_pass_entry_dates_that_are_missing_or_unusable_are_none():
    served = {
        "productSummaries": [
            {
                "productId": "9TESTBASE001",
                "passMetadataByPassProductId": {
                    "9TESTPASS001": {
                        "entryDateUTC": "garbage",
                        "exitDateUTC": "9998-12-30T00:00:00Z",  # the store's "no date"
                    },
                    "9TESTPASS002": {"exitDateUTC": "2027-03-01T00:00:00Z"},
                    "9TESTPASS003": {},
                    "9TESTPASS004": None,
                },
            }
        ]
    }
    client = FakeClient(emerald_products={"9TESTBASE001": served})

    # A pass is still listed when the store gives it no dates: that it is a pass is the news.
    assert fetch_pass_entries(client, "9TESTBASE001", "en-US") == [
        PassEntry("9TESTPASS001", None, None),
        PassEntry("9TESTPASS002", None, datetime(2027, 3, 1, tzinfo=UTC)),
        PassEntry("9TESTPASS003", None, None),
        PassEntry("9TESTPASS004", None, None),
    ]


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "text",
        {},
        {"productSummaries": None},
        {"productSummaries": []},
        {"productSummaries": [None, "text"]},
        {"productSummaries": [{"productId": "9TESTBASE001"}]},
        {"productSummaries": [{"productId": "9TESTBASE001", "passMetadataByPassProductId": None}]},
        {"productSummaries": [{"productId": "9TESTBASE001", "passMetadataByPassProductId": []}]},
        {"productSummaries": [{"productId": "9TESTBASE001", "passMetadataByPassProductId": {}}]},
    ],
)
def test_no_pass_metadata_is_an_empty_list(body):
    # A game that is on no pass has nothing to say, and one odd product must not stop a run
    # whose job is mostly the dates: Game Pass is detail, so a gap here is only a gap.
    client = FakeClient(emerald_products={"9TESTBASE001": body})

    assert fetch_pass_entries(client, "9TESTBASE001", "en-US") == []
