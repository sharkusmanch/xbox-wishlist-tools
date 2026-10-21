"""Game Pass windows for a product, read from xbox.com's product endpoint ("emerald").

Each Game Pass tier is a product of its own. For a game, the endpoint says per tier when the game
enters it (``entryDateUTC``) and when it leaves (``exitDateUTC``, absent while no exit is planned).
It is the one public source for these dates: the Display Catalog does not carry them for a game
that has not launched.
"""

import logging
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from xbox_wishlist.http import Client, NotFound
from xbox_wishlist.model import parse_instant

GAMEPASS_URL = "https://emerald.xboxservices.com/xboxcomfd/products/{product_id}?locale={locale}"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PassEntry:
    """One Game Pass tier a game is, or will be, part of.

    ``pass_id`` is the tier's product ID. ``entry`` and ``exit`` are UTC; each is ``None`` when the
    store gave no usable date, which for ``exit`` is the usual case.
    """

    pass_id: str
    entry: datetime | None
    exit: datetime | None


def fetch_pass_entries(client: Client, product_id: str, locale: str) -> list[PassEntry]:
    """The Game Pass tiers ``product_id`` belongs to, sorted by tier ID.

    A product emerald does not know (a 404) is on no tier, and so is one whose answer holds no
    pass information: Game Pass is detail on top of the dates, so a gap there is only a gap. Every
    other failure surfaces as the client's ``FetchError``. ``product_id`` and ``locale`` go into
    the URL percent-encoded.
    """
    url = GAMEPASS_URL.format(
        product_id=urllib.parse.quote(product_id, safe=""),
        locale=urllib.parse.quote(locale, safe=""),
    )
    try:
        payload = client.get_json(url, emerald=True)
    except NotFound:
        # Name the product and nothing more: log messages carry product IDs, never a URL.
        logger.warning(
            "no Game Pass information for %s: the product endpoint does not know it", product_id
        )
        return []
    entries = [
        PassEntry(
            pass_id=pass_id,
            entry=_instant(window, "entryDateUTC"),
            exit=_instant(window, "exitDateUTC"),
        )
        for pass_id, window in _pass_metadata(payload, product_id).items()
    ]
    return sorted(entries, key=lambda entry: entry.pass_id)


def _pass_metadata(payload: Any, product_id: str) -> dict:
    """``passMetadataByPassProductId`` of the summary for ``product_id``, else of the first one."""
    listed = payload.get("productSummaries") if isinstance(payload, dict) else None
    if not isinstance(listed, list):
        return {}
    summaries = [entry for entry in listed if isinstance(entry, dict)]
    chosen = next(
        (entry for entry in summaries if entry.get("productId") == product_id),
        summaries[0] if summaries else {},
    )
    metadata = chosen.get("passMetadataByPassProductId")
    return metadata if isinstance(metadata, dict) else {}


def _instant(window: Any, key: str) -> datetime | None:
    return parse_instant(window.get(key)) if isinstance(window, dict) else None
