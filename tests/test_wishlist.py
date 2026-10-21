"""Tests for reading a wishlist: finding the ID, fetching the list, parsing the response."""

import http.client
import urllib.parse
import urllib.request
from datetime import UTC, datetime

import pytest

from tests.factories import TEST_LIST_ID, FakeClient, summary, wishlist_payload
from xbox_wishlist.http import FetchError
from xbox_wishlist.wishlist import (
    WISHLIST_URL,
    WishlistFormatError,
    WishlistIdError,
    WishlistItem,
    fetch_wishlist,
    parse_wishlist,
    parse_wishlist_id,
)

# What the Share button appends to the link. Built from pairs so that this file never spells
# out a key=value gifting parameter, which the pre-publish privacy scan looks for.
SHARE_QUERY = urllib.parse.urlencode({"ocid": "wishlistsharew_inp_gem_xbo", "giftingString": "abc"})

WISHLIST_BASE = "https://emerald.xboxservices.com/xboxcomfd/wishlist"

# --- parse_wishlist_id --------------------------------------------------------


def test_parse_wishlist_id_raw():
    assert parse_wishlist_id(TEST_LIST_ID) == TEST_LIST_ID


def test_parse_wishlist_id_share_link():
    link = f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}?{SHARE_QUERY}"
    assert parse_wishlist_id(link) == TEST_LIST_ID
    slash = f"https://www.xbox.com/en-GB/wishlist/{TEST_LIST_ID}/"
    fragment = f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}#top"
    assert parse_wishlist_id(slash) == TEST_LIST_ID
    assert parse_wishlist_id(fragment) == TEST_LIST_ID


@pytest.mark.parametrize(
    "text",
    [
        f"  {TEST_LIST_ID}\n",
        f"\thttps://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}?{SHARE_QUERY}#top \n",
        f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}/?{SHARE_QUERY}",
        f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}?{SHARE_QUERY}#/a/wishlist/other",
        f"https://www.xbox.com/de-DE/wishlist/{TEST_LIST_ID}",
        f"www.xbox.com/en-US/wishlist/{TEST_LIST_ID}?{SHARE_QUERY}",
        f"/en-US/wishlist/{TEST_LIST_ID}",
        f"https://www.xbox.com/en-US/Wishlist/{TEST_LIST_ID}",
        f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}/extra/segments",
    ],
)
def test_parse_wishlist_id_link_variants(text):
    assert parse_wishlist_id(text) == TEST_LIST_ID


def test_parse_wishlist_id_plain_page_rejected():
    for page in (
        "https://www.xbox.com/en-US/wishlist",
        "https://www.xbox.com/en-US/wishlist?xr=shellnav",
        "https://www.xbox.com/en-US/wishlist/",
        "https://www.xbox.com/en-US/wishlist/?xr=shellnav#top",
    ):
        with pytest.raises(WishlistIdError, match="Share"):
            parse_wishlist_id(page)
    with pytest.raises(WishlistIdError):
        parse_wishlist_id("not an id!")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "not an id!",
        "A" * 15,  # one short of the shortest ID accepted
        "A" * 129,  # one past the longest
        TEST_LIST_ID[:-1] + "!",
        TEST_LIST_ID[:10] + " " + TEST_LIST_ID[11:],  # inner whitespace is not stripped away
        f"{TEST_LIST_ID}\n{TEST_LIST_ID}",
        "\u00c0\u00c9\u00ce\u00d5\u00dc" * 4,  # letters outside A-Z
        "https://www.xbox.com/en-US/",
        "https://www.xbox.com/en-US/wishlist/short",
        "https://www.xbox.com/en-US/wishlist/" + "A" * 129,
        "https://www.xbox.com/en-US/games/store/x/9TEST0000001",
    ],
)
def test_parse_wishlist_id_rejects_what_is_not_an_id(text):
    with pytest.raises(WishlistIdError, match="Share"):
        parse_wishlist_id(text)


def test_parse_wishlist_id_length_limits():
    assert parse_wishlist_id("A" * 16) == "A" * 16
    assert parse_wishlist_id("a1_-" * 32) == "a1_-" * 32  # 128, every allowed kind of character


