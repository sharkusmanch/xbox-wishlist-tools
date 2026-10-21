"""Tests for edition resolution, launch times and classification: the pure core of the tool."""

import dataclasses
from datetime import UTC, datetime

import pytest

from tests.factories import SENTINEL_DATE, availability, dcat_product, sku, summary
from xbox_wishlist.catalog import base_candidates
from xbox_wishlist.model import EditionUnlock, PassWindow, Unlock
from xbox_wishlist.resolve import build_record, classify, resolve_base, standard_launch
from xbox_wishlist.wishlist import WishlistItem

NOW = datetime(2026, 10, 20, tzinfo=UTC)
ADDED = datetime(2026, 10, 19, 12, tzinfo=UTC)

BASE = "9TESTBASE001"
PREMIUM = "9TESTPREM001"
STANDARD = "9TESTSTD0001"
DELUXE = "9TESTDLX0001"
COLLECTOR = "9TESTCOL0001"
GOTY = "9TESTGOTY001"
COMPLETE = "9TESTCMP0001"
ADDON = "9TESTADDON01"
GONE = "9TESTGONE001"


def at(*parts):
    """A UTC datetime."""
    return datetime(*parts, tzinfo=UTC)


def unlock(*parts):
    """An ``Unlock`` at ``datetime(*parts)`` in UTC."""
    return Unlock(at(*parts))


def catalog(*products):
    """The products keyed by ``ProductId``, as ``fetch_products`` returns them."""
    return {product["ProductId"]: product for product in products}


def wishlisted(pid, **summary_fields):
    """A wishlist item whose summary title is not the catalog's, to tell the two apart."""
    entry = summary(pid, "Example Wishlist Title", **summary_fields)
    return WishlistItem(pid, "0010", ADDED, entry)


def base_game(*editions, licence=(), listed=SENTINEL_DATE):
    """The base game: it bundles nothing and is not sold itself, but lists its editions.

    ``listed`` is the date on its listing, the store's placeholder unless given.
    """
    skus = []
    if licence:
        skus = [sku(availabilities=[availability(("License", "Details"), licence=licence)])]
    related = [(pid, "Bundle") for pid in editions]
    return dcat_product(BASE, "Example Quest", related=related, skus=skus, orig=listed)


def edition(pid, title, when):
    """An edition bundle of the base game, on pre-order until ``when`` (``None``: no date)."""
    return dcat_product(
        pid,
        title,
        related=[(BASE, "Parent")],
        skus=[
            sku(
                "0017",
                preorder=True,
                bundled=[(BASE, True)],
                availabilities=[availability(preorder_date=when)],
            )
        ],
    )


def released_edition(pid, title, since):
    """An edition bundle of the base game that has been on sale since ``since``."""
    return dcat_product(
        pid,
        title,
        related=[(BASE, "Parent")],
        skus=[sku("0010", bundled=[(BASE, True)], availabilities=[availability(orig=since)])],
    )


def preorder_game(when):
    """A game that is not a bundle, on pre-order until ``when``."""
    return dcat_product(
        BASE,
        "Example Quest",
        skus=[sku("0017", preorder=True, availabilities=[availability(preorder_date=when)])],
    )


def on_sale_without_a_date(*editions):
    """A game on sale now whose every date is the store's placeholder."""
    return dcat_product(
        BASE,
        "Example Quest",
        related=[(pid, "Bundle") for pid in editions],
        skus=[sku(availabilities=[availability(preorder_date=SENTINEL_DATE, orig=SENTINEL_DATE)])],
    )


# --- resolve_base -------------------------------------------------------------


def test_bonus_item_candidate_skipped():
    # A real standard-edition bundle listed no primary product, and its first Parent link was a
    # pre-order bonus add-on rather than the game, which came second.
    bundle = dcat_product(
        STANDARD,
        "Example Quest Standard Edition",
        related=[(ADDON, "Parent"), (BASE, "Parent")],
        skus=[sku("0017", preorder=True, bundled=[(ADDON, False), (BASE, False)])],
    )
    bonus = dcat_product(ADDON, "Example Quest Pre-order Bonus", kind="Durable")

    assert base_candidates(bundle) == [ADDON, BASE]  # the add-on really is tried first
    assert resolve_base(bundle, catalog(bundle, bonus, base_game(STANDARD))) == BASE


def test_resolve_base_prefers_the_game_that_lists_the_bundle():
    other = dcat_product("9TESTOTHER01", "Example Other Quest")
    bundle = dcat_product(
        STANDARD,
        "Example Quest Standard Edition",
        skus=[sku("0017", preorder=True, bundled=[("9TESTOTHER01", True), (BASE, False)])],
    )

    # Both candidates are games, and the first is the primary one: the one that lists the bundle
    # still wins. When neither does, the first game is the best guess.
    assert resolve_base(bundle, catalog(bundle, other, base_game(STANDARD))) == BASE
    assert resolve_base(bundle, catalog(bundle, other, base_game())) == "9TESTOTHER01"


def test_resolve_base_own_base_or_nothing():
    bundle = edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z")
    not_a_game = dcat_product(BASE, "Example Quest Soundtrack", kind="Durable")
    base = base_game(STANDARD)
    addon = dcat_product(ADDON, "Example Quest Cosmetic Pack", kind="Durable")

    assert resolve_base(bundle, catalog(bundle)) is None  # the base was never fetched
    assert resolve_base(bundle, catalog(bundle, not_a_game)) is None
    assert resolve_base(base, catalog(base)) == BASE  # a game that bundles nothing is its own base
    assert resolve_base(addon, catalog(addon)) is None  # an add-on is not


# --- standard_launch ----------------------------------------------------------


def test_licence_unlocks_beat_late_bundle():
    # The base lists when each edition's licence unlocks. The Standard Edition bundle is dated a
    # day and a half after the true launch, so the licence is the better evidence.
    base = base_game(
        STANDARD,
        licence=[
            (f"big:{PREMIUM}:0017", "2026-05-15T04:00:00Z"),
            (f"big:{STANDARD}:0017", "2026-05-19T04:00:00Z"),
        ],
    )
    late_bundle = edition(STANDARD, "Example Quest Standard Edition", "2026-05-20T17:00:00Z")

    assert standard_launch(base, [late_bundle]) == unlock(2026, 5, 19, 4)


def test_standard_launch_without_licence_unlocks_is_the_latest_unlock():
    # All of these fall within two weeks of the earliest, so the latest of them is the launch.
    early = edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z")
    late = edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z")
    undated = edition(DELUXE, "Example Quest Deluxe Edition", None)
    on_sale = dcat_product(
        BASE,
        "Example Quest",
        skus=[sku(availabilities=[availability(orig="2027-03-02T00:00:00Z")])],
    )

    assert standard_launch(base_game(), [early, late, undated]) == unlock(2027, 2, 23, 16)
    assert standard_launch(on_sale, [early, late]) == unlock(2027, 3, 2)  # the base counts too
    assert standard_launch(None, [early, late]) == unlock(2027, 2, 23, 16)  # no base known
    assert standard_launch(base_game(), [undated]) is None
    assert standard_launch(None, []) is None


@pytest.mark.parametrize(
    ("later", "standard"),
    [
        pytest.param("2025-09-26T04:00:00Z", "2025-09-26T04:00Z", id="a-week-later-is-the-launch"),
        pytest.param("2025-10-03T04:00:00Z", "2025-10-03T04:00Z", id="two-weeks-later-still-is"),
        pytest.param("2025-10-04T04:00:00Z", "2025-09-19T04:00Z", id="over-two-weeks-is-not"),
    ],
)
def test_standard_launch_window(later, standard):
    # Early access runs days ahead of the launch (a week, here). An edition dated much later than
    # the earliest unlock is a later release, not the launch.
    early = edition(PREMIUM, "Example Quest Premium Edition", "2025-09-19T04:00:00Z")
    other = edition(STANDARD, "Example Quest Standard Edition", later)

    assert standard_launch(base_game(), [early, other]).iso() == standard


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param("2030-12-30T00:00:00Z", id="a-placeholder-day-after-every-unlock"),
        pytest.param("2020-01-01T00:00:00Z", id="a-day-before-every-unlock"),
        pytest.param("0001-01-01T00:00:00.0000000Z", id="dotnet-min-value"),
        pytest.param("1753-01-01T00:00:00.0000000Z", id="the-earliest-sql-server-date"),
    ],
)
def test_anchor_window_empty_falls_back_to_earliest_rule(listed):
    # A listing date that none of the unlocks is near (a placeholder day, say) anchors nothing:
    # the launch is the latest unlock within two weeks of the earliest, as without a date. A
    # year-1 listing used to crash the run here: two weeks before it is out of datetime's range.
    early = edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z")
    launch = edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z")
    later = edition(COMPLETE, "Example Quest Complete Edition", "2028-03-01T17:00:00Z")

    assert standard_launch(base_game(listed=listed), [early, launch, later]) == unlock(
        2027, 2, 23, 16
    )


