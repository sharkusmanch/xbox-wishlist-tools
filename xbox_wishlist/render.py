"""Rendering the records as the tool's outputs, and writing them out all or nothing.

* ``render_ics``: the calendar, one event per dated game;
* ``render_lines``: the name-sorted text lists that a change watcher compares between runs;
* ``render_json``: every record, for other programs to read;
* ``write_outputs``: puts the files in place without ever leaving a half-written one.

An event sits at the moment the store says the wishlisted edition unlocks, written in UTC so the
calendar app shows it in the reader's own zone. The times in the description are in the display
zone instead, since that is where a person reads them.

An instant at exactly 00:00:00 UTC stands for a day, not for a time of day (see ``Unlock``), and
is never shown as a clock time: its event is all-day, and the description gives the date.
"""

import hashlib
import json
import os
import tempfile
import urllib.parse
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from xbox_wishlist.model import EditionUnlock, GameRecord, PassWindow, Unlock

CALENDAR_NAME = "Xbox Wishlist"
UID_DOMAIN = "xbox-wishlist-tools"

_PRODID = "-//xbox-wishlist-tools//EN"
_STORE_LINK = "https://www.xbox.com/{locale}/games/store/x/{product_id}"
_EVENT_LENGTH = timedelta(hours=1)
_MAX_OCTETS = 75  # per physical line of an ICS file, its line break not counted (RFC 5545, 3.1)

# The names are written out because the ones strftime gives follow the process's locale.
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# The store's names for where a game runs, as people say them; any other name is shown as it is.
_PLATFORMS = {
    "XboxSeriesX": "Xbox Series X|S",
    "XboxOne": "Xbox One",
    "PC": "PC",
    "XCloud": "Cloud",
    "Handheld": "Handheld",
}

# The kinds that come with a date. An ``unannounced`` product has none to show.
_DATED_KINDS = ("concrete", "released", "estimated")


def format_local(instant: datetime, tz: ZoneInfo) -> str:
    """``instant`` on the clock of ``tz``, as ``Tue 23 Feb 2027, 8:00 AM PST``.

    The zone's own abbreviation ends it, so it reads PST or PDT according to the date. Day and
    hour are built here because ``%-d`` and ``%-I`` are not portable (musl, Windows).

    Raises ``ValueError`` for an instant with no timezone, whose zone would be a guess.
    """
    local = _utc(instant).astimezone(tz)
    hour = local.hour % 12 or 12
    meridiem = "AM" if local.hour < 12 else "PM"
    return (
        f"{_WEEKDAYS[local.weekday()]} {local.day} {_MONTHS[local.month - 1]} {local.year}, "
        f"{hour}:{local.minute:02d} {meridiem} {local.tzname()}"
    )


def event_title(record: GameRecord) -> str:
    """The store's title, with ``(Game Pass)`` or ``(date TBC)`` after it where they apply.

    ``(Game Pass)`` goes on a game whose date is concrete and that joins Game Pass at launch.
    Once a game is out it says nothing about what is ahead. ``(date TBC)`` goes on an estimate.
    """
    title = record.title
    if record.game_pass_at_launch and record.kind == "concrete":
        title += " (Game Pass)"
    if record.kind == "estimated":
        title += " (date TBC)"
    return title