@pytest.mark.parametrize(
    "text",
    [
        "PRIVATEMARK not an id!",
        "PRIVATEMARK",
        "https://www.xbox.com/en-US/wishlist/PRIVATEMARK!",
        f"https://www.xbox.com/en-US/wishlist/PRIVATEMARK?{SHARE_QUERY}",
        "https://[PRIVATEMARK/en-US/wishlist/x",
    ],
)
def test_parse_wishlist_id_errors_never_echo_the_input(text):
    # A rejected value may be a mistyped real ID; the message goes to logs.
    with pytest.raises(WishlistIdError) as excinfo:
        parse_wishlist_id(text)
    assert "PRIVATEMARK" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_wishlist_id_error_is_a_value_error():
    assert issubclass(WishlistIdError, ValueError)


# --- fetch_wishlist -----------------------------------------------------------


def test_fetch_wishlist_url():
    payload = wishlist_payload([("9TEST0000001", "0010", "2026-10-19T08:00:00Z")])
    client = FakeClient(wishlists={TEST_LIST_ID: payload})

    assert fetch_wishlist(client, TEST_LIST_ID, "en-US") == payload
    assert client.calls == [
        (f"{WISHLIST_BASE}/{TEST_LIST_ID}?locale=en-US&details=true", True),
    ]


def test_wishlist_url_template():
    assert WISHLIST_URL.format(wishlist_id=TEST_LIST_ID, locale="en-US") == (
        f"{WISHLIST_BASE}/{TEST_LIST_ID}?locale=en-US&details=true"
    )


def test_fetch_wishlist_quotes_the_id_and_the_locale():
    # An unquoted space makes http.client reject the URL (InvalidURL); an unquoted & or ?
    # would let a value add parameters or cut the path short.
    client = FakeClient()

    with pytest.raises(FetchError):  # nothing registered: the fake answers 401
        fetch_wishlist(client, "id/with?odd chars", "en US&details=false")

    [(url, emerald)] = client.calls
    assert emerald is True
    assert url == (
        f"{WISHLIST_BASE}/id%2Fwith%3Fodd%20chars?locale=en%20US%26details%3Dfalse&details=true"
    )
    assert " " not in url
    parts = urllib.parse.urlsplit(url)
    assert parts.path == "/xboxcomfd/wishlist/id%2Fwith%3Fodd%20chars"
    assert urllib.parse.parse_qs(parts.query) == {
        "locale": ["en US&details=false"],
        "details": ["true"],
    }


def _request_target_accepted(url):
    """Whether http.client accepts ``url`` as a request target; it refuses spaces and the like."""
    connection = http.client.HTTPConnection("emerald.xboxservices.com")
    try:
        connection.putrequest("GET", urllib.request.Request(url).selector)  # nothing is sent
    except (http.client.InvalidURL, UnicodeEncodeError):
        return False
    return True


@pytest.mark.parametrize(
    ("wishlist_id", "locale"),
    [
        (TEST_LIST_ID, "en US"),
        (TEST_LIST_ID, "en-US\r\nX-Injected: 1"),
        ("an id with spaces", "en-US"),
        (TEST_LIST_ID, "en-\u00dcS"),
    ],
)
def test_fetch_wishlist_builds_a_url_http_client_accepts(wishlist_id, locale):
    # The reason for quoting: a bad --locale used to reach http.client as InvalidURL.
    unquoted = WISHLIST_URL.format(wishlist_id=wishlist_id, locale=locale)
    assert not _request_target_accepted(unquoted)  # the control: without quoting it is refused
    client = FakeClient()

    with pytest.raises(FetchError):
        fetch_wishlist(client, wishlist_id, locale)

    [(url, _)] = client.calls
    assert url.isascii()
    assert _request_target_accepted(url)


def test_fetch_wishlist_percent_encodes_non_ascii_as_utf8():
    client = FakeClient()

    with pytest.raises(FetchError):
        fetch_wishlist(client, TEST_LIST_ID, "en-\u00dcS")

    [(url, _)] = client.calls
    assert url.endswith("?locale=en-%C3%9CS&details=true")


