"""Tests for rendering: the ICS calendar, the two text lists, the JSON dump and the atomic write.

Everything here is invented: "Example Quest" titles, ``9TEST...`` product IDs and made-up Game Pass
tier names. The times in the expected strings are worked out by hand from the zone rules, not by
running the code under test.
"""

import dataclasses
import itertools
import json
import os
import re
import stat
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from xbox_wishlist.model import EditionUnlock, GameRecord, PassWindow, Unlock
from xbox_wishlist.render import (
    CALENDAR_NAME,
    UID_DOMAIN,
    event_description,
    event_title,
    format_local,
    render_ics,
    render_json,
    render_lines,
    render_meta,
    write_outputs,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
GENERATED = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)

PREMIUM = "9TESTPREM001"
STANDARD = "9TESTSTD0001"
DELUXE = "9TESTDLX0001"
COMPLETE = "9TESTCMP0001"
ADDON = "9TESTADDON01"

PREMIUM_LINK = "https://www.xbox.com/en-US/games/store/x/9TESTPREM001"


def at(*parts):
    """A UTC datetime."""
    return datetime(*parts, tzinfo=UTC)


def unlock(*parts):
    """An ``Unlock`` at ``datetime(*parts)`` in UTC."""
    return Unlock(at(*parts))


# An upcoming game whose wishlisted Premium edition unlocks five days ahead of the standard launch.
RECORD = GameRecord(
    product_id=PREMIUM,
    title="Example Quest Premium Edition",
    product_kind="game",
    added=at(2026, 10, 19, 12),
    kind="concrete",
    unlock=unlock(2027, 2, 18, 16),
    standard=unlock(2027, 2, 23, 16),
    early_access=(),
    editions=(),
    passes=(),
    game_pass_at_launch=False,
    platforms=("XboxSeriesX", "PC"),
    preorder=False,
    catalog_missing=False,
)


def make(**changes) -> GameRecord:
    """``RECORD`` with ``changes`` applied."""
    return dataclasses.replace(RECORD, **changes)


def calendar(*records, **options) -> str:
    """The ICS for ``records``, shown in Pacific time with the en-US store."""
    return render_ics(list(records), tz=PACIFIC, locale="en-US", generated_at=GENERATED, **options)


def logical_lines(ics: str) -> list[str]:
    """The content lines of ``ics`` once the folding is undone."""
    assert ics.endswith("\r\n")
    return ics.removesuffix("\r\n").replace("\r\n ", "").split("\r\n")


def events(ics: str) -> list[dict[str, str]]:
    """Each VEVENT of ``ics`` as ``{property name with its parameters: raw value}``."""
    found: list[dict[str, str]] = []
    inside = False
    for line in logical_lines(ics):
        if line == "BEGIN:VEVENT":
            found.append({})
            inside = True
        elif line == "END:VEVENT":
            inside = False
        elif inside:
            name, _, value = line.partition(":")
            found[-1][name] = value
    return found


def text_of(value: str) -> str:
    r"""An ICS TEXT value read back: ``\n`` is a newline, ``\\`` ``\;`` ``\,`` their character."""
    return re.sub(r"\\(.)", lambda match: "\n" if match[1] in "nN" else match[1], value)


def physical_lines_of(ics: str, prefix: str) -> list[bytes]:
    """The physical lines of the property that starts with ``prefix``: it and its continuations."""
    physical = ics.encode("utf-8").split(b"\r\n")
    first = next(i for i, line in enumerate(physical) if line.startswith(prefix.encode()))
    last = first + 1
    while physical[last].startswith(b" "):
        last += 1
    return physical[first:last]


# --- the calendar ----------------------------------------------------------------


