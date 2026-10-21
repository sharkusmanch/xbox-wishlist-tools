"""Fetching a wishlist and everything needed to describe it, in a few bounded rounds.

Each round asks only for what the rounds before it showed to be needed and has not been fetched
yet. The rounds are always these six, and each makes a bounded number of requests: the wishlist
round one, each catalog round one per 100 products it needs, and the Game Pass round one per
distinct game that is not out yet.

1. the wishlist;
2. the catalog's products for the wishlisted IDs;
3. the products the wishlisted editions may belong to (their base candidates);
4. the editions each base game lists;
5. Game Pass, for each game that is not out yet: one request per distinct game;
6. the catalog's products for the Game Pass tiers found, which give the tiers their names.

After round 4 the records are built from the catalog alone and cross-checked against the
wishlist's own summaries. The check comes before Game Pass is asked and never sees its dates: a
stand-in date from Game Pass must not hide a catalog that has stopped dating products. The records
of the games Game Pass has windows for are then built again with them.

Only games are followed to their base and editions, and only games are given Game Pass windows: an
add-on has none of its own, and must not borrow its game's launch (see ``resolve.build_record``).

A request that fails stops the run: ``FetchError`` propagates, and nothing partial is returned. A
gap in the data (a product the catalog lacks, a game Game Pass does not know) removes detail from
one record instead, and is logged as a warning; a catalog that lacks every product on the list is
no gap but a failure. Messages name product IDs and nothing else: never the wishlist ID, nor a
URL, which would carry it.
"""

import logging
from collections.abc import Iterable
from datetime import datetime

from xbox_wishlist.catalog import (
    base_candidates,
    bundle_ids,
    fetch_products,
    is_bundle,
    is_game,
    title,
)
from xbox_wishlist.gamepass import PassEntry, fetch_pass_entries
from xbox_wishlist.http import Client
from xbox_wishlist.model import GameRecord, PassWindow, parse_instant
from xbox_wishlist.resolve import build_record, resolve_base
from xbox_wishlist.wishlist import WishlistItem, fetch_wishlist, parse_wishlist

logger = logging.getLogger(__name__)


class EmptyWishlistError(Exception):
    """The wishlist holds no products: a cleared list, or a response that has lost them."""


class CrossCheckError(Exception):
    """The wishlist and the catalog disagree about whether products have a release date and can
    be bought.

    The message names the products by ID.
    """


class CatalogEmptyError(CrossCheckError):
    """The catalog returned none of the products on the wishlist: it is failing, or its format
    has changed. Taking every product for delisted would describe the whole list from the
    wishlist alone, in a run that looked like a success.

    A ``CrossCheckError``, since the two sources disagree about the whole list. The message gives
    the number of products asked for, and no IDs.
    """


def collect(
    client: Client, wishlist_id: str, *, market: str, locale: str, now: datetime
) -> list[GameRecord]:
    """The record of each product on the wishlist: one per product, in wishlist order.

    ``now`` is the time the records are judged at: an unlock after it is still to come.

    Raises ``EmptyWishlistError`` for a list with no products, and ``CatalogEmptyError`` (a
    ``CrossCheckError``) when the catalog returns none of them, before anything more is asked: one
    product the catalog lacks is a gap, all of them is a failure.

    Raises ``CrossCheckError`` when the wishlist's own summaries give a release date for a product
    that comes out of the catalog with no unlock time, or as one that cannot be bought (an
    estimate), which is how a change in the catalog's format shows. It must not pass as "no date
    announced" or "date TBC". The check is made on the records the catalog alone gives, before
    Game Pass is asked, so a date from Game Pass cannot hide the failure.

    A failed request surfaces as the client's ``FetchError``, and a wishlist of the wrong shape as
    ``WishlistFormatError``. The one exception is a Game Pass 404, which only says the game is on
    no tier.
    """
    items = parse_wishlist(fetch_wishlist(client, wishlist_id, locale))  # round 1
    if not items:
        raise EmptyWishlistError("the wishlist has no products")

    products: dict[str, dict] = {}

    def fetch_missing(ids: Iterable[str]) -> None:
        """Ask the catalog for those of ``ids`` that are not in ``products`` yet."""
        wanted = {pid for pid in ids if pid not in products}
        products.update(fetch_products(client, wanted, market, locale))

    fetch_missing(item.product_id for item in items)  # round 2
    if not any(item.product_id in products for item in items):
        raise CatalogEmptyError(
            f"the catalog returned none of the products on the wishlist ({len(items)} asked for); "
            "is it failing, or has its format changed?"
        )
    games = {
        item.product_id: products[item.product_id]
        for item in items
        if item.product_id in products and is_game(products[item.product_id])
    }
    fetch_missing(  # round 3
        pid for game in games.values() if is_bundle(game) for pid in base_candidates(game)
    )
    bases = {pid: resolve_base(game, products) for pid, game in games.items()}
    fetch_missing(  # round 4
        pid for base in bases.values() if base for pid in bundle_ids(products[base])
    )
    _log_gaps(items, products, bases)

    # The records the catalog alone gives. The cross-check is of the catalog, so it is made on
    # these and before Game Pass is asked: a stand-in date from Game Pass must not hide a catalog
    # that has stopped dating products, and a run that has failed need not make more requests.
    records = [build_record(item, products, (), now) for item in items]
    _cross_check(items, records)

    targets = _game_pass_targets(items, records, bases)
    entries = {  # round 5
        target: fetch_pass_entries(client, target, locale)
        for target in sorted(set(targets.values()))
    }
    fetch_missing(entry.pass_id for found in entries.values() for entry in found)  # round 6
    names = _pass_names(entries, products)
    passes = {
        pid: _windows(entries[target], names) for pid, target in targets.items() if entries[target]
    }
    return [
        build_record(item, products, passes[item.product_id], now)
        if item.product_id in passes
        else record
        for item, record in zip(items, records, strict=True)
    ]


