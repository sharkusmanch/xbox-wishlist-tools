"""Tests for fetching a wishlist and everything needed to describe it, in bounded rounds."""

import logging
from datetime import UTC, datetime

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
from xbox_wishlist.model import EditionUnlock, PassWindow, Unlock
from xbox_wishlist.pipeline import CatalogEmptyError, CrossCheckError, EmptyWishlistError, collect

NOW = datetime(2026, 10, 20, tzinfo=UTC)

BASE = "9TESTBASE001"
PREMIUM = "9TESTPREM001"
STANDARD = "9TESTSTD0001"
LIVE = "9TESTLIVE001"
ADDON = "9TESTADDON01"
GONE = "9TESTGONE001"
ORPHAN = "9TESTORPH001"
OLDER = "9TESTOLDR001"
LOST_GAME = "9TESTLOST001"
LOST_EDITION = "9TESTLOST002"
BROKEN = "9TESTBRKN001"
BROKEN_TOO = "9TESTBRKN002"
UNSCHEDULED = "9TESTUNSC001"
WITHDRAWN = "9TESTWDRN001"
PASS_ULTIMATE = "9TESTPASS001"
PASS_PC = "9TESTPASS002"
PASS_UNKNOWN = "9TESTPASS404"

# Instants as the services write them: with seconds, fractions and a zone.
PREMIUM_UNLOCKS = "2027-02-18T16:00:00.0000000Z"
STANDARD_UNLOCKS = "2027-02-23T16:00:00.0000000Z"
LIVE_SINCE = "2025-05-01T04:00:00.0000000Z"

WISHLIST_URL = "https://emerald.xboxservices.com/xboxcomfd/wishlist/"
GAME_PASS_URL = "https://emerald.xboxservices.com/xboxcomfd/products/"
CATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products?bigIds="


def at(*parts):
    """A UTC datetime."""
    return datetime(*parts, tzinfo=UTC)


def unlock(*parts):
    """An ``Unlock`` at ``datetime(*parts)`` in UTC."""
    return Unlock(at(*parts))


# --- the invented store -----------------------------------------------------------


def base_game(*editions):
    """The game itself: not for sale and undated, but it lists its editions."""
    return dcat_product(BASE, "Example Quest", related=[(pid, "Bundle") for pid in editions])


def preorder_edition(pid, title, when, game=BASE):
    """An edition bundle of ``game``, on pre-order until ``when``."""
    return dcat_product(
        pid,
        title,
        related=[(game, "Parent")],
        skus=[
            sku(
                "0017",
                preorder=True,
                bundled=[(game, True)],
                availabilities=[availability(preorder_date=when)],
            )
        ],
    )


def preorder_game(pid, title, when):
    """A game that is not a bundle, on pre-order until ``when``."""
    return dcat_product(
        pid,
        title,
        skus=[sku("0017", preorder=True, availabilities=[availability(preorder_date=when)])],
    )


def released_game(pid, title, since, *, extends=None):
    """A game on sale since ``since``, perhaps a follow-up that ``extends`` an older game."""
    return dcat_product(
        pid,
        title,
        orig=since,
        related=[(extends, "Extends")] if extends else [],
        skus=[sku(availabilities=[availability(orig=since)])],
    )


def unreadable_game(pid):
    """A game the store sells, as a catalog in a format this tool cannot read would show it.

    It still has a pre-order SKU, but every date is gone and nothing offers ``Purchase``.
    """
    return dcat_product(
        pid,
        "Example Unreadable Quest",
        orig=None,
        skus=[sku("0017", preorder=True, availabilities=[availability(("Details",))])],
    )


def game_pass(pid, title):
    """A Game Pass tier, which the catalog holds as a product of kind ``PASS``."""
    return dcat_product(pid, title, kind="PASS")


class CatalogDown(FakeClient):
    """A fake whose Display Catalog answers every request with a 503."""

    def get_json(self, url, *, emerald=False):
        if url.startswith(CATALOG_URL):
            raise FetchError("HTTP 503 from displaycatalog.mp.microsoft.com", status=503)
        return super().get_json(url, emerald=emerald)


def make_client(listed, *products, emerald_products=None, cls=FakeClient):
    """The three services, with a wishlist of the ``listed`` summaries (oldest addition first),
    a catalog holding ``products`` and Game Pass answers from ``emerald_products``."""
    entries = [
        (entry["productId"], "0010", f"2026-10-{day:02d}T12:00:00.0000000Z")
        for day, entry in enumerate(listed, start=1)
    ]
    return cls(
        wishlists={TEST_LIST_ID: wishlist_payload(entries, listed)},
        catalog={product["ProductId"]: product for product in products},
        emerald_products=emerald_products,
    )


def run(client):
    return collect(client, TEST_LIST_ID, market="US", locale="en-US", now=NOW)


# --- what was asked of the services -------------------------------------------------


def asked(client, prefix):
    """What follows ``prefix`` in each URL requested that starts with it."""
    return [url.removeprefix(prefix) for url, _ in client.calls if url.startswith(prefix)]


def catalog_batches(client):
    """The product IDs in each catalog request, in the order they were made."""
    return [rest.split("&")[0].split(",") for rest in asked(client, CATALOG_URL)]


def game_pass_lookups(client):
    """The product IDs Game Pass was asked about, in the order they were asked."""
    return [rest.split("?")[0] for rest in asked(client, GAME_PASS_URL)]


def logged_warnings(caplog):
    """``(logger name, message)`` for each warning logged."""
    return [(r.name, r.getMessage()) for r in caplog.records if r.levelno == logging.WARNING]


@pytest.fixture(autouse=True)
def logs_name_products_only(caplog):
    # Logs end up in a cluster's job output: they may carry product IDs but never the wishlist's
    # own ID, nor a URL (which would carry it). Every level is captured, not just warnings.
    caplog.set_level(logging.DEBUG)
    yield
    # At teardown `caplog.records` and `caplog.text` hold only that phase's records, so ask for the
    # test's own.
    messages = [record.getMessage() for record in caplog.get_records("call")]
    assert [m for m in messages if TEST_LIST_ID in m or "http" in m.lower()] == []


# --- collect ----------------------------------------------------------------------


def test_collect_happy_path():
    client = make_client(
        [
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
            summary(LIVE, "Example Racer", release_date=LIVE_SINCE),
        ],
        base_game(PREMIUM, STANDARD),
        preorder_edition(PREMIUM, "Example Quest Premium Edition", PREMIUM_UNLOCKS),
        preorder_edition(STANDARD, "Example Quest Standard Edition", STANDARD_UNLOCKS),
        released_game(LIVE, "Example Racer", LIVE_SINCE, extends=OLDER),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        game_pass(PASS_PC, "Example PC Pass"),
        emerald_products={
            BASE: emerald_product(
                BASE,
                {
                    PASS_ULTIMATE: (STANDARD_UNLOCKS, None),
                    PASS_PC: (STANDARD_UNLOCKS, "2028-01-01T00:00:00Z"),
                },
            )
        },
    )

    records = run(client)

    # Wishlist order (the Premium edition was added first), not the order of the IDs.
    premium, live = records
    assert (premium.product_id, premium.kind) == (PREMIUM, "concrete")
    assert premium.unlock == unlock(2027, 2, 18, 16)
    assert premium.standard == unlock(2027, 2, 23, 16)
    assert premium.editions == (
        EditionUnlock(STANDARD, "Example Quest Standard Edition", unlock(2027, 2, 23, 16)),
    )
    assert premium.passes == (
        PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), None),
        PassWindow("Example PC Pass", at(2027, 2, 23, 16), at(2028, 1, 1)),
    )
    assert premium.game_pass_at_launch is True
    assert (live.product_id, live.kind, live.unlock) == (LIVE, "released", unlock(2025, 5, 1, 4))
    assert live.passes == ()

    assert len(asked(client, WISHLIST_URL)) == 1
    # Four rounds: the wishlisted products, the base the Premium edition points to, the edition
    # the base lists that was not fetched yet, and the Game Pass tiers. Only an edition looks for
    # its game: the older game that the Racer extends is nothing to fetch.
    assert catalog_batches(client) == [
        [LIVE, PREMIUM],
        [BASE],
        [STANDARD],
        [PASS_ULTIMATE, PASS_PC],
    ]
    assert game_pass_lookups(client) == [BASE]  # the released game is not asked about