def test_calendar_envelope_and_event_properties():
    assert CALENDAR_NAME == "Xbox Wishlist"
    assert UID_DOMAIN == "xbox-wishlist-tools"

    lines = logical_lines(calendar(make()))
    description = next(line for line in lines if line.startswith("DESCRIPTION:"))
    lines.remove(description)

    assert lines == [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//xbox-wishlist-tools//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:Xbox Wishlist",
        "BEGIN:VEVENT",
        "UID:9TESTPREM001@xbox-wishlist-tools",
        "DTSTAMP:20261020T120000Z",
        "DTSTART:20270218T160000Z",
        "DTEND:20270218T170000Z",
        "SUMMARY:Example Quest Premium Edition",
        f"URL:{PREMIUM_LINK}",
        "CATEGORIES:game_release",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    assert text_of(description.removeprefix("DESCRIPTION:")) == (
        f"{PREMIUM_LINK}\n"
        "Unlocks: Thu 18 Feb 2027, 8:00 AM PST\n"
        "Standard launch: Tue 23 Feb 2027, 8:00 AM PST\n"
        "Platforms: Xbox Series X|S, PC"
    )


def test_nothing_to_render():
    ics = calendar()
    assert events(ics) == []
    assert logical_lines(ics)[0] == "BEGIN:VCALENDAR"
    assert logical_lines(ics)[-1] == "END:VCALENDAR"
    assert render_lines([], concrete_only=False) == ""
    assert render_json([]) == "[]\n"


@pytest.mark.parametrize(
    ("unlock_at", "start", "end"),
    [
        (at(2027, 2, 18, 16), "20270218T160000Z", "20270218T170000Z"),
        (at(2027, 2, 18, 23, 30), "20270218T233000Z", "20270219T003000Z"),
    ],
    ids=["within the day", "crossing midnight"],
)
def test_timed_event_utc_and_one_hour(unlock_at, start, end):
    [event] = events(calendar(make(unlock=Unlock(unlock_at))))
    assert event["DTSTART"] == start
    assert event["DTEND"] == end
    assert event["UID"] == "9TESTPREM001@xbox-wishlist-tools"
    assert not any(name.endswith("VALUE=DATE") for name in event)


@pytest.mark.parametrize(
    ("day", "start", "end"),
    [
        ((2024, 10, 11), "20241011", "20241012"),
        ((2026, 12, 31), "20261231", "20270101"),
        ((2028, 2, 28), "20280228", "20280229"),
    ],
)
def test_date_only_all_day(day, start, end):
    [event] = events(calendar(make(kind="released", unlock=unlock(*day), standard=None)))
    assert event["DTSTART;VALUE=DATE"] == start
    assert event["DTEND;VALUE=DATE"] == end
    assert "DTSTART" not in event
    assert "DTEND" not in event


@pytest.mark.parametrize("estimated_at", [at(2027, 6, 30), at(2027, 6, 30, 9, 45)])
def test_estimated_all_day_with_tbc_tag(estimated_at):
    # An estimate is a day even when the listing's instant has a time of day, and it says so.
    record = make(kind="estimated", unlock=Unlock(estimated_at), standard=unlock(2027, 7, 15, 16))
    [event] = events(calendar(record))
    assert event["SUMMARY"] == "Example Quest Premium Edition (date TBC)"
    assert event["DTSTART;VALUE=DATE"] == "20270630"
    assert event["DTEND;VALUE=DATE"] == "20270701"
    assert text_of(event["DESCRIPTION"]) == (
        f"{PREMIUM_LINK}\nDate not confirmed by the store\nPlatforms: Xbox Series X|S, PC"
    )


@pytest.mark.parametrize(
    ("kind", "game_pass", "expected"),
    [
        ("concrete", True, "Example Quest Premium Edition (Game Pass)"),
        ("concrete", False, "Example Quest Premium Edition"),
        ("released", True, "Example Quest Premium Edition"),
        ("estimated", True, "Example Quest Premium Edition (date TBC)"),
        ("estimated", False, "Example Quest Premium Edition (date TBC)"),
    ],
)
def test_game_pass_tag_only_when_concrete(kind, game_pass, expected):
    record = make(kind=kind, game_pass_at_launch=game_pass)
    assert event_title(record) == expected
    [event] = events(calendar(record))
    assert event["SUMMARY"] == expected


def test_addons_excluded_by_default_included_with_flag():
    game = make()
    addon = make(
        product_id=ADDON,
        title="Example Quest Cosmetic Pack",
        product_kind="addon",
        unlock=unlock(2027, 3, 1, 16),
    )
    assert [e["UID"] for e in events(calendar(game, addon))] == ["9TESTPREM001@xbox-wishlist-tools"]
    assert [e["UID"] for e in events(calendar(game, addon, include_addons=True))] == [
        "9TESTPREM001@xbox-wishlist-tools",
        "9TESTADDON01@xbox-wishlist-tools",
    ]


@pytest.mark.parametrize(
    "record",
    [
        make(kind="unannounced", unlock=None, standard=None),
        # On sale with no date, and a standard launch still to come: no day to put it on.
        make(kind="released", unlock=None),
        make(kind="unannounced"),  # never given an unlock in practice; the kind decides
    ],
    ids=["unannounced", "released without a date", "unannounced despite an unlock"],
)
def test_unannounced_has_no_event(record):
    assert events(calendar(record)) == []


def test_events_sorted_by_unlock_then_product_id():
    late = make(product_id="9TESTAAAA001", unlock=unlock(2027, 3, 1, 16))
    tie_high_id = make(product_id="9TESTZZZZ001", unlock=unlock(2027, 2, 1, 16))
    tie_low_id = make(product_id="9TESTAAAA002", unlock=unlock(2027, 2, 1, 16))
    midnight = make(product_id="9TESTMMMM001", kind="released", unlock=unlock(2027, 2, 1))

    ics = calendar(late, tie_high_id, tie_low_id, midnight)

    assert [e["UID"].split("@")[0] for e in events(ics)] == [
        "9TESTMMMM001",  # a day-only unlock is midnight UTC, ahead of the 16:00 ones that day
        "9TESTAAAA002",
        "9TESTZZZZ001",
        "9TESTAAAA001",
    ]


def test_dtstamp_is_generated_at_in_utc():
    pacific_morning = datetime(2026, 10, 20, 5, 30, 15, tzinfo=PACIFIC)  # PDT, so 12:30:15 UTC
    ics = render_ics([make()], tz=PACIFIC, locale="en-US", generated_at=pacific_morning)
    assert events(ics)[0]["DTSTAMP"] == "20261020T123015Z"


def test_store_link_uses_the_locale():
    link = "https://www.xbox.com/de-DE/games/store/x/9TESTPREM001"
    ics = render_ics([make()], tz=PACIFIC, locale="de-DE", generated_at=GENERATED)
    [event] = events(ics)
    assert event["URL"] == link
    assert text_of(event["DESCRIPTION"]).split("\n")[0] == link
    assert event_description(make(), PACIFIC, "de-DE").split("\n")[0] == link


def test_text_from_the_store_cannot_add_lines_to_the_calendar():
    # A title, a product ID or a locale carrying line breaks must not inject properties or events.
    record = make(
        product_id="9TEST,1;\r\nX-EVIL:3",
        title="Example Quest\r\nBEGIN:VEVENT\nX-EVIL:1\rEnd",
    )
    ics = render_ics([record], tz=PACIFIC, locale="en-US\r\nX-EVIL:2", generated_at=GENERATED)

    assert logical_lines(ics).count("BEGIN:VEVENT") == 1
    assert not any(line.startswith("X-EVIL") for line in logical_lines(ics))
    [event] = events(ics)
    assert text_of(event["SUMMARY"]) == "Example Quest\nBEGIN:VEVENT\nX-EVIL:1\nEnd"
    assert text_of(event["UID"]) == "9TEST,1;\nX-EVIL:3@xbox-wishlist-tools"
    assert "%0D%0A" in event["URL"]
    bare = ics.replace("\r\n", "")
    assert "\r" not in bare
    assert "\n" not in bare


def test_naive_datetimes_are_rejected():
    naive = datetime(2027, 2, 23, 16)  # no zone: which instant it names is a guess
    with pytest.raises(ValueError):
        format_local(naive, PACIFIC)
    with pytest.raises(ValueError):
        render_ics([make()], tz=PACIFIC, locale="en-US", generated_at=naive)


# --- escaping and folding --------------------------------------------------------


def test_escaping_and_folding():
    title = 'Ex, Am;ple \\ "Quest" ™ 🎮 ' + "Long" * 30
    ics = calendar(make(title=title))

    physical = ics.encode("utf-8").split(b"\r\n")
    assert physical.pop() == b""  # every line, the last included, ends in CRLF
    assert all(len(line) <= 75 for line in physical)
    for line in physical:
        line.decode("utf-8")  # strict: no character was cut in two

    summary = physical_lines_of(ics, "SUMMARY:")
    assert len(summary) > 1
    assert all(line.startswith(b" ") and not line.startswith(b"  ") for line in summary[1:])
    unfolded = events(ics)[0]["SUMMARY"]
    assert unfolded == 'Ex\\, Am\\;ple \\\\ "Quest" ™ 🎮 ' + "Long" * 30
    assert text_of(unfolded) == title


@pytest.mark.parametrize("filler", ["é", "™", "🎮"], ids=["2 octets", "3 octets", "4 octets"])
@pytest.mark.parametrize("pad", range(4))
def test_folding_fills_each_line_without_splitting_a_character(filler, pad):
    title = "a" * pad + filler * 70
    ics = calendar(make(title=title))
    lines = physical_lines_of(ics, "SUMMARY:")

    assert all(len(line) <= 75 for line in lines)
    decoded = [line.decode("utf-8") for line in lines]  # strict: no character was cut in two
    assert "".join([decoded[0], *(line[1:] for line in decoded[1:])]) == f"SUMMARY:{title}"
    # Greedy: a line breaks only where the next character would not have fitted.
    for line, following in itertools.pairwise(lines):
        next_character = following[1:].decode("utf-8")[0]
        assert len(line) + len(next_character.encode("utf-8")) > 75


@pytest.mark.parametrize(("length", "physical_count"), [(67, 1), (68, 2)])
def test_a_line_folds_only_past_75_octets(length, physical_count):
    lines = physical_lines_of(calendar(make(title="x" * length)), "SUMMARY:")  # "SUMMARY:" is 8
    assert len(lines) == physical_count
    assert len(lines[0]) == 75


# --- format_local ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (at(2027, 4, 7, 4), "Tue 6 Apr 2027, 9:00 PM PDT"),
        (at(2027, 2, 23, 16), "Tue 23 Feb 2027, 8:00 AM PST"),
        (at(2026, 12, 1, 5), "Mon 30 Nov 2026, 9:00 PM PST"),
    ],
)
def test_format_local_dst(instant, expected):
    assert format_local(instant, PACIFIC) == expected