@pytest.mark.parametrize(
    ("dates", "standard"),
    [
        pytest.param(
            ("2025-05-01T04:00:00Z", "2025-05-03T00:00:00Z"),
            "2025-05-03",
            id="two-days-after-the-listing-counts",
        ),
        pytest.param(
            ("2025-05-01T04:00:00Z", "2025-05-03T00:00:01Z"),
            "2025-05-01T04:00Z",
            id="a-second-more-does-not",
        ),
        pytest.param(
            ("2025-01-21T00:00:00Z", "2025-04-17T00:00:00Z"),
            "2025-04-17",
            id="two-weeks-before-the-listing-counts",
        ),
        pytest.param(
            ("2025-01-21T00:00:00Z", "2025-04-16T23:59:59Z"),
            "2025-01-21",
            id="a-second-more-does-not-either",
        ),
    ],
)
def test_anchor_window_bounds(dates, standard):
    # The base is listed for 2025-05-01, a bare date. An unlock can be the launch from two weeks
    # before that date to two days after it. In the last two cases the first date is a stray
    # from months earlier: it is the answer only when the second date misses the window.
    first, second = (
        edition(pid, "Example Quest Edition", when)
        for pid, when in zip((PREMIUM, STANDARD), dates, strict=True)
    )

    base = base_game(listed="2025-05-01T00:00:00Z")

    assert standard_launch(base, [first, second]).iso() == standard


def test_stray_early_edition_ignored_when_base_dated():
    # Without licence keys the same holds: an edition dated months before the base's own date
    # does not pull the launch back to itself.
    stray = released_edition(COLLECTOR, "Example Quest Founder's Edition", "2025-02-01T00:00:00Z")
    early = edition(PREMIUM, "Example Quest Premium Edition", "2025-04-28T04:00:00Z")
    launch = edition(STANDARD, "Example Quest Standard Edition", "2025-05-01T04:00:00Z")

    base = base_game(listed="2025-05-01T00:00:00Z")

    assert standard_launch(base, [stray, early, launch]) == unlock(2025, 5, 1, 4)


# --- classify -----------------------------------------------------------------

FUTURE = unlock(2026, 10, 21)
PAST = unlock(2026, 10, 19)


@pytest.mark.parametrize(
    ("when", "on_sale", "listing", "expected"),
    [
        pytest.param(FUTURE, False, None, "concrete", id="a-future-unlock"),
        pytest.param(FUTURE, True, PAST, "concrete", id="a-date-beats-being-on-sale"),
        pytest.param(Unlock(NOW), False, None, "released", id="unlocking-this-instant"),
        pytest.param(PAST, False, None, "released", id="a-past-unlock"),
        pytest.param(None, True, FUTURE, "released", id="on-sale-beats-the-listing-date"),
        pytest.param(None, False, FUTURE, "estimated", id="only-a-future-listing-date"),
        pytest.param(None, False, Unlock(NOW), "unannounced", id="a-listing-dated-this-instant"),
        pytest.param(None, False, PAST, "unannounced", id="a-listing-date-that-has-passed"),
        pytest.param(None, False, None, "unannounced", id="nothing-at-all"),
    ],
)
def test_classify(when, on_sale, listing, expected):
    assert classify(when, on_sale=on_sale, listing=listing, now=NOW) == expected


# --- build_record: editions and early access ---------------------------------


def test_early_access_edition_wishlisted():
    products = catalog(
        base_game(PREMIUM, STANDARD),
        edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z"),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
    )
    passes = (PassWindow("Example Pass", at(2027, 2, 23, 16), None),)

    record = build_record(wishlisted(PREMIUM), products, passes, NOW)

    assert record.unlock.iso() == "2027-02-18T16:00Z"  # the event follows the edition on the list
    assert record.kind == "concrete"
    assert record.standard.iso() == "2027-02-23T16:00Z"
    assert record.editions == (
        EditionUnlock(STANDARD, "Example Quest Standard Edition", unlock(2027, 2, 23, 16)),
    )
    assert record.early_access == ()  # the wishlisted edition is the early one
    assert record.game_pass_at_launch is True  # it enters with the standard launch, not before
    assert build_record(wishlisted(PREMIUM), products, (), NOW).game_pass_at_launch is False