def test_empty_wishlist_raises():
    client = make_client([])

    with pytest.raises(EmptyWishlistError):
        run(client)

    assert len(client.calls) == 1  # the wishlist read, and nothing after it


def test_catalog_that_returns_none_of_the_wishlist_fails():
    # A 200 answer that holds none of the wishlisted products. Were each taken for delisted, every
    # product would be described from the wishlist alone (a game dated only through its editions
    # would lose its date, every Game Pass tag would go) in a run that succeeded. The catalog is
    # failing or has changed shape: the run stops, and asks nothing more.
    client = make_client(
        [
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
            summary(BASE, "Example Quest"),
        ],
    )

    with pytest.raises(CatalogEmptyError) as excinfo:
        run(client)

    assert isinstance(excinfo.value, CrossCheckError)  # so the program treats it as one
    message = str(excinfo.value)
    assert "none of the products on the wishlist (2 asked for)" in message
    assert PREMIUM not in message
    assert BASE not in message
    assert TEST_LIST_ID not in message
    assert catalog_batches(client) == [[BASE, PREMIUM]]
    assert game_pass_lookups(client) == []


def test_catalog_drop_degrades(caplog):
    client = make_client(
        [
            summary(GONE, "Example Vanished Quest", release_date="2027-01-15T05:00:00.0000000Z"),
            summary(LIVE, "Example Racer", release_date=LIVE_SINCE),
        ],
        released_game(LIVE, "Example Racer", LIVE_SINCE),
    )

    gone, live = run(client)

    assert gone.catalog_missing is True
    assert (gone.title, gone.kind, gone.unlock) == (
        "Example Vanished Quest",
        "concrete",
        unlock(2027, 1, 15, 5),
    )
    assert live.catalog_missing is False
    # A product the catalog does not know has no Game Pass information to look for.
    assert game_pass_lookups(client) == []
    [(name, message)] = logged_warnings(caplog)
    assert name == "xbox_wishlist.pipeline"
    assert GONE in message
    assert LIVE not in message


def test_cross_check_failure():
    # The store lists these two with a release date, yet the catalog shows no date and nothing to
    # buy: as if its format had changed. The third product reads fine.
    client = make_client(
        [
            summary(LIVE, "Example Racer", release_date=LIVE_SINCE),
            summary(BROKEN, "Example Unreadable Quest", release_date=PREMIUM_UNLOCKS),
            summary(BROKEN_TOO, "Example Unreadable Quest", release_date=STANDARD_UNLOCKS),
        ],
        released_game(LIVE, "Example Racer", LIVE_SINCE),
        unreadable_game(BROKEN),
        unreadable_game(BROKEN_TOO),
    )

    with pytest.raises(CrossCheckError) as excinfo:
        run(client)

    message = str(excinfo.value)
    assert BROKEN in message
    assert BROKEN_TOO in message
    assert LIVE not in message
    assert "Example" not in message  # product IDs only
    assert TEST_LIST_ID not in message


def test_game_pass_date_does_not_hide_a_cross_check_failure():
    # The catalog gives this game no date and nothing to buy, yet the wishlist says the store sells
    # it with a release date: as if the catalog's format had changed. Game Pass does date the game,
    # and is the last resort for a game nothing else dates, but the check is of the catalog, so
    # that stand-in must not hide the failure.
    client = make_client(
        [summary(BROKEN, "Example Unreadable Quest", release_date=STANDARD_UNLOCKS)],
        unreadable_game(BROKEN),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        emerald_products={
            BROKEN: emerald_product(BROKEN, {PASS_ULTIMATE: (STANDARD_UNLOCKS, None)})
        },
    )

    with pytest.raises(CrossCheckError) as excinfo:
        run(client)

    assert BROKEN in str(excinfo.value)
    assert game_pass_lookups(client) == []  # a run that has failed does not go on to ask