@pytest.mark.parametrize(
    ("instant", "zone", "expected"),
    [
        (at(2027, 2, 23, 8), "America/Los_Angeles", "Tue 23 Feb 2027, 12:00 AM PST"),
        (at(2027, 2, 23, 8, 5), "America/Los_Angeles", "Tue 23 Feb 2027, 12:05 AM PST"),
        (at(2027, 2, 23, 20), "America/Los_Angeles", "Tue 23 Feb 2027, 12:00 PM PST"),
        (at(2027, 2, 23, 21), "America/Los_Angeles", "Tue 23 Feb 2027, 1:00 PM PST"),
        (at(2027, 3, 14, 9, 59), "America/Los_Angeles", "Sun 14 Mar 2027, 1:59 AM PST"),
        (at(2027, 3, 14, 10), "America/Los_Angeles", "Sun 14 Mar 2027, 3:00 AM PDT"),
        (at(2027, 2, 23, 16), "UTC", "Tue 23 Feb 2027, 4:00 PM UTC"),
        (at(2027, 2, 23, 16), "Asia/Kolkata", "Tue 23 Feb 2027, 9:30 PM IST"),
    ],
)
def test_format_local_clock_edges(instant, zone, expected):
    assert format_local(instant, ZoneInfo(zone)) == expected


# --- the description -------------------------------------------------------------


def test_description_lists_editions_and_game_pass():
    deluxe = EditionUnlock(DELUXE, "Example Quest Deluxe Edition", unlock(2026, 12, 1, 5))
    complete = EditionUnlock(COMPLETE, "Example Quest Complete Edition", unlock(2027, 6, 1, 5))
    record = make(
        product_id=STANDARD,
        title="Example Quest Standard Edition",
        unlock=unlock(2026, 12, 3, 5),
        standard=unlock(2026, 12, 3, 5),
        early_access=(deluxe,),
        editions=(deluxe, complete),  # the other editions are for the JSON; only early access shows
        passes=(
            PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), None),
            PassWindow("Example PC Pass", at(2027, 2, 23, 16), None),
        ),
    )
    assert event_description(record, PACIFIC, "en-US") == (
        "https://www.xbox.com/en-US/games/store/x/9TESTSTD0001\n"
        "Unlocks: Wed 2 Dec 2026, 9:00 PM PST\n"
        "Example Quest Deluxe Edition early access: Mon 30 Nov 2026, 9:00 PM PST\n"
        "Game Pass — Example Pass Ultimate / Example PC Pass: Tue 23 Feb 2027, 8:00 AM PST\n"
        "Platforms: Xbox Series X|S, PC"
    )