def test_standard_wishlisted_lists_deluxe_early_access():
    products = catalog(
        base_game(STANDARD, DELUXE),
        edition(STANDARD, "Example Quest Standard Edition", "2026-12-03T05:00:00Z"),
        edition(DELUXE, "Example Quest Deluxe Edition", "2026-12-01T05:00:00Z"),
    )

    record = build_record(wishlisted(STANDARD), products, (), NOW)

    deluxe = EditionUnlock(DELUXE, "Example Quest Deluxe Edition", unlock(2026, 12, 1, 5))
    assert record.unlock.iso() == "2026-12-03T05:00Z"
    assert record.standard.iso() == "2026-12-03T05:00Z"
    assert record.early_access == (deluxe,)
    assert record.editions == (deluxe,)


def test_editions_are_the_dated_others_in_unlock_order():
    # The base lists its editions in no particular order. The wishlisted Standard Edition is not
    # among the others; an edition with no date, or that was never fetched, is left out; one that
    # unlocks with the standard launch is not early access; ties go by product ID.
    products = catalog(
        base_game(DELUXE, COLLECTOR, "9TESTNONE001", "9TESTLOST001", STANDARD, PREMIUM),
        edition(STANDARD, "Example Quest Standard Edition", "2026-12-03T05:00:00Z"),
        edition(DELUXE, "Example Quest Deluxe Edition", "2026-12-03T05:00:00Z"),
        edition(COLLECTOR, "Example Quest Collector's Edition", "2026-12-03T05:00:00Z"),
        edition(PREMIUM, "Example Quest Premium Edition", "2026-12-01T05:00:00Z"),
        edition("9TESTNONE001", "Example Quest Unscheduled Edition", None),
    )

    record = build_record(wishlisted(STANDARD), products, (), NOW)

    assert [e.product_id for e in record.editions] == [PREMIUM, COLLECTOR, DELUXE]
    assert [e.product_id for e in record.early_access] == [PREMIUM]


def test_wishlisted_edition_missing_from_the_bases_list_still_counts():
    # The base lists only the Deluxe Edition, but the wishlisted Standard Edition bundles it all
    # the same, and its date is what makes the Deluxe Edition early.
    products = catalog(
        base_game(DELUXE),
        edition(STANDARD, "Example Quest Standard Edition", "2026-12-03T05:00:00Z"),
        edition(DELUXE, "Example Quest Deluxe Edition", "2026-12-01T05:00:00Z"),
    )

    record = build_record(wishlisted(STANDARD), products, (), NOW)

    assert record.standard.iso() == "2026-12-03T05:00Z"
    assert [e.product_id for e in record.early_access] == [DELUXE]