def event_description(record: GameRecord, tz: ZoneInfo, locale: str) -> str:
    """The event's details, one fact to a line and absent facts left out.

    In order: the store link; when the wishlisted edition unlocks (a time, a day, or a note that
    the date is not confirmed); the other editions that unlock early; the standard launch, when
    the wishlisted edition comes ahead of it; the Game Pass tiers, grouped by the moment they take
    the game in; the platforms; and ``Pre-order``. The game's other editions are left to the JSON.

    Times are in ``tz``. An instant at midnight UTC is a day the store gave, so it is shown as a
    date. The standard launch is mentioned only when the unlock is a time of day, not a day or an
    estimate.
    """
    unlock = record.unlock
    lines = [_store_link(record.product_id, locale)]
    if record.kind == "estimated":
        lines.append("Date not confirmed by the store")
    elif unlock is not None and unlock.date_only:
        lines.append(f"Release date: {unlock.iso()}")
    elif unlock is not None:
        lines.append(f"Unlocks: {format_local(unlock.instant, tz)}")

    for edition in record.early_access:
        lines.append(f"{edition.title} early access: {_when(edition.unlock.instant, tz)}")
    standard = record.standard
    if _timed(record) and standard is not None and unlock.instant < standard.instant:
        lines.append(f"Standard launch: {_when(standard.instant, tz)}")
    lines.extend(_game_pass_lines(record.passes, tz))

    if record.platforms:
        lines.append("Platforms: " + ", ".join(_PLATFORMS.get(p, p) for p in record.platforms))
    if record.preorder:
        lines.append("Pre-order")
    return "\n".join(lines)


def render_ics(
    records: Iterable[GameRecord],
    *,
    tz: ZoneInfo,
    locale: str,
    generated_at: datetime,
    include_addons: bool = False,
) -> str:
    """The calendar for ``records`` as ICS text: CRLF line endings, lines folded at 75 octets.

    There is an event for each concrete, released or estimated record that has an unlock, and
    only for games unless ``include_addons``. Events are in unlock order, then by product ID.
    A timed event starts at the unlock, in UTC, and lasts an hour. A date-only unlock and every
    estimate give an all-day event on the unlock's UTC date. An event's UID is built from the
    product ID, so a moved time updates the event in place.

    ``generated_at`` becomes every event's DTSTAMP, in UTC. Raises ``ValueError`` if it has no
    timezone.
    """
    stamp = _ics_instant(generated_at)
    shown = [
        record
        for record in records
        if _dated(record) and (include_addons or record.product_kind == "game")
    ]
    shown.sort(key=lambda record: (record.unlock.instant, record.product_id))

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{_PRODID}",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{CALENDAR_NAME}",
    ]
    for record in shown:
        lines.extend(_event_lines(record, tz=tz, locale=locale, stamp=stamp))
    lines.append("END:VCALENDAR")
    return "".join(f"{_fold(line)}\r\n" for line in lines)


def render_lines(records: Iterable[GameRecord], *, concrete_only: bool) -> str:
    """``title<TAB><TAB>unlock`` for each dated record, sorted by title and ending in a newline.

    The unlock is ``YYYY-MM-DDTHH:MMZ``, or ``YYYY-MM-DD`` for a day. ``concrete_only`` keeps the
    concrete records, and otherwise released and estimated ones are listed too. The titles carry
    no tags, and nothing else that varies between runs (Game Pass, say), so that a change in a
    line means a game's date moved. Add-ons are listed like games; only the calendar leaves them
    out. There is no text at all when no record qualifies.

    The sort ignores case and falls back on the title as written, then the date, so the same
    records always give the same text, whatever order they come in.
    """
    kinds = ("concrete",) if concrete_only else _DATED_KINDS
    rows = [
        (record.title, record.unlock.iso())
        for record in records
        if record.kind in kinds and record.unlock is not None
    ]
    rows.sort(key=lambda row: (row[0].casefold(), row))
    return "".join(f"{title}\t\t{when}\n" for title, when in rows)