def test_description_of_a_released_game_gives_the_day():
    record = make(kind="released", unlock=unlock(2024, 10, 11), standard=None)
    assert event_description(record, PACIFIC, "en-US").split("\n")[:2] == [
        PREMIUM_LINK,
        "Release date: 2024-10-11",
    ]


@pytest.mark.parametrize(
    ("kind", "unlock_at", "standard_at", "shown"),
    [
        # The wishlisted edition unlocks ahead of the game: say when everyone else gets it.
        ("concrete", unlock(2027, 2, 18, 16), unlock(2027, 2, 23, 16), True),
        # Released but with the game still to come (an edition on sale ahead of its launch): same.
        ("released", unlock(2027, 2, 18, 16), unlock(2027, 2, 23, 16), True),
        ("concrete", unlock(2027, 2, 23, 16), unlock(2027, 2, 23, 16), False),  # unlocks with it
        ("concrete", unlock(2027, 2, 24, 16), unlock(2027, 2, 23, 16), False),  # a later edition
        ("concrete", unlock(2027, 2, 18, 16), None, False),  # no standard launch known
        ("concrete", unlock(2027, 2, 18), unlock(2027, 2, 23, 16), False),  # only a day: not timed
        ("estimated", unlock(2027, 2, 18, 16), unlock(2027, 2, 23, 16), False),  # an estimate
    ],
    ids=["early", "early but released", "same", "later", "unknown", "date only", "estimated"],
)
def test_standard_launch_line_only_for_an_early_timed_unlock(kind, unlock_at, standard_at, shown):
    lines = event_description(
        make(kind=kind, unlock=unlock_at, standard=standard_at), PACIFIC, "en-US"
    ).split("\n")
    assert ("Standard launch: Tue 23 Feb 2027, 8:00 AM PST" in lines) is shown
    assert any(line.startswith("Standard launch") for line in lines) is shown