def test_edition_whose_base_is_missing_keeps_its_own_date():
    products = catalog(edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z"))

    record = build_record(wishlisted(PREMIUM), products, (), NOW)

    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-02-18T16:00Z"
    assert (record.standard, record.editions, record.early_access) == (None, (), ())


def test_late_edition_capped_at_upcoming_standard():
    # The base lists when each licence unlocks, and the Standard Edition bundle is dated a day and
    # a half after the launch. That date is listing metadata: a bundle unlocks when its game does.
    base = base_game(
        STANDARD,
        licence=[
            (f"big:{PREMIUM}:0017", "2027-05-15T04:00:00Z"),
            (f"big:{STANDARD}:0017", "2027-05-19T04:00:00Z"),
        ],
    )
    late_bundle = edition(STANDARD, "Example Quest Standard Edition", "2027-05-20T17:00:00Z")

    record = build_record(wishlisted(STANDARD), catalog(base, late_bundle), (), NOW)

    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-05-19T04:00Z"
    assert record.standard == record.unlock


@pytest.mark.parametrize(
    "now",
    [
        pytest.param(at(2027, 5, 19, 12), id="eight-hours-after-the-launch"),
        pytest.param(at(2027, 5, 21), id="after-the-bundles-own-date"),
        pytest.param(at(2027, 11, 1), id="months-later"),
    ],
)
def test_late_edition_stays_capped_once_the_launch_has_passed(now):
    # The same game and bundle as above, judged after the launch. The bundle came out with the
    # game, so the unlock stays at the launch: moving it to the bundle's own date at the launch
    # would read as a changed date, and the game came out at the launch, not a day and a half on.
    base = base_game(
        STANDARD,
        licence=[
            (f"big:{PREMIUM}:0017", "2027-05-15T04:00:00Z"),
            (f"big:{STANDARD}:0017", "2027-05-19T04:00:00Z"),
        ],
    )
    late_bundle = edition(STANDARD, "Example Quest Standard Edition", "2027-05-20T17:00:00Z")

    record = build_record(wishlisted(STANDARD), catalog(base, late_bundle), (), now)

    assert record.kind == "released"
    assert record.unlock == record.standard == unlock(2027, 5, 19, 4)


@pytest.mark.parametrize(
    ("bundle", "expected"),
    [
        pytest.param("2027-05-21T04:00:00Z", unlock(2027, 5, 19, 4), id="two-days-late-is-capped"),
        pytest.param(
            "2027-05-21T04:00:01Z", unlock(2027, 5, 21, 4, 0, 1), id="a-second-more-is-not"
        ),
    ],
)
def test_late_edition_cap_bounds(bundle, expected):
    # A listing date runs up to two days behind the real unlock. An edition dated later than that
    # after the launch is a release of its own, and keeps its date.
    base = base_game(STANDARD, licence=[(f"big:{STANDARD}:0017", "2027-05-19T04:00:00Z")])
    late = edition(STANDARD, "Example Quest Standard Edition", bundle)

    record = build_record(wishlisted(STANDARD), catalog(base, late), (), NOW)

    assert record.unlock == expected


@pytest.mark.parametrize(
    ("launch", "later", "own"),
    [
        pytest.param(
            "2026-05-19T04:00:00Z",
            "2027-03-01T17:00:00Z",
            unlock(2027, 3, 1, 17),
            id="launched-months-ago",
        ),
        pytest.param(
            "2026-10-18T04:00:00Z",
            "2026-10-20T04:00:01Z",
            unlock(2026, 10, 20, 4, 0, 1),
            id="a-second-past-the-listing-tolerance",
        ),
    ],
)
def test_later_edition_of_released_game_keeps_own_date(launch, later, own):
    # An edition dated more than two days after the launch (a game-of-the-year bundle, say) is a
    # product of its own, and the date still to come is its own. The game being out changes
    # nothing: the bound is the same as before the launch.
    base = base_game(GOTY, licence=[(f"big:{STANDARD}:0017", launch)])
    later_edition = edition(GOTY, "Example Quest Game of the Year Edition", later)

    record = build_record(wishlisted(GOTY), catalog(base, later_edition), (), NOW)

    assert record.standard.instant <= NOW  # the launch is not still to come
    assert record.kind == "concrete"
    assert record.unlock == own


def test_edition_long_after_an_upcoming_launch_keeps_own_date():
    # A Complete Edition on pre-order for months after a launch that is still to come is a release
    # of its own: it is not pulled onto the launch.
    products = catalog(
        base_game(STANDARD, COMPLETE),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
        edition(COMPLETE, "Example Quest Complete Edition", "2027-09-01T17:00:00Z"),
    )

    record = build_record(wishlisted(COMPLETE), products, (), NOW)

    assert record.standard.iso() == "2027-02-23T16:00Z"  # still to come
    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-09-01T17:00Z"


def test_standard_edition_keeps_own_date_when_the_base_is_listed_on_the_early_access_day():
    # The base's listing is dated on the early-access day, so it anchors the standard launch at
    # the early-access unlock. The wishlisted Standard Edition unlocks five days after that, far
    # more than a listing date runs late, so it keeps its own date: it does not move five days
    # early.
    products = catalog(
        base_game(PREMIUM, STANDARD, listed="2027-02-18T00:00:00Z"),
        edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z"),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
    )

    record = build_record(wishlisted(STANDARD), products, (), NOW)

    assert record.standard.iso() == "2027-02-18T16:00Z"  # the shape: anchored on early access
    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-02-23T16:00Z"


RELEASE_KEYS = [
    (f"big:{STANDARD}:0010", "2025-05-01T04:00:00Z"),
    (f"big:{COMPLETE}:0017", "2027-03-01T17:00:00Z"),
]


@pytest.mark.parametrize(
    ("licence", "listed"),
    [
        pytest.param((), SENTINEL_DATE, id="from-the-editions"),
        pytest.param(RELEASE_KEYS, SENTINEL_DATE, id="from-the-licence-unlocks"),
        pytest.param((), "2025-05-01T00:00:00Z", id="from-the-editions-and-a-listing-date"),
        pytest.param(
            RELEASE_KEYS, "2025-05-01T00:00:00Z", id="from-the-licence-unlocks-and-a-date"
        ),
    ],
)
def test_later_edition_of_released_game_is_not_standard(licence, listed):
    # The game came out in 2025 as the Standard Edition. A Complete Edition on pre-order for 2027
    # is a later release: it must not turn the game into an event still to come, nor make the
    # Standard Edition look like early access. The base's own date, when it has one, agrees.
    products = catalog(
        base_game(STANDARD, COMPLETE, licence=licence, listed=listed),
        released_edition(STANDARD, "Example Quest Standard Edition", "2025-05-01T04:00:00Z"),
        edition(COMPLETE, "Example Quest Complete Edition", "2027-03-01T17:00:00Z"),
    )

    record = build_record(wishlisted(BASE), products, (), NOW)

    assert record.kind == "released"
    assert record.unlock.iso() == "2025-05-01T04:00Z"
    assert record.standard == record.unlock
    assert record.early_access == ()
    assert [e.product_id for e in record.editions] == [STANDARD, COMPLETE]  # still listed

    # The Standard Edition on the list comes out the same.
    standard_edition = build_record(wishlisted(STANDARD), products, (), NOW)
    assert (standard_edition.kind, standard_edition.standard) == ("released", record.standard)


def test_stray_early_licence_key_ignored_when_base_dated():
    # The base lists a licence key from three months before the launch, which is no early-access
    # window. The base's own date says which of its unlocks belong to the launch.
    base = base_game(
        PREMIUM,
        STANDARD,
        listed="2023-09-06T00:00:00Z",
        licence=[
            (f"big:{COMPLETE}:0017", "2023-06-01T00:00:00Z"),
            (f"big:{PREMIUM}:0017", "2023-09-01T04:00:00Z"),
            (f"big:{STANDARD}:0017", "2023-09-06T04:00:00Z"),
        ],
    )
    products = catalog(
        base,
        released_edition(PREMIUM, "Example Quest Premium Edition", "2023-09-01T04:00:00Z"),
        released_edition(STANDARD, "Example Quest Standard Edition", "2023-09-06T04:00:00Z"),
    )

    record = build_record(wishlisted(BASE), products, (), NOW)

    premium = EditionUnlock(PREMIUM, "Example Quest Premium Edition", unlock(2023, 9, 1, 4))
    assert record.kind == "released"
    assert record.standard.iso() == "2023-09-06T04:00Z"
    assert record.unlock == record.standard
    assert record.early_access == (premium,)


# --- build_record: dates and kinds --------------------------------------------


def test_sentinel_product_with_preorder_date():
    # The product's own date is the store's placeholder; the pre-order says the real one.
    record = build_record(wishlisted(BASE), catalog(preorder_game("2026-11-05T18:00:00Z")), (), NOW)

    assert record.kind == "concrete"
    assert record.unlock.iso() == "2026-11-05T18:00Z"
    assert record.preorder is True


def test_sentinel_on_sale_is_released():
    record = build_record(wishlisted(BASE), catalog(on_sale_without_a_date()), (), NOW)

    assert record.kind == "released"
    assert record.unlock is None
    assert record.standard is None  # the catalog gives no launch to go by

    # It is on sale, so an edition's date is no stand-in for a date it lacks. That date is still
    # the only launch the catalog gives, so it is the standard launch.
    products = catalog(
        on_sale_without_a_date(STANDARD),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
    )
    record = build_record(wishlisted(BASE), products, (), NOW)

    assert record.kind == "released"
    assert record.unlock is None
    assert record.standard.iso() == "2027-02-23T16:00Z"


def test_preorder_without_a_date_is_not_released():
    # Open for pre-order with every date the placeholder: nothing has launched, and nothing is
    # known about when it will.
    product = dcat_product(
        BASE,
        "Example Quest",
        skus=[
            sku(
                "0017",
                preorder=True,
                availabilities=[availability(preorder_date=SENTINEL_DATE, orig=SENTINEL_DATE)],
            )
        ],
    )

    record = build_record(wishlisted(BASE), catalog(product), (), NOW)

    assert record.kind == "unannounced"
    assert record.unlock is None
    assert record.preorder is True


def test_listing_only_future_is_estimated():
    # Listed with a day but not for sale: the day may be a placeholder.
    product = dcat_product(BASE, "Example Quest", orig="2026-12-30T00:00:00Z")

    record = build_record(wishlisted(BASE), catalog(product), (), NOW)

    assert record.kind == "estimated"
    assert record.unlock.date_only
    assert record.unlock.iso() == "2026-12-30"


def test_listing_date_passed_is_unannounced():
    product = dcat_product(BASE, "Example Quest", orig="2026-06-07T00:00:00Z")

    record = build_record(wishlisted(BASE), catalog(product), (), NOW)

    assert record.kind == "unannounced"
    assert record.unlock is None


def test_wishlisted_base_falls_back_to_editions():
    # The game itself cannot be bought (its editions can) and its listing has no date.
    products = catalog(
        base_game(PREMIUM, STANDARD),
        edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T05:00:00Z"),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-18T05:00:00Z"),
    )

    record = build_record(wishlisted(BASE), products, (), NOW)

    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-02-18T05:00Z"
    assert record.standard == record.unlock
    assert record.early_access == ()
    assert {e.product_id for e in record.editions} == {PREMIUM, STANDARD}  # all are "other" ones