def test_cross_check_lets_legitimate_gaps_through():
    # A game with no date anywhere, and one whose date the publisher withdrew (its summary then
    # carries the store's placeholder), are unannounced: both sources agree there is no date.
    client = make_client(
        [
            summary(UNSCHEDULED, "Example Unscheduled Quest"),
            summary(WITHDRAWN, "Example Withdrawn Quest", release_date=SENTINEL_DATE),
        ],
        dcat_product(UNSCHEDULED, "Example Unscheduled Quest"),
        dcat_product(WITHDRAWN, "Example Withdrawn Quest"),
    )

    records = run(client)

    assert [(r.kind, r.unlock) for r in records] == [("unannounced", None)] * 2


TBC_DAY = "2026-11-19T05:00:00.0000000Z"


def pre_order_listed_for_its_date(actions):
    """A game on pre-order for ``TBC_DAY`` whose listing carries that instant too, as the store
    writes them; ``actions`` are what its one availability offers."""
    return dcat_product(
        BROKEN,
        "Example Unreadable Quest",
        orig=TBC_DAY,
        skus=[
            sku(
                "0017",
                preorder=True,
                availabilities=[availability(actions, preorder_date=TBC_DAY)],
            )
        ],
    )


def test_a_healthy_pre_order_passes_the_cross_check():
    client = make_client(
        [summary(BROKEN, "Example Unreadable Quest", release_date=TBC_DAY)],
        pre_order_listed_for_its_date(("Details", "Purchase")),
    )

    [record] = run(client)

    assert (record.kind, record.unlock) == ("concrete", unlock(2026, 11, 19, 5))


def test_cross_check_catches_a_dated_product_with_nothing_to_buy():
    # The same pre-order once "Purchase" has gone from what the catalog shows: it reads as a
    # listing that cannot be bought yet, so its date is only an estimate, and the timed launch
    # would become an all-day "date TBC" event. The wishlist still dates it, which it does only for
    # a product the store sells or pre-sells: the two disagree, so one of them has changed shape.
    client = make_client(
        [summary(BROKEN, "Example Unreadable Quest", release_date=TBC_DAY)],
        pre_order_listed_for_its_date(("Details",)),
    )

    with pytest.raises(CrossCheckError) as excinfo:
        run(client)

    message = str(excinfo.value)
    assert BROKEN in message
    assert "Example" not in message  # product IDs only
    assert TEST_LIST_ID not in message
    assert game_pass_lookups(client) == []


def test_cross_check_covers_add_ons():
    # The check is of the catalog, and add-ons come from it too: an add-on the wishlist dates but
    # the catalog gives no date and nothing to buy fails the run like a game would.
    client = make_client(
        [summary(ADDON, "Example Quest Season Pass", kind="Durable", release_date=PREMIUM_UNLOCKS)],
        dcat_product(
            ADDON,
            "Example Quest Season Pass",
            kind="Durable",
            skus=[sku("0017", preorder=True, availabilities=[availability(("Details",))])],
        ),
    )

    with pytest.raises(CrossCheckError) as excinfo:
        run(client)

    assert ADDON in str(excinfo.value)


def test_game_pass_404_degrades():
    # Emerald does not know the game (the fake answers 404 for any ID it was not given).
    client = make_client(
        [summary(BASE, "Example Quest", release_date=STANDARD_UNLOCKS)],
        preorder_game(BASE, "Example Quest", STANDARD_UNLOCKS),
    )

    [record] = run(client)

    assert (record.kind, record.unlock) == ("concrete", unlock(2027, 2, 23, 16))
    assert (record.passes, record.game_pass_at_launch) == ((), False)
    assert game_pass_lookups(client) == [BASE]
    assert catalog_batches(client) == [[BASE]]  # no tiers, so no tier names to fetch


def test_game_pass_503_fails():
    failure = FetchError("HTTP 503 from emerald.xboxservices.com", status=503)
    client = make_client(
        [summary(BASE, "Example Quest", release_date=STANDARD_UNLOCKS)],
        preorder_game(BASE, "Example Quest", STANDARD_UNLOCKS),
        emerald_products={BASE: failure},
    )

    with pytest.raises(FetchError) as excinfo:
        run(client)

    assert excinfo.value is failure
    assert not isinstance(excinfo.value, NotFound)