def test_date_only_values_show_the_day_rather_than_a_time():
    # Midnight UTC stands for a day the store gave, not for 4 PM the evening before in Pacific.
    record = make(
        early_access=(EditionUnlock(DELUXE, "Example Quest Deluxe Edition", unlock(2027, 2, 16)),),
        standard=unlock(2027, 2, 23),
        passes=(PassWindow("Example Pass Ultimate", at(2027, 2, 23), None),),
    )
    lines = event_description(record, PACIFIC, "en-US").split("\n")
    assert "Unlocks: Thu 18 Feb 2027, 8:00 AM PST" in lines
    assert "Example Quest Deluxe Edition early access: 2027-02-16" in lines
    assert "Standard launch: 2027-02-23" in lines
    assert "Game Pass — Example Pass Ultimate: 2027-02-23" in lines


def test_game_pass_lines_group_by_entry_and_skip_tiers_without_a_date():
    passes = (
        PassWindow("Example Pass Core", at(2027, 3, 9, 16), None),
        PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), None),
        PassWindow("Example PC Pass", at(2027, 2, 23, 16), at(2027, 8, 1, 16)),
        PassWindow("Example Pass Unscheduled", None, None),
    )
    lines = event_description(make(passes=passes), PACIFIC, "en-US").split("\n")

    assert [line for line in lines if line.startswith("Game Pass")] == [
        "Game Pass — Example Pass Ultimate / Example PC Pass: Tue 23 Feb 2027, 8:00 AM PST",
        "Game Pass — Example Pass Core: Tue 9 Mar 2027, 8:00 AM PST",
    ]
    assert not any("Unscheduled" in line for line in lines)

    undated = (PassWindow("Example Pass Unscheduled", None, None),)
    assert "Game Pass" not in event_description(make(passes=undated), PACIFIC, "en-US")


@pytest.mark.parametrize(
    ("platforms", "shown"),
    [
        (("XboxSeriesX", "PC"), "Xbox Series X|S, PC"),
        (
            ("XboxSeriesX", "XboxOne", "PC", "XCloud", "Handheld"),
            "Xbox Series X|S, Xbox One, PC, Cloud, Handheld",
        ),
        (("XboxSeriesX", "FutureConsole"), "Xbox Series X|S, FutureConsole"),
    ],
)
def test_platforms_are_named_and_unknown_ones_kept(platforms, shown):
    lines = event_description(make(platforms=platforms), PACIFIC, "en-US").split("\n")
    assert f"Platforms: {shown}" in lines


def test_no_platforms_no_line():
    assert "Platforms" not in event_description(make(platforms=()), PACIFIC, "en-US")


def test_preorder_line_comes_last():
    lines = event_description(make(preorder=True), PACIFIC, "en-US").split("\n")
    assert lines[-2:] == ["Platforms: Xbox Series X|S, PC", "Pre-order"]
    assert "Pre-order" not in event_description(make(), PACIFIC, "en-US")


# --- the text lists --------------------------------------------------------------


def test_lines_sorted_with_times():
    premium = make(game_pass_at_launch=True)  # the lines carry no tags
    released = make(
        product_id="9TESTREL0001",
        title="example quest alpha",
        kind="released",
        unlock=unlock(2024, 10, 11),
    )
    estimated = make(
        product_id="9TESTEST0001",
        title="Example Quest Zeta",
        kind="estimated",
        unlock=unlock(2027, 6, 30),
    )
    twin = make(product_id="9TESTTWIN001", unlock=unlock(2027, 1, 5, 9))  # the same title, earlier
    records = [premium, estimated, released, twin]

    expected = (
        "example quest alpha\t\t2024-10-11\n"
        "Example Quest Premium Edition\t\t2027-01-05T09:00Z\n"
        "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
        "Example Quest Zeta\t\t2027-06-30\n"
    )
    assert render_lines(records, concrete_only=False) == expected
    # The input order does not matter.
    assert render_lines(records[::-1], concrete_only=False) == expected
    assert render_lines(records, concrete_only=True) == (
        "Example Quest Premium Edition\t\t2027-01-05T09:00Z\n"
        "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
    )