def test_game_pass_entry_is_the_last_resort():
    product = dcat_product(BASE, "Example Quest")  # not for sale, and no date anywhere
    passes = (
        PassWindow("Example PC Pass", at(2027, 3, 4, 21), None),
        PassWindow("Example Console Pass", at(2027, 3, 4, 16), None),
        PassWindow("Example Undated Pass", None, None),
    )

    record = build_record(wishlisted(BASE), catalog(product), passes, NOW)

    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-03-04T16:00Z"  # the earliest entry
    assert record.game_pass_at_launch is True

    # Once the entry has passed, the game came out then: it is released at that moment instead
    # of dropping off the calendar at its launch. An entry long past, on another tier, is the
    # earlier one. And a dated edition beats any entry.
    launched = build_record(wishlisted(BASE), catalog(product), passes, at(2027, 3, 5))
    assert (launched.kind, launched.unlock) == ("released", unlock(2027, 3, 4, 16))
    old = (*passes, PassWindow("Example Old Pass", at(2026, 1, 1), None))
    past = build_record(wishlisted(BASE), catalog(product), old, NOW)
    assert (past.kind, past.unlock) == ("released", unlock(2026, 1, 1))
    assert past.game_pass_at_launch is True  # it came in at its launch
    dated = catalog(
        base_game(STANDARD),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
    )
    assert build_record(wishlisted(BASE), dated, old, NOW).unlock.iso() == "2027-02-23T16:00Z"