def test_catalog_503_fails():
    # Were the failure read as "the catalog has none of these", every product would look delisted
    # and be described from the wishlist alone, the cross-check would have nothing to compare, and
    # the run would succeed with a calendar of guesses.
    client = make_client(
        [summary(LIVE, "Example Racer", release_date=LIVE_SINCE)],
        released_game(LIVE, "Example Racer", LIVE_SINCE),
        cls=CatalogDown,
    )

    with pytest.raises(FetchError) as excinfo:
        run(client)

    assert excinfo.value.status == 503


def test_game_pass_can_be_the_only_date():
    # Not for sale and undated in the catalog, so the record built first is unannounced. Game Pass
    # says when the game arrives, and the record built again with that has the last resort for a
    # date.
    client = make_client(
        [summary(BASE, "Example Quest")],
        dcat_product(BASE, "Example Quest"),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        emerald_products={BASE: emerald_product(BASE, {PASS_ULTIMATE: (STANDARD_UNLOCKS, None)})},
    )

    [record] = run(client)

    assert (record.kind, record.unlock) == ("concrete", unlock(2027, 2, 23, 16))
    assert [window.name for window in record.passes] == ["Example Pass Ultimate"]


def test_pass_names_from_catalog(caplog):
    client = make_client(
        [summary(BASE, "Example Quest", release_date=STANDARD_UNLOCKS)],
        preorder_game(BASE, "Example Quest", STANDARD_UNLOCKS),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),  # the catalog lacks PASS_UNKNOWN
        emerald_products={
            BASE: emerald_product(
                BASE,
                {
                    PASS_UNKNOWN: (STANDARD_UNLOCKS, "2028-01-01T00:00:00Z"),
                    PASS_ULTIMATE: (STANDARD_UNLOCKS, None),
                },
            )
        },
    )

    [record] = run(client)

    assert record.passes == (
        PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), None),
        PassWindow(PASS_UNKNOWN, at(2027, 2, 23, 16), at(2028, 1, 1)),  # named by its ID
    )
    assert catalog_batches(client)[-1] == [PASS_ULTIMATE, PASS_UNKNOWN]
    [(name, message)] = logged_warnings(caplog)
    assert name == "xbox_wishlist.pipeline"
    assert PASS_UNKNOWN in message
    assert PASS_ULTIMATE not in message


def test_addon_gets_no_base_and_no_game_pass():
    # An add-on bundle that lists the game as its primary product, with no date of its own. The
    # game is on Game Pass, and so (in the fake) is the add-on itself: neither may be looked up,
    # or the add-on would take the game's entry date as its own unlock.
    pack = dcat_product(
        ADDON,
        "Example Quest Season Pass",
        kind="Durable",
        related=[(BASE, "Parent")],
        skus=[sku("0017", preorder=True, bundled=[(BASE, True)])],
    )
    tiers = {PASS_ULTIMATE: (STANDARD_UNLOCKS, None)}
    client = make_client(
        [summary(ADDON, "Example Quest Season Pass", kind="Durable")],
        pack,
        base_game(),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        emerald_products={BASE: emerald_product(BASE, tiers), ADDON: emerald_product(ADDON, tiers)},
    )

    [record] = run(client)

    assert record.product_kind == "addon"
    assert (record.kind, record.unlock, record.passes) == ("unannounced", None, ())
    assert (record.standard, record.editions) == (None, ())
    assert catalog_batches(client) == [[ADDON]]  # its game is never fetched
    assert game_pass_lookups(client) == []


