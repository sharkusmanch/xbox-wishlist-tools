"""Value types shared across the tool: instants read from Microsoft's services, unlock times, and
the record of what is known about one wishlisted product.

Microsoft marks a missing date with a far-future placeholder (``9998-12-30T00:00:00Z``) instead of
leaving the field out, so ``parse_instant`` folds the placeholder into ``None``. The earliest
dates a .NET or SQL Server value can hold (``0001-01-01``, ``1753-01-01``), written for "always"
or "no date", are folded the same way.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

# An instant in this year or later is a "no date" placeholder, never a real date.
SENTINEL_YEAR = 2700

# An instant before this year is a placeholder too: .NET's DateTime.MinValue (0001-01-01) or the
# earliest date SQL Server holds (1753-01-01). Nothing the store sells unlocks before 1900.
EARLIEST_YEAR = 1900

_INSTANT = re.compile(
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<fraction>\d{1,7}))?"  # .NET writes up to seven fractional digits
    r"(?P<zone>Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)


def _zone(designator: str) -> timezone:
    if designator == "Z":
        return UTC
    sign = -1 if designator[0] == "-" else 1
    return timezone(sign * timedelta(hours=int(designator[1:3]), minutes=int(designator[4:6])))


def parse_instant(value: str | None) -> datetime | None:
    """Read an ISO 8601 instant such as ``2027-02-18T16:00:00.0000000Z`` as an aware UTC datetime.

    The seconds may carry up to seven fractional digits (anything past a microsecond is dropped)
    and the zone is ``Z`` or an offset such as ``-08:00``, which is converted to UTC. A value with
    no zone is rejected rather than guessed at.

    Returns ``None`` for a missing value, one that is not a well-formed instant, and any instant
    in the year 2700 or later, or before 1900 (judged in UTC): those are placeholders, Microsoft's
    "no date" and the earliest dates .NET and SQL Server can hold.
    """
    if not isinstance(value, str):  # raw JSON can hold any type
        return None
    match = _INSTANT.fullmatch(value.strip())
    if match is None:
        return None
    try:
        instant = datetime(
            int(match["year"]),
            int(match["month"]),
            int(match["day"]),
            int(match["hour"]),
            int(match["minute"]),
            int(match["second"]),
            int((match["fraction"] or "").ljust(6, "0")[:6]),
            tzinfo=_zone(match["zone"]),
        ).astimezone(UTC)
    except (ValueError, OverflowError):  # no such calendar date or time, or beyond datetime's range
        return None
    return instant if EARLIEST_YEAR <= instant.year < SENTINEL_YEAR else None


@dataclass(frozen=True)
class Unlock:
    """The moment a product becomes playable, held in UTC.

    Microsoft dates some listings to the day only and stores that as midnight UTC, so an instant
    at exactly 00:00:00 UTC stands for a date rather than a time of day: see ``date_only``.
    """

    instant: datetime

    def __post_init__(self) -> None:
        if self.instant.utcoffset() is None:
            raise ValueError("an Unlock needs a timezone-aware instant")
        # The class is frozen, so reach round it: whatever zone came in, ``instant`` is UTC.
        object.__setattr__(self, "instant", self.instant.astimezone(UTC))

    @property
    def date_only(self) -> bool:
        """Whether the store gave only a day: the instant is exactly 00:00:00 UTC."""
        return self.instant == self.instant.replace(hour=0, minute=0, second=0, microsecond=0)

    def iso(self) -> str:
        """``2027-02-23`` when date-only, otherwise ``2027-02-18T16:00Z`` (to the minute)."""
        day = self.instant.date().isoformat()
        if self.date_only:
            return day
        return f"{day}T{self.instant.hour:02d}:{self.instant.minute:02d}Z"


@dataclass(frozen=True)
class EditionUnlock:
    """One edition of a game, and the moment it unlocks."""

    product_id: str
    title: str
    unlock: Unlock


@dataclass(frozen=True)
class PassWindow:
    """A Game Pass tier a game is, or will be, part of, under the tier's name.

    ``entry`` and ``exit`` are UTC instants, each ``None`` when the store gave no usable date.
    """

    name: str
    entry: datetime | None
    exit: datetime | None


@dataclass(frozen=True)
class GameRecord:
    """Everything the outputs say about one wishlisted product.

    ``product_kind`` is ``"game"`` or ``"addon"``. ``kind`` is how far the date can be trusted:

    * ``"concrete"``: ``unlock`` is a moment still to come;
    * ``"released"``: it has passed, or the product is on sale now with no date (``unlock`` is
      then ``None``);
    * ``"estimated"``: the store lists a day for a product that cannot be bought yet, which may
      be a placeholder (``unlock`` holds it);
    * ``"unannounced"``: none of that (``unlock`` is ``None``).

    ``unlock`` is when the wishlisted edition can first be played. An edition the catalog dates
    only a little after the game's ``standard`` launch (two days at most) unlocks with its game, so
    its ``unlock`` is ``standard``, before the launch and after it; one dated later than that is a
    release of its own and keeps its date. ``standard`` is when the game unlocks for everyone,
    ``editions`` are the game's other editions that have an unlock (never the wishlisted product),
    and ``early_access`` are those of them that unlock before ``standard``.
    ``game_pass_at_launch`` says some Game Pass tier in ``passes`` takes the game in no later than
    a day after its launch: ``standard``, or ``unlock`` when there is no standard launch.
    ``catalog_missing`` marks a product the catalog did not return, which is described from the
    wishlist's own summary instead.
    """

    product_id: str
    title: str
    product_kind: str
    added: datetime | None
    kind: str
    unlock: Unlock | None
    standard: Unlock | None
    early_access: tuple[EditionUnlock, ...]
    editions: tuple[EditionUnlock, ...]
    passes: tuple[PassWindow, ...]
    game_pass_at_launch: bool
    platforms: tuple[str, ...]
    preorder: bool
    catalog_missing: bool