@pytest.mark.parametrize(
    ("entry", "at_launch"),
    [
        pytest.param(at(2027, 2, 23, 16), True, id="on-launch-day"),
        pytest.param(at(2027, 2, 1), True, id="in-before-launch"),
        pytest.param(at(2027, 2, 24, 16), True, id="a-day-after-is-still-launch"),
        pytest.param(at(2027, 2, 24, 16, 0, 1), False, id="a-second-more-is-not"),
        pytest.param(None, False, id="no-usable-date"),
    ],
)
def test_game_pass_at_launch_window(entry, at_launch):
    products = catalog(preorder_game("2027-02-23T16:00:00Z"))
    passes = (PassWindow("Example Pass", entry, None),)

    record = build_record(wishlisted(BASE), products, passes, NOW)

    assert record.game_pass_at_launch is at_launch


# --- build_record: add-ons, missing products, and the record's own fields -----


def test_addon_kind():
    addon = dcat_product(ADDON, "Example Quest Cosmetic Pack", kind="Durable")

    from_catalog = build_record(wishlisted(ADDON, kind="Durable"), catalog(addon), (), NOW)
    from_summary = build_record(wishlisted(ADDON, kind="Durable"), {}, (), NOW)

    assert from_catalog.product_kind == "addon"
    assert from_summary.product_kind == "addon"  # the summary says so when the catalog cannot