def test_lines_skip_records_without_a_date_and_keep_addons():
    records = [
        make(product_id="9TESTNONE001", kind="unannounced", unlock=None, standard=None),
        make(
            product_id="9TESTNONE002", title="Example Quest On Sale", kind="released", unlock=None
        ),
        make(
            product_id=ADDON,
            title="Example Quest Cosmetic Pack",
            product_kind="addon",
            unlock=unlock(2027, 3, 1, 16),
        ),
    ]
    # The text lists carry every dated product; only the calendar leaves add-ons off.
    assert render_lines(records, concrete_only=False) == (
        "Example Quest Cosmetic Pack\t\t2027-03-01T16:00Z\n"
    )


# --- the JSON --------------------------------------------------------------------


def test_json_shape():
    deluxe = EditionUnlock(DELUXE, "Example Quest Deluxe Edition", unlock(2026, 12, 1, 5))
    complete = EditionUnlock(COMPLETE, "Example Quest Complete Edition", unlock(2027, 6, 1))
    record = make(
        added=at(2026, 10, 19, 12, 34, 56),
        early_access=(deluxe,),
        editions=(deluxe, complete),
        passes=(
            PassWindow("Example Pass Ultimate", at(2027, 2, 23, 16), at(2027, 8, 1, 7, 30)),
            PassWindow("Example PC Pass", None, None),
        ),
        game_pass_at_launch=True,
        preorder=True,
    )

    text = render_json([record])
    [entry] = json.loads(text)

    assert list(entry) == [
        "productId",
        "title",
        "productKind",
        "kind",
        "unlock",
        "dateOnly",
        "standard",
        "earlyAccess",
        "editions",
        "gamePass",
        "gamePassAtLaunch",
        "platforms",
        "preorder",
        "catalogMissing",
        "added",
    ]
    assert entry == {
        "productId": "9TESTPREM001",
        "title": "Example Quest Premium Edition",
        "productKind": "game",
        "kind": "concrete",
        "unlock": "2027-02-18T16:00Z",
        "dateOnly": False,
        "standard": "2027-02-23T16:00Z",
        "earlyAccess": [
            {
                "productId": DELUXE,
                "title": "Example Quest Deluxe Edition",
                "unlock": "2026-12-01T05:00Z",
            }
        ],
        "editions": [
            {
                "productId": DELUXE,
                "title": "Example Quest Deluxe Edition",
                "unlock": "2026-12-01T05:00Z",
            },
            {
                "productId": COMPLETE,
                "title": "Example Quest Complete Edition",
                "unlock": "2027-06-01",
            },
        ],
        "gamePass": [
            {
                "name": "Example Pass Ultimate",
                "entry": "2027-02-23T16:00:00Z",
                "exit": "2027-08-01T07:30:00Z",
            },
            {"name": "Example PC Pass", "entry": None, "exit": None},
        ],
        "gamePassAtLaunch": True,
        "platforms": ["XboxSeriesX", "PC"],
        "preorder": True,
        "catalogMissing": False,
        "added": "2026-10-19T12:34:56Z",
    }
    assert text.startswith('[\n  {\n    "productId": "9TESTPREM001",\n')  # indent=2
    assert text.endswith("}\n]\n")