# --- helpers ------------------------------------------------------------------------


def _log_gaps(
    items: list[WishlistItem], products: dict[str, dict], bases: dict[str, str | None]
) -> None:
    """Warn of each product the catalog left out, or a base game that could not be found."""
    for item in items:
        if item.product_id not in products:
            logger.warning(
                "the catalog did not return wishlisted product %s; describing it from the "
                "wishlist alone",
                item.product_id,
            )
    for product_id, base_id in bases.items():
        if base_id is None:
            logger.warning("no base game found for %s; its other editions are left out", product_id)
    for base_id in sorted({base_id for base_id in bases.values() if base_id}):
        missing = [pid for pid in bundle_ids(products[base_id]) if pid not in products]
        if missing:
            logger.warning(
                "the catalog did not return editions %s of %s; they are left out",
                ", ".join(missing),
                base_id,
            )


def _game_pass_targets(
    items: list[WishlistItem], records: list[GameRecord], bases: dict[str, str | None]
) -> dict[str, str]:
    """For each wishlisted game still to come, the product to ask Game Pass about.

    That is the game's base, or the product itself when no base was found. Add-ons are not in
    ``bases``, and neither is a product the catalog did not return, which has nothing to ask for.
    """
    return {
        item.product_id: bases[item.product_id] or item.product_id
        for item, record in zip(items, records, strict=True)
        if item.product_id in bases and record.kind != "released"
    }


def _pass_names(entries: dict[str, list[PassEntry]], products: dict[str, dict]) -> dict[str, str]:
    """The catalog's title for each Game Pass tier found; the tier's ID where it gives none."""
    names: dict[str, str] = {}
    for pass_id in sorted({entry.pass_id for found in entries.values() for entry in found}):
        name = title(products[pass_id]) if pass_id in products else ""
        if not name:
            logger.warning(
                "the catalog has no title for Game Pass tier %s; naming it by its ID", pass_id
            )
        names[pass_id] = name or pass_id
    return names


def _windows(found: list[PassEntry], names: dict[str, str]) -> tuple[PassWindow, ...]:
    """The Game Pass windows for ``found``, each under its tier's name."""
    return tuple(PassWindow(names[entry.pass_id], entry.entry, entry.exit) for entry in found)


def _cross_check(items: list[WishlistItem], records: list[GameRecord]) -> None:
    """Fail if the wishlist dates a product that the catalog gave no unlock time, or nothing to
    buy, for.

    ``records`` must be the ones the catalog alone gives: a stand-in date from Game Pass would
    hide the very failure this looks for.

    A summary carries a ``releaseDate`` only for a product the store sells or pre-sells, and the
    catalog then shows it as one that can be bought, with an unlock time. A record with no unlock,
    or only an estimate (a listing date on something that cannot be bought), disagrees: one of
    the two has changed shape. A date the publisher withdrew is gone from both, so it passes. A
    product the catalog did not return is described from the summary, so there is nothing to
    compare.
    """
    undated = [
        record.product_id
        for item, record in zip(items, records, strict=True)
        if not record.catalog_missing
        and (record.unlock is None or record.kind == "estimated")
        and parse_instant(item.summary.get("releaseDate")) is not None
    ]
    if undated:
        raise CrossCheckError(
            "the wishlist gives a release date but the catalog gives no unlock time, or nothing "
            "to buy, for: " + ", ".join(undated) + " (has the catalog's format changed?)"
        )