def test_addon_does_not_borrow_the_games_launch():
    # The game is on the list with a dated edition; its unreleased add-on has no date of its own.
    pack = dcat_product(
        ADDON, "Example Quest Season Pass", kind="Durable", related=[(BASE, "Parent")]
    )
    products = catalog(
        base_game(STANDARD),
        edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z"),
        pack,
    )

    record = build_record(wishlisted(ADDON, kind="Durable"), products, (), NOW)

    assert record.kind == "unannounced"
    assert record.unlock is None
    assert (record.standard, record.editions) == (None, ())


def test_catalog_missing_uses_summary():
    gone = wishlisted(GONE, release_date="2027-01-15T05:00:00Z")
    passes = (PassWindow("Example Pass", at(2027, 1, 15, 5), None),)

    record = build_record(gone, {}, passes, NOW)

    assert record.catalog_missing is True
    assert record.kind == "concrete"
    assert record.unlock.iso() == "2027-01-15T05:00Z"
    assert record.title == "Example Wishlist Title"
    assert record.product_kind == "game"
    assert (record.added, record.platforms) == (ADDED, ("XboxSeriesX", "PC"))
    assert (record.standard, record.editions, record.early_access) == (None, (), ())
    assert (record.passes, record.game_pass_at_launch, record.preorder) == ((), False, False)


@pytest.mark.parametrize(
    ("release_date", "kind"),
    [
        pytest.param("2025-05-01T00:00:00Z", "released", id="a-past-date"),
        pytest.param(SENTINEL_DATE, "unannounced", id="the-placeholder"),
        pytest.param(None, "unannounced", id="no-date"),
    ],
)
def test_catalog_missing_kind_follows_the_summary_date(release_date, kind):
    record = build_record(wishlisted(GONE, release_date=release_date), {}, (), NOW)

    assert record.kind == kind
    assert (record.unlock is None) == (kind == "unannounced")


def test_title_falls_back_from_the_catalog_to_the_summary_to_the_id():
    untitled = {"ProductId": BASE}  # a product the catalog knows almost nothing about
    padded = WishlistItem(BASE, "", None, summary(BASE, " Example Wishlist Title\n"))
    nameless = WishlistItem(BASE, "", None, {})

    assert build_record(padded, {BASE: untitled}, (), NOW).title == "Example Wishlist Title"
    assert build_record(padded, {}, (), NOW).title == "Example Wishlist Title"
    assert build_record(nameless, {BASE: untitled}, (), NOW).title == BASE
    assert build_record(nameless, {}, (), NOW).title == BASE

    # An edition that has lost its title is still named, by its ID.
    premium = edition(PREMIUM, "Example Quest Premium Edition", "2027-02-18T16:00:00Z")
    premium = {**premium, "LocalizedProperties": []}
    standard = edition(STANDARD, "Example Quest Standard Edition", "2027-02-23T16:00:00Z")
    products = catalog(base_game(PREMIUM, STANDARD), premium, standard)
    record = build_record(wishlisted(STANDARD), products, (), NOW)
    assert [(e.product_id, e.title) for e in record.editions] == [(PREMIUM, PREMIUM)]


def test_record_carries_the_wishlist_and_catalog_details():
    item = WishlistItem(
        BASE,
        "0010",
        ADDED,
        summary(BASE, "Example Wishlist Title", available_on=["XboxSeriesX", "PC"]),
    )
    passes = (PassWindow("Example Pass", at(2027, 2, 23, 16), None),)

    record = build_record(item, catalog(preorder_game("2027-02-23T16:00:00Z")), passes, NOW)

    assert (record.product_id, record.title, record.product_kind) == (BASE, "Example Quest", "game")
    assert record.added == ADDED
    assert record.platforms == ("XboxSeriesX", "PC")
    assert record.preorder is True
    assert record.passes == passes
    assert record.catalog_missing is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.kind = "released"

    odd = WishlistItem(BASE, "", None, {"availableOn": "PC"})  # a bare string, not a list
    products = catalog(preorder_game("2027-02-23T16:00:00Z"))
    assert build_record(odd, products, (), NOW).platforms == ()
