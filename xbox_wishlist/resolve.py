"""Deciding when a wishlisted product unlocks, and what it is, from catalog data already fetched.

Everything here is pure: products and Game Pass windows go in and a ``GameRecord`` comes out, with
nothing fetched, logged or raised. A product the catalog did not return, or a base game or edition
it left out, only removes detail from the record.

The rules follow what the wishlist is for: knowing the exact time the store says the wishlisted
edition can be played. The event follows that edition, and the game's other editions go in the
details, early access (an edition unlocking before the standard launch) among them.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from xbox_wishlist.catalog import (
    base_candidates,
    bundle_ids,
    is_bundle,
    is_game,
    is_preorder,
    is_purchasable,
    licence_unlocks,
    listing_date,
    own_unlock,
    title,
)
from xbox_wishlist.model import EditionUnlock, GameRecord, PassWindow, Unlock, parse_instant
from xbox_wishlist.wishlist import WishlistItem

# Early-access windows are 1-7 days in practice; an unlock further out is a later release.
EARLY_ACCESS_WINDOW = timedelta(days=14)

# A listing date is often a bare date (00:00Z) while the real unlock falls later that day, or after
# midnight UTC for an evening launch in the US. It is also how far an edition's own date can run
# behind its game's launch and still be the launch (see ``build_record``).
LISTING_DATE_TOLERANCE = timedelta(days=2)

# A Game Pass tier that takes the game in within this long after the standard launch counts as
# being there at launch.
_GAME_PASS_GRACE = timedelta(days=1)


def resolve_base(product: dict, products: dict[str, dict]) -> str | None:
    """The ID of the base game that ``product`` is, or is an edition of; ``None`` if not found.

    A game that bundles nothing is its own base. An edition is a bundle, and its base is one of
    its ``base_candidates`` that was fetched (it is in ``products``) and is a game: a bundle can
    list a pre-order bonus item first, so a candidate is never taken on trust. Of the games, the
    first that lists ``product`` among its own bundles is preferred, and failing that the first.
    """
    product_id = product.get("ProductId")
    if is_game(product) and not is_bundle(product):
        return product_id if isinstance(product_id, str) and product_id else None
    games = [pid for pid in base_candidates(product) if pid in products and is_game(products[pid])]
    for pid in games:
        if product_id in bundle_ids(products[pid]):
            return pid
    return games[0] if games else None


def standard_launch(base: dict | None, editions: list[dict]) -> Unlock | None:
    """When the game unlocks for everyone, or ``None`` if the catalog dates nothing.

    The unlocks to go by are the base game's licence unlocks where there are any (an edition
    bundle can be dated after the true launch, a real "Standard Edition" by a day and a half, so
    the licence comes first), and otherwise those of the ``editions`` and the base. Early access
    runs just ahead of the launch, while an unlock far from it belongs to another release (a
    complete edition of a game that is already out) or is a stray (a key from months before).

    So the base game's own listing date, when it has a real one, anchors the search: the launch is
    the latest unlock from ``EARLY_ACCESS_WINDOW`` before that date to ``LISTING_DATE_TOLERANCE``
    after it. Without a date, or when no unlock is near it (the listing may be a placeholder
    day), it is the latest unlock within ``EARLY_ACCESS_WINDOW`` of the earliest one.
    """
    unlocks = _launch_candidates(base, editions)
    anchor = listing_date(base) if base is not None else None
    if anchor is not None:
        start = anchor.instant - EARLY_ACCESS_WINDOW
        end = anchor.instant + LISTING_DATE_TOLERANCE
        near = [unlock for unlock in unlocks if start <= unlock.instant <= end]
        if near:
            return _latest(near)
    return _launch_among(unlocks)


def classify(unlock: Unlock | None, *, on_sale: bool, listing: Unlock | None, now: datetime) -> str:
    """How far the date can be trusted: concrete, released, estimated or unannounced.

    An unlock still to come is concrete, and one that has passed is released. With none, a product
    on sale now is released too (there is no date to show). Otherwise a day on the listing that is
    still to come is only an estimate, since a listing that cannot be bought yet may carry a
    placeholder day; anything else is unannounced.
    """
    if unlock is not None:
        return "concrete" if unlock.instant > now else "released"
    if on_sale:
        return "released"
    if listing is not None and listing.instant > now:
        return "estimated"
    return "unannounced"


def build_record(
    item: WishlistItem,
    products: dict[str, dict],
    passes: tuple[PassWindow, ...],
    now: datetime,
) -> GameRecord:
    """The record of everything known about the wishlisted ``item``.

    ``products`` are the catalog's products by ID and ``passes`` the Game Pass tiers of the game.

    ``unlock`` is the wishlisted product's own moment. A product that cannot be bought has no
    moment of its own (a base game whose editions are what is sold, or a listing not on sale yet),
    so it takes the standard launch of its game, then the first Game Pass entry (one that has
    passed too: the game came out then). A product that can be bought gets no such stand-in: with
    no date of its own it is released if on sale now, and otherwise unannounced, or only estimated
    when its listing carries a day still to come (that day then stands in for ``unlock``).

    An edition that the catalog dates a little after its game's standard launch, by no more than
    ``LISTING_DATE_TOLERANCE``, unlocks with the game: ``unlock`` is capped at ``standard``, before
    the launch and after it alike. An edition dated later than that is a release of its own (a
    complete edition, say) and keeps its date.
    """
    product = products.get(item.product_id)
    if product is None:
        return _record_without_catalog(item, now)

    base, editions_by_id = _base_and_editions(item.product_id, product, products)
    standard = None if base is None else standard_launch(base, list(editions_by_id.values()))

    purchasable, preorder = is_purchasable(product), is_preorder(product)
    unlock = own_unlock(product)
    if unlock is None and not purchasable:
        unlock = standard if standard is not None else _earliest_entry(passes)
    # A bundle's own date can fall a little after the game's real launch (a day and a half has been
    # seen). It is listing metadata, and the bundle unlocks when the game does, so the launch caps
    # it. Not only while the launch is still to come: the event would otherwise move to the late
    # date at the launch, which reads as a changed date. A date further out than a listing runs
    # late is a release of its own (a complete edition months on) and is kept.
    if (
        unlock is not None
        and standard is not None
        and standard.instant < unlock.instant <= standard.instant + LISTING_DATE_TOLERANCE
    ):
        unlock = standard
    listing = listing_date(product) if unlock is None else None
    kind = classify(unlock, on_sale=purchasable and not preorder, listing=listing, now=now)
    if kind == "estimated":
        unlock = listing

    editions = _edition_unlocks(editions_by_id, leaving_out=item.product_id)
    early_access = tuple(
        edition
        for edition in editions
        if standard is not None and edition.unlock.instant < standard.instant
    )
    reference = standard if standard is not None else unlock
    return GameRecord(
        product_id=item.product_id,
        title=title(product) or _text(item.summary.get("title")) or item.product_id,
        product_kind="game" if is_game(product) else "addon",
        added=item.added,
        kind=kind,
        unlock=unlock,
        standard=standard,
        early_access=early_access,
        editions=editions,
        passes=tuple(passes),
        game_pass_at_launch=_game_pass_at_launch(passes, reference),
        platforms=_platforms(item.summary),
        preorder=preorder,
        catalog_missing=False,
    )


# --- helpers ------------------------------------------------------------------------


def _record_without_catalog(item: WishlistItem, now: datetime) -> GameRecord:
    """A record for a product the catalog did not return, from the wishlist's own summary.

    The summary gives a title, a kind, platforms and, for a product the store sells or pre-sells,
    a release date. There is nothing to say about editions or Game Pass.
    """
    summary = item.summary
    released = parse_instant(summary.get("releaseDate"))
    unlock = Unlock(released) if released is not None else None
    return GameRecord(
        product_id=item.product_id,
        title=_text(summary.get("title")) or item.product_id,
        product_kind="game" if _text(summary.get("productKind")).lower() == "game" else "addon",
        added=item.added,
        kind=classify(unlock, on_sale=False, listing=None, now=now),
        unlock=unlock,
        standard=None,
        early_access=(),
        editions=(),
        passes=(),
        game_pass_at_launch=False,
        platforms=_platforms(summary),
        preorder=False,
        catalog_missing=True,
    )


def _base_and_editions(
    product_id: str, product: dict, products: dict[str, dict]
) -> tuple[dict | None, dict[str, dict]]:
    """The base game of a wishlisted product and its editions that were fetched, by product ID.

    The editions are those the base lists as bundles, plus the wishlisted product when it is an
    edition the base does not list: its date still says when the game unlocks. Both come back
    empty when the base cannot be found, and for an add-on: editions belong to games, and an
    add-on must not borrow its game's dates.
    """
    base_id = resolve_base(product, products) if is_game(product) else None
    base = products.get(base_id) if base_id is not None else None
    if base is None:
        return None, {}
    ids = bundle_ids(base)
    if base_id != product_id:
        ids = [*ids, product_id]
    return base, {pid: products[pid] for pid in ids if pid in products}


def _edition_unlocks(editions: dict[str, dict], *, leaving_out: str) -> tuple[EditionUnlock, ...]:
    """The editions that have an unlock, in the order they unlock and then by product ID.

    A fixed order keeps the output from changing when the catalog reorders its links.
    """
    found = []
    for pid, edition in editions.items():
        edition_unlock = own_unlock(edition) if pid != leaving_out else None
        if edition_unlock is not None:
            found.append(EditionUnlock(pid, title(edition) or pid, edition_unlock))
    return tuple(sorted(found, key=lambda entry: (entry.unlock.instant, entry.product_id)))


def _earliest_entry(passes: tuple[PassWindow, ...]) -> Unlock | None:
    """The first moment a Game Pass tier takes the game in, whether or not it has passed.

    For a game nothing else dates, that is when it comes out: once the moment has passed the game
    is released, not unannounced.
    """
    entries = [window.entry for window in passes if window.entry is not None]
    return Unlock(min(entries)) if entries else None


def _game_pass_at_launch(passes: tuple[PassWindow, ...], reference: Unlock | None) -> bool:
    """Whether some tier takes the game in by a day after ``reference`` (the launch)."""
    if reference is None:
        return False
    cutoff = reference.instant + _GAME_PASS_GRACE
    return any(window.entry is not None and window.entry <= cutoff for window in passes)


def _launch_candidates(base: dict | None, editions: list[dict]) -> list[Unlock]:
    """The unlocks the standard launch is found among.

    The base game's licence unlocks if it has any, otherwise the own unlocks of the editions and
    the base.
    """
    if base is not None:
        licences = licence_unlocks(base)
        if licences:
            return licences
    products = ([base] if base is not None else []) + editions
    return [unlock for unlock in map(own_unlock, products) if unlock is not None]


def _launch_among(unlocks: list[Unlock]) -> Unlock | None:
    """The latest unlock within ``EARLY_ACCESS_WINDOW`` of the earliest one; ``None`` if none."""
    if not unlocks:
        return None
    cutoff = min(unlock.instant for unlock in unlocks) + EARLY_ACCESS_WINDOW
    return _latest(unlock for unlock in unlocks if unlock.instant <= cutoff)


def _latest(unlocks: Iterable[Unlock]) -> Unlock | None:
    return max(unlocks, key=lambda unlock: unlock.instant, default=None)


def _platforms(summary: dict) -> tuple[str, ...]:
    available = summary.get("availableOn")
    if not isinstance(available, list):
        return ()
    return tuple(platform for platform in available if isinstance(platform, str))


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