def test_unresolved_base_and_missing_editions_are_logged(caplog):
    # ORPHAN is an edition whose game the catalog does not return. The game of the other two
    # editions lists a third that the catalog does not return either. Each record loses only the
    # detail that product would have added.
    client = make_client(
        [
            summary(ORPHAN, "Example Orphan Edition", release_date=PREMIUM_UNLOCKS),
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
            summary(STANDARD, "Example Quest Standard Edition", release_date=STANDARD_UNLOCKS),
        ],
        preorder_edition(ORPHAN, "Example Orphan Edition", PREMIUM_UNLOCKS, game=LOST_GAME),
        preorder_edition(PREMIUM, "Example Quest Premium Edition", PREMIUM_UNLOCKS),
        preorder_edition(STANDARD, "Example Quest Standard Edition", STANDARD_UNLOCKS),
        base_game(PREMIUM, STANDARD, LOST_EDITION),
        emerald_products={BASE: emerald_product(BASE, {}), ORPHAN: emerald_product(ORPHAN, {})},
    )

    orphan, premium, standard = run(client)

    assert (orphan.kind, orphan.unlock) == ("concrete", unlock(2027, 2, 18, 16))
    assert (orphan.standard, orphan.editions) == (None, ())
    assert premium.editions == (
        EditionUnlock(STANDARD, "Example Quest Standard Edition", unlock(2027, 2, 23, 16)),
    )
    assert standard.editions == (
        EditionUnlock(PREMIUM, "Example Quest Premium Edition", unlock(2027, 2, 18, 16)),
    )
    assert catalog_batches(client) == [
        [ORPHAN, PREMIUM, STANDARD],
        [BASE, LOST_GAME],
        [LOST_EDITION],
    ]
    # An edition with no game to ask about is asked about itself.
    assert game_pass_lookups(client) == [BASE, ORPHAN]
    # One warning for the orphan and one for the game that lost an edition, not one per edition.
    unresolved, missing = logged_warnings(caplog)
    assert unresolved[0] == missing[0] == "xbox_wishlist.pipeline"
    assert ORPHAN in unresolved[1]
    assert BASE in missing[1]
    assert LOST_EDITION in missing[1]


def test_a_shared_base_is_asked_about_once():
    # The game itself and its Premium edition are both on the list, and both are still to come.
    client = make_client(
        [
            summary(BASE, "Example Quest"),
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
        ],
        base_game(PREMIUM, STANDARD),
        preorder_edition(PREMIUM, "Example Quest Premium Edition", PREMIUM_UNLOCKS),
        preorder_edition(STANDARD, "Example Quest Standard Edition", STANDARD_UNLOCKS),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        emerald_products={BASE: emerald_product(BASE, {PASS_ULTIMATE: (STANDARD_UNLOCKS, None)})},
    )

    game, premium = run(client)

    window = PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), None)
    assert (game.kind, game.unlock) == ("concrete", unlock(2027, 2, 23, 16))
    assert game.passes == premium.passes == (window,)
    assert game_pass_lookups(client) == [BASE]
    # The Premium edition's game was already fetched, so that round asks for nothing.
    assert catalog_batches(client) == [[BASE, PREMIUM], [STANDARD], [PASS_ULTIMATE]]


def test_market_locale_and_now_are_passed_through():
    # The game launches on a day long past by the real clock but still ahead of the given time, so
    # a pipeline that read the clock would see it released. It has a Game Pass tier to name, so
    # every kind of request is made: the wishlist, the catalog twice, and Game Pass.
    launch = "2025-02-23T16:00:00.0000000Z"
    client = make_client(
        [summary(BASE, "Example Quest", release_date=launch)],
        preorder_game(BASE, "Example Quest", launch),
        game_pass(PASS_ULTIMATE, "Example Pass Ultimate"),
        emerald_products={BASE: emerald_product(BASE, {PASS_ULTIMATE: (launch, None)})},
    )

    [record] = collect(client, TEST_LIST_ID, market="GB", locale="en-GB", now=at(2020, 1, 1))

    assert record.kind == "concrete"
    assert [window.name for window in record.passes] == ["Example Pass Ultimate"]
    wishlist, catalog, game_pass_product, tier_catalog = (url for url, _ in client.calls)
    assert wishlist.endswith("?locale=en-GB&details=true")
    assert game_pass_product.endswith("?locale=en-GB")
    assert catalog.endswith("&market=GB&languages=en-GB")
    assert tier_catalog.endswith("&market=GB&languages=en-GB")