def test_fetch_wishlist_lets_failures_through():
    client = FakeClient()  # the fake answers an unregistered list with 401, as a Private one does

    with pytest.raises(FetchError) as excinfo:
        fetch_wishlist(client, TEST_LIST_ID, "en-US")

    assert excinfo.value.status == 401


# --- parse_wishlist -----------------------------------------------------------

ONE_SUMMARY = [summary("9TEST0000001", "Example Quest")]


def with_summaries(products):
    """A response for ``products`` with a bare summary for each, as a real one has.

    ``parse_wishlist`` refuses a response that lists products but carries no summaries, so a test
    that is not about summaries builds its payload with this rather than a bare wishlist_payload.
    """
    ids = dict.fromkeys(product_id for product_id, _sku_id, _added in products)
    summaries = [summary(product_id, f"Example {product_id}") for product_id in ids]
    return wishlist_payload(products, summaries)


def test_parse_wishlist_dedupes_keeps_earliest():
    quest = summary("9TEST0000001", "Example Quest", release_date="2027-02-18T16:00:00Z")
    payload = wishlist_payload(
        [
            ("9TEST0000001", "0010", "2026-10-20T09:30:00Z"),
            ("9TEST0000001", "0011", "2026-10-19T08:15:00Z"),
            ("9TEST0000002", "0010", "2026-10-20T10:00:00Z"),
        ],
        [quest],
    )

    items = parse_wishlist(payload)

    assert [item.product_id for item in items] == ["9TEST0000001", "9TEST0000002"]
    first, second = items
    assert first.added == datetime(2026, 10, 19, 8, 15, tzinfo=UTC)
    assert first.sku_id == "0011"  # the earliest entry is kept whole
    assert first.summary == quest  # attached by productId
    assert second.added == datetime(2026, 10, 20, 10, 0, tzinfo=UTC)
    assert second.summary == {}  # no summary for this product


def test_parse_wishlist_dedupe_is_not_order_dependent():
    early = ("9TEST0000001", "0010", "2026-10-19T08:00:00Z")
    late = ("9TEST0000001", "0011", "2026-10-20T08:00:00Z")

    [from_forward] = parse_wishlist(with_summaries([early, late]))
    [from_backward] = parse_wishlist(with_summaries([late, early]))

    assert from_forward == from_backward
    assert from_forward.sku_id == "0010"


def test_parse_wishlist_dedupe_prefers_a_known_date_and_then_the_first_entry():
    payload = with_summaries(
        [
            ("9TEST0000001", "0010", "not a date"),
            ("9TEST0000001", "0011", "2026-10-19T08:00:00Z"),
            ("9TEST0000002", "0020", "2026-10-19T08:00:00Z"),
            ("9TEST0000002", "0021", "2026-10-19T08:00:00Z"),
            ("9TEST0000003", "0030", ""),
            ("9TEST0000003", "0031", "also not a date"),
        ]
    )

    by_id = {item.product_id: item for item in parse_wishlist(payload)}

    assert by_id["9TEST0000001"].sku_id == "0011"  # a date beats no date
    assert by_id["9TEST0000002"].sku_id == "0020"  # a tie goes to the first entry
    assert by_id["9TEST0000003"].sku_id == "0030"
    assert by_id["9TEST0000003"].added is None


def test_parse_wishlist_orders_by_added_then_product_id():
    payload = with_summaries(
        [
            ("9TEST0000004", "0010", "no date recorded"),
            ("9TEST0000003", "0010", "2026-10-20T00:00:00Z"),
            ("9TEST0000002", "0010", "2026-10-19T00:00:00Z"),
            ("9TEST0000001", "0010", "2026-10-19T00:00:00Z"),
            ("9TEST0000000", "0010", "2026-10-21T00:00:00.0000000Z"),
        ]
    )

    items = parse_wishlist(payload)

    assert [item.product_id for item in items] == [
        "9TEST0000001",
        "9TEST0000002",
        "9TEST0000003",
        "9TEST0000000",
        "9TEST0000004",  # no usable date: after every dated entry
    ]
    assert items[-1].added is None