def test_json_lists_every_product_by_id_and_keeps_non_ascii_text():
    unannounced = make(
        product_id="9TESTZZZZ001",
        title="Example Quest ™",
        kind="unannounced",
        unlock=None,
        standard=None,
        added=None,
        catalog_missing=True,
    )
    addon = make(
        product_id=ADDON, product_kind="addon", kind="released", unlock=unlock(2024, 10, 11)
    )
    text = render_json([unannounced, make(), addon])

    entries = json.loads(text)
    assert [entry["productId"] for entry in entries] == [
        "9TESTADDON01",
        "9TESTPREM001",
        "9TESTZZZZ001",
    ]
    assert entries[0]["productKind"] == "addon"
    assert entries[0]["unlock"] == "2024-10-11"
    assert entries[0]["dateOnly"] is True
    assert entries[2]["unlock"] is None
    assert entries[2]["dateOnly"] is False
    assert entries[2]["standard"] is None
    assert entries[2]["added"] is None
    assert entries[2]["catalogMissing"] is True
    assert "™" in text
    assert "\\u" not in text


# --- writing ---------------------------------------------------------------------


def test_write_outputs_atomic(tmp_path):
    out = tmp_path / "xbox" / "output"  # neither level exists yet
    write_outputs(out, {"wishlist.ics": "old\r\n", "concrete.txt": "old\n"})
    assert (out / "concrete.txt").read_bytes() == b"old\n"

    files = {
        "wishlist.ics": "BEGIN:VCALENDAR\r\nSUMMARY:Example Quest ™ 🎮\r\nEND:VCALENDAR\r\n",
        "concrete.txt": "Example Quest\t\t2027-02-18T16:00Z\n",
    }
    write_outputs(out, files)

    assert sorted(path.name for path in out.iterdir()) == ["concrete.txt", "wishlist.ics"]
    for name, text in files.items():
        assert (out / name).read_bytes() == text.encode("utf-8")
    ics = (out / "wishlist.ics").read_bytes()
    assert ics.count(b"\r\n") == 3
    assert b"\r\r" not in ics


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_write_outputs_are_world_readable(tmp_path):
    # mkstemp makes files 0600, and the file server that publishes them runs as another user.
    write_outputs(tmp_path, {"concrete.txt": "x\n"})
    assert stat.S_IMODE((tmp_path / "concrete.txt").stat().st_mode) == 0o644


def test_write_outputs_replaces_nothing_when_one_file_cannot_be_written(tmp_path):
    (tmp_path / "wishlist.ics").write_bytes(b"old ics")
    (tmp_path / "wishlist.json").write_bytes(b"old json")

    with pytest.raises(UnicodeEncodeError):  # a lone surrogate cannot be written as UTF-8
        write_outputs(tmp_path, {"wishlist.ics": "new ics", "wishlist.json": "\ud800"})

    assert (tmp_path / "wishlist.ics").read_bytes() == b"old ics"
    assert (tmp_path / "wishlist.json").read_bytes() == b"old json"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["wishlist.ics", "wishlist.json"]


def test_write_outputs_leaves_no_temp_file_when_a_replace_fails(tmp_path):
    (tmp_path / "blocked").mkdir()  # a file cannot take a directory's place
    with pytest.raises(OSError):
        write_outputs(tmp_path, {"blocked": "x"})
    assert [path.name for path in tmp_path.iterdir()] == ["blocked"]


def test_render_meta_is_stable():
    text = render_meta(
        '[\n  "caf\u00e9"\n]\n', 3, datetime(2026, 12, 3, 17, 30, 6, 333253, tzinfo=UTC)
    )

    assert text == (
        "{\n"
        '  "generated_at": "2026-12-03T17:30:06Z",\n'
        '  "count": 3,\n'
        '  "sha256": "386213c217e7fc7028039d4709e6cdd112358899183def240e939631da92f231"\n'
        "}\n"
    )


def test_render_meta_converts_an_aware_datetime_of_another_zone_to_utc():
    # 2026-10-20 05:00 in Los Angeles (PDT, UTC-7) is 12:00 UTC. main always passes an aware time;
    # a naive one is read as the machine's local time, so its result would depend on the machine.
    text = render_meta("[]\n", 0, datetime(2026, 10, 20, 5, 0, tzinfo=ZoneInfo("America/Los_Angeles")))

    assert json.loads(text)["generated_at"] == "2026-10-20T12:00:00Z"