def render_json(records: Iterable[GameRecord]) -> str:
    """Every record as JSON, sorted by product ID: a list of objects, indented, ending in a newline.

    Nothing is left out: unannounced products, add-ons and the editions the calendar does not
    show are all here. Unlocks are as ``Unlock.iso()`` writes them (``dateOnly`` says whether the
    store gave a day); Game Pass dates and ``added`` are ``YYYY-MM-DDTHH:MM:SSZ``. A date the
    store did not give is ``null``.
    """
    entries = [_json_record(record) for record in sorted(records, key=lambda r: r.product_id)]
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def render_meta(json_text: str, count: int, generated_at: datetime) -> str:
    """The sidecar of ``wishlist.json``: when the run was, how many products, and a hash of its bytes.

    ``json_text`` is the text ``render_json`` gave, hashed as the UTF-8 it is written as, so a
    reader can tell that the file it read is whole and which run made it. ``generated_at`` is
    written in UTC as ``YYYY-MM-DDTHH:MM:SSZ``. The text ends in a newline.
    """
    meta = {
        "generated_at": generated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": count,
        "sha256": hashlib.sha256(json_text.encode("utf-8")).hexdigest(),
    }
    return json.dumps(meta, indent=2) + "\n"


def write_outputs(output_dir: Path, files: dict[str, str]) -> None:
    """Write each of ``files`` (file name to text) into ``output_dir``, which is created if needed.

    A reader never sees half a file. Every file is first written out whole, next to its
    destination; only when all of them have been is each moved into place with ``os.replace``,
    which is atomic. So a failure while writing (the disk full, text that cannot be encoded)
    replaces nothing, and the temporary files are removed whatever happens. Should a move itself
    fail, which is not expected, the files moved before it stay replaced.

    The text is written as UTF-8 without newline translation, so the CRLF of a calendar survives.
    Files are readable by everyone, as the file server that publishes them runs as another user.

    Raises ``OSError`` when a file cannot be written or moved, and ``UnicodeEncodeError`` for
    text that cannot be encoded.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, Path]] = []
    try:
        for name, text in files.items():
            staged.append((_stage(output_dir, name, text), output_dir / name))
        for temporary, destination in staged:
            os.replace(temporary, destination)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)  # the ones already moved no longer exist


# --- helpers ------------------------------------------------------------------------


def _utc(instant: datetime) -> datetime:
    """``instant`` in UTC; one with no timezone is refused.

    ``astimezone`` would read a naive datetime as the machine's local time, and the output would
    then differ from one machine to the next.
    """
    if instant.utcoffset() is None:
        raise ValueError("a datetime needs a timezone to name an instant")
    return instant.astimezone(UTC)


def _dated(record: GameRecord) -> bool:
    """Whether the record has a date to show: a concrete, released or estimated unlock."""
    return record.kind in _DATED_KINDS and record.unlock is not None


def _timed(record: GameRecord) -> bool:
    """Whether the record's unlock is a moment rather than a day.

    That holds for a real time of day on a record that is not an estimate. An estimate is a
    placeholder day however its instant reads, and showing a time on it would claim too much.
    """
    return record.unlock is not None and record.kind != "estimated" and not record.unlock.date_only


def _when(instant: datetime, tz: ZoneInfo) -> str:
    """``instant`` for the description: its date if that is all it is, else the time in ``tz``."""
    unlock = Unlock(instant)  # refuses an instant with no timezone
    return unlock.iso() if unlock.date_only else format_local(instant, tz)


def _game_pass_lines(passes: tuple[PassWindow, ...], tz: ZoneInfo) -> list[str]:
    """A line for each moment some tiers take the game in, earliest first.

    Tiers that do so together share a line (``Game Pass — A / B: when``), in the order they are
    given. A tier with no entry date is left out.
    """
    names_by_entry: dict[datetime, list[str]] = {}
    for window in passes:
        if window.entry is not None:
            names_by_entry.setdefault(window.entry, []).append(window.name)
    return [
        f"Game Pass — {' / '.join(names_by_entry[entry])}: {_when(entry, tz)}"
        for entry in sorted(names_by_entry)
    ]


def _store_link(product_id: str, locale: str) -> str:
    """The product's page on xbox.com.

    Both parts are percent-encoded, so neither can end the line or the URL early.
    """
    return _STORE_LINK.format(
        locale=urllib.parse.quote(locale, safe=""),
        product_id=urllib.parse.quote(product_id, safe=""),
    )


def _event_lines(record: GameRecord, *, tz: ZoneInfo, locale: str, stamp: str) -> list[str]:
    """The lines of one VEVENT, unfolded, for a record with an unlock."""
    instant = record.unlock.instant
    if _timed(record):
        start = f"DTSTART:{_ics_instant(instant)}"
        end = f"DTEND:{_ics_instant(instant + _EVENT_LENGTH)}"
    else:
        day = instant.date()
        start = f"DTSTART;VALUE=DATE:{_ics_date(day)}"
        end = f"DTEND;VALUE=DATE:{_ics_date(day + timedelta(days=1))}"
    return [
        "BEGIN:VEVENT",
        f"UID:{_escape(record.product_id)}@{UID_DOMAIN}",
        f"DTSTAMP:{stamp}",
        start,
        end,
        f"SUMMARY:{_escape(event_title(record))}",
        f"DESCRIPTION:{_escape(event_description(record, tz, locale))}",
        f"URL:{_store_link(record.product_id, locale)}",
        "CATEGORIES:game_release",
        "END:VEVENT",
    ]


def _ics_instant(instant: datetime) -> str:
    return _utc(instant).strftime("%Y%m%dT%H%M%SZ")


def _ics_date(day: date) -> str:
    return day.strftime("%Y%m%d")


def _escape(text: str) -> str:
    r"""``text`` as an ICS TEXT value (RFC 5545, 3.3.11).

    A backslash, a semicolon and a comma are escaped with a backslash, and every kind of line
    break becomes ``\n``. So no title can end its line or begin a property of its own.
    """
    escaped = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return escaped.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def _fold(line: str) -> str:
    """``line`` as physical lines of at most 75 octets (RFC 5545, 3.1), joined by CRLF and a space.

    The line is cut before the character that would take a physical line past the limit, so a
    multi-byte character is never split, and a continuation line counts its leading space. A
    reader undoes it by removing each CRLF and the space after it.
    """
    physical: list[str] = []
    current: list[str] = []
    used = 0
    for character in line:
        width = len(character.encode("utf-8"))
        if used + width > _MAX_OCTETS:
            physical.append("".join(current))
            current, used = [" "], 1
        current.append(character)
        used += width
    physical.append("".join(current))
    return "\r\n".join(physical)


def _iso_z(instant: datetime | None) -> str | None:
    """``2027-02-23T16:00:00Z`` for an instant, ``None`` for none."""
    return None if instant is None else _utc(instant).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_record(record: GameRecord) -> dict:
    unlock, standard = record.unlock, record.standard
    return {
        "productId": record.product_id,
        "title": record.title,
        "productKind": record.product_kind,
        "kind": record.kind,
        "unlock": unlock.iso() if unlock is not None else None,
        "dateOnly": unlock is not None and unlock.date_only,
        "standard": standard.iso() if standard is not None else None,
        "earlyAccess": [_json_edition(edition) for edition in record.early_access],
        "editions": [_json_edition(edition) for edition in record.editions],
        "gamePass": [
            {"name": window.name, "entry": _iso_z(window.entry), "exit": _iso_z(window.exit)}
            for window in record.passes
        ],
        "gamePassAtLaunch": record.game_pass_at_launch,
        "platforms": list(record.platforms),
        "preorder": record.preorder,
        "catalogMissing": record.catalog_missing,
        "added": _iso_z(record.added),
    }


def _json_edition(edition: EditionUnlock) -> dict:
    return {
        "productId": edition.product_id,
        "title": edition.title,
        "unlock": edition.unlock.iso(),
    }


def _stage(directory: Path, name: str, text: str) -> Path:
    """Write ``text`` to a new temporary file in ``directory``, and give back its path.

    The name starts with a dot, so a directory listing of the output does not show it. If the
    write fails nothing is left behind.
    """
    descriptor, temporary_name = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)  # mkstemp makes it private to this user
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary
