"""Value types shared across the tool: instants read from Microsoft's services, and unlock times.

Microsoft marks a missing date with a far-future placeholder (``9998-12-30T00:00:00Z``) instead of
leaving the field out, so ``parse_instant`` folds the placeholder into ``None``.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

# An instant in this year or later is a "no date" placeholder, never a real date.
SENTINEL_YEAR = 2700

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
    in the year 2700 or later (judged in UTC): that is Microsoft's "no date" placeholder.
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
    return None if instant.year >= SENTINEL_YEAR else instant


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