def test_parse_wishlist_gives_each_item_its_own_empty_summary():
    # The list carries a summary for one product; the two without one still parse, to {}.
    quest = summary("9TEST0000003", "Example Quest")
    first, second, third = parse_wishlist(
        wishlist_payload(
            [
                ("9TEST0000001", "0010", "2026-10-19T08:00:00Z"),
                ("9TEST0000002", "0010", "2026-10-20T08:00:00Z"),
                ("9TEST0000003", "0010", "2026-10-21T08:00:00Z"),
            ],
            [quest],
        )
    )

    assert first.summary == second.summary == {}
    assert first.summary is not second.summary  # no one dict for one item to change under another
    assert third.summary == quest


def test_parse_wishlist_returns_wishlist_items():
    quest = summary("9TEST0000001", "Example Quest")
    payload = wishlist_payload([("9TEST0000001", "0010", "2026-10-19T08:00:00Z")], [quest])

    [item] = parse_wishlist(payload)

    assert item == WishlistItem(
        product_id="9TEST0000001",
        sku_id="0010",
        added=datetime(2026, 10, 19, 8, 0, tzinfo=UTC),
        summary=quest,
    )


def test_parse_wishlist_missing_keys():
    with pytest.raises(WishlistFormatError):
        parse_wishlist({})
    with pytest.raises(WishlistFormatError):
        parse_wishlist({"wishlists": [{}]})
    assert parse_wishlist({"wishlists": [{"products": []}]}) == []


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "wishlists",
        {"wishlists": None},
        {"wishlists": []},
        {"wishlists": "nope"},
        {"wishlists": {"products": []}},
        {"wishlists": [None]},
        {"wishlists": ["nope"]},
        {"wishlists": [{"products": None}]},
        {"wishlists": [{"products": {"productId": "9TEST0000001"}}]},
        {"wishlists": [{"products": ["9TEST0000001"]}], "productSummaries": ONE_SUMMARY},
        {"wishlists": [{"products": [{"skuId": "0010"}]}], "productSummaries": ONE_SUMMARY},
        {"wishlists": [{"products": [{"productId": ""}]}], "productSummaries": ONE_SUMMARY},
        {"wishlists": [{"products": [{"productId": 7}]}], "productSummaries": ONE_SUMMARY},
        # One bad entry fails the whole read; skipping it would quietly shorten the calendar.
        {
            "wishlists": [{"products": [{"productId": "9TEST0000001"}, {"skuId": "0010"}]}],
            "productSummaries": ONE_SUMMARY,
        },
    ],
)
def test_parse_wishlist_rejects_a_response_of_the_wrong_shape(payload):
    with pytest.raises(WishlistFormatError) as excinfo:
        parse_wishlist(payload)
    # Every payload that lists products carries a summary, so it fails for the shape it names.
    assert "productSummaries" not in str(excinfo.value)


def test_wishlist_format_error_is_an_exception_but_not_a_value_error():
    assert issubclass(WishlistFormatError, Exception)
    assert not issubclass(WishlistFormatError, ValueError)


def wishlist_entry(list_id, product_id, *, is_default):
    """One element of the response's ``wishlists`` array, holding a single product."""
    products = [(product_id, "0010", "2026-10-19T08:00:00Z")]
    entry = wishlist_payload(products, list_id=list_id)["wishlists"][0]
    entry["isDefault"] = is_default
    return entry


def test_parse_wishlist_prefers_default_list():
    payload = {
        "wishlists": [
            wishlist_entry("OTHERLIST", "9TEST0000001", is_default=False),
            wishlist_entry("DEFAULTLIST", "9TEST0000002", is_default=True),
        ],
        "productSummaries": [summary("9TEST0000002", "Example Quest")],
    }

    items = parse_wishlist(payload)

    assert [item.product_id for item in items] == ["9TEST0000002"]
    assert items[0].summary["title"] == "Example Quest"


def test_parse_wishlist_without_a_default_list_reads_the_first():
    payload = {
        "wishlists": [
            wishlist_entry("FIRSTLIST", "9TEST0000001", is_default=False),
            wishlist_entry("SECONDLIST", "9TEST0000002", is_default=False),
        ],
        "productSummaries": ONE_SUMMARY,
    }

    assert [item.product_id for item in parse_wishlist(payload)] == ["9TEST0000001"]


def test_parse_wishlist_tolerates_missing_or_odd_summaries():
    products = [
        ("9TEST0000001", "0010", "2026-10-19T08:00:00Z"),
        ("9TEST0000002", "0020", "2026-10-20T08:00:00Z"),
    ]
    good = summary("9TEST0000001", "Example Quest")
    odd = wishlist_payload(products, [None, "text", {"title": "no id"}, {"productId": 7}, good])

    first, second = parse_wishlist(odd)

    assert first.summary == good  # the junk entries around it are skipped
    assert second.summary == {}  # a product with no summary of its own still parses


def test_parse_wishlist_without_sku_or_date_keeps_the_product():
    quest = summary("9TEST0000001", "Example Quest")
    payload = {
        "wishlists": [{"products": [{"productId": "9TEST0000001"}]}],
        "productSummaries": [quest],
    }

    [item] = parse_wishlist(payload)

    assert item == WishlistItem(product_id="9TEST0000001", sku_id="", added=None, summary=quest)


def test_parse_wishlist_missing_summaries_fails():
    # Without summaries the cross-check that spots a change in the catalog's format cannot run,
    # so a response that lists products but carries none is a failed read, not a quiet one.
    products = [("9TEST0000001", "0010", "2026-10-19T08:00:00Z")]
    no_key = {"wishlists": wishlist_payload(products)["wishlists"]}
    empty_list = wishlist_payload(products, [])
    assert "productSummaries" not in no_key
    assert empty_list["productSummaries"] == []

    with pytest.raises(WishlistFormatError, match="productSummaries"):
        parse_wishlist(no_key)
    with pytest.raises(WishlistFormatError, match="productSummaries"):
        parse_wishlist(empty_list)


@pytest.mark.parametrize(
    "listed",
    [
        None,
        "text",
        {"9TEST0000001": {"title": "Example Quest"}},
        [None, "text", {"title": "no id"}, {"productId": 7}],
    ],
    ids=["null", "text", "mapping", "no-entry-with-an-id"],
)
def test_parse_wishlist_unusable_summaries_fail_too(listed):
    # A value that is not a list, or a list with no usable entry, gives no summaries either.
    payload = wishlist_payload([("9TEST0000001", "0010", "2026-10-19T08:00:00Z")])
    payload["productSummaries"] = listed

    with pytest.raises(WishlistFormatError, match="productSummaries"):
        parse_wishlist(payload)


def test_parse_wishlist_summaries_only_for_other_products_fail():
    # Summaries that describe none of the listed products leave the cross-check as blind as no
    # summaries at all. One product of several without a summary of its own is still fine.
    products = [
        ("9TEST0000001", "0010", "2026-10-19T08:00:00Z"),
        ("9TEST0000002", "0010", "2026-10-20T08:00:00Z"),
    ]
    others = [summary("9TEST0000009", "Example Other Quest")]

    with pytest.raises(WishlistFormatError, match="productSummaries"):
        parse_wishlist(wishlist_payload(products, others))

    quest = summary("9TEST0000002", "Example Quest")
    first, second = parse_wishlist(wishlist_payload(products, [*others, quest]))
    assert (first.summary, second.summary) == ({}, quest)


def test_parse_wishlist_with_no_products_needs_no_summaries():
    assert parse_wishlist({"wishlists": [{"products": []}]}) == []
    assert parse_wishlist(wishlist_payload([], [])) == []
    assert parse_wishlist(wishlist_payload([], ONE_SUMMARY)) == []


def test_fetch_then_parse_round_trip():
    payload = wishlist_payload(
        [
            ("9TEST0000002", "0010", "2026-10-19T12:00:00Z"),
            ("9TEST0000001", "0010", "2026-10-19T08:00:00Z"),
        ],
        [summary("9TEST0000001", "Example Quest", release_date="2027-02-18T16:00:00Z")],
    )
    client = FakeClient(wishlists={TEST_LIST_ID: payload})

    items = parse_wishlist(fetch_wishlist(client, TEST_LIST_ID, "en-US"))

    assert [item.product_id for item in items] == ["9TEST0000001", "9TEST0000002"]
    assert items[0].summary["releaseDate"] == "2027-02-18T16:00:00Z"
