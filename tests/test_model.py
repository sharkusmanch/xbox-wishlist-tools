"""Tests for the shared value types: instant parsing and unlock times."""

import dataclasses
from datetime import UTC, datetime, timedelta, timezone

import pytest

from xbox_wishlist.model import Unlock, parse_instant

PACIFIC_STANDARD = timezone(timedelta(hours=-8))

# --- parse_instant ------------------------------------------------------------


def test_parse_instant():
    assert parse_instant("2027-02-18T16:00:00.0000000Z") == datetime(2027, 2, 18, 16, tzinfo=UTC)
    assert parse_instant("2027-02-23T16:00:00Z") == datetime(2027, 2, 23, 16, tzinfo=UTC)
    # The store's "no date" sentinel, any far-future year, a missing value and junk: no date.
    assert parse_instant("9998-12-30T00:00:00.0000000Z") is None
    assert parse_instant("2700-01-01T00:00:00Z") is None
    assert parse_instant(None) is None
    assert parse_instant("") is None
    assert parse_instant("garbage") is None


def test_parse_instant_is_utc_aware():
    for text in ("2027-02-18T16:00:00Z", "2027-02-18T08:00:00-08:00"):
        assert parse_instant(text).tzinfo is UTC


@pytest.mark.parametrize(
    ("text", "microsecond"),
    [
        ("2027-02-18T16:00:00Z", 0),
        ("2027-02-18T16:00:00.0000000Z", 0),
        ("2027-02-18T16:00:00.5Z", 500000),
        ("2027-02-18T16:00:00.25Z", 250000),
        ("2027-02-18T16:00:00.123456Z", 123456),
        # .NET writes up to seven digits; the seventh is past what datetime holds and is dropped.
        ("2027-02-18T16:00:00.1234567Z", 123456),
    ],
)
def test_parse_instant_fraction_lengths(text, microsecond):
    assert parse_instant(text) == datetime(2027, 2, 18, 16, 0, 0, microsecond, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    ["2027-02-18T16:00:00+00:00", "2027-02-18T08:00:00-08:00", "2027-02-18T21:30:00+05:30"],
)
def test_parse_instant_converts_offsets_to_utc(text):
    assert parse_instant(text) == datetime(2027, 2, 18, 16, tzinfo=UTC)


def test_parse_instant_ignores_surrounding_whitespace():
    assert parse_instant(" 2027-02-23T16:00:00Z\n") == datetime(2027, 2, 23, 16, tzinfo=UTC)


@pytest.mark.parametrize(
    "text",
    [
        "2027-02-18T16:00:00",  # no zone designator: which instant it names is a guess
        "2027-02-18",  # a bare date
        "2027-02-18T16:00Z",  # no seconds
        "2027-02-18T16:00:00.Z",  # a point with no digits after it
        "2027-13-01T00:00:00Z",  # month 13
        "2027-02-30T00:00:00Z",  # no 30th of February
        "2027-02-18T24:00:00Z",  # hour 24
        "2027-02-18T23:59:60Z",  # leap second
        "2027-02-18T16:00:00+24:00",  # offset beyond a day
        "2027-02-18T16:00:00+05:75",  # minutes of an offset past 59
        "\u0662\u0660\u0662\u0667-02-18T16:00:00Z",  # Arabic-Indic digits, which int() accepts
        "2027-02-18T\uff11\uff16:00:00Z",  # fullwidth digits
    ],
)
def test_parse_instant_rejects_malformed_values(text):
    assert parse_instant(text) is None


@pytest.mark.parametrize("value", [0, 1_800_000_000, 1.5, True, [], {}, ["2027-02-18T16:00:00Z"]])
def test_parse_instant_rejects_values_that_are_not_text(value):
    # Raw JSON can hold anything; "no date" is the answer, not an exception.
    assert parse_instant(value) is None


def test_parse_instant_sentinel_year_boundary():
    assert parse_instant("2699-12-31T23:59:59Z") == datetime(2699, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert parse_instant("2700-01-01T00:00:00Z") is None
    # The year is judged on the UTC instant, so an offset can carry a value over the line.
    assert parse_instant("2699-12-31T23:00:00-05:00") is None
    # And an offset can push an instant past what datetime can hold; that is still "no date".
    assert parse_instant("9999-12-31T23:59:59-05:00") is None


def test_parse_instant_years_before_1900_are_placeholders():
    # .NET's DateTime.MinValue and the earliest date SQL Server holds, both written where a service
    # means "always" or "no date". Nothing the store sells unlocks before 1900.
    assert parse_instant("0001-01-01T00:00:00.0000000Z") is None
    assert parse_instant("1753-01-01T00:00:00.0000000Z") is None
    assert parse_instant("1899-12-31T23:59:59Z") is None
    assert parse_instant("1900-01-01T00:00:00Z") == datetime(1900, 1, 1, tzinfo=UTC)
    # The year is judged on the UTC instant, as for the far-future placeholder.
    assert parse_instant("1900-01-01T00:30:00+01:00") is None


# --- Unlock -------------------------------------------------------------------


def test_unlock_date_only_and_iso():
    date_only = Unlock(datetime(2027, 2, 23, tzinfo=UTC))
    assert date_only.date_only is True
    assert date_only.iso() == "2027-02-23"

    timed = Unlock(datetime(2027, 2, 18, 16, tzinfo=UTC))
    assert timed.date_only is False
    assert timed.iso() == "2027-02-18T16:00Z"


@pytest.mark.parametrize(
    ("instant", "date_only"),
    [
        (datetime(2027, 2, 23, 0, 0, 0, tzinfo=UTC), True),
        (datetime(2027, 2, 23, 0, 1, tzinfo=UTC), False),
        (datetime(2027, 2, 23, 0, 0, 1, tzinfo=UTC), False),
        (datetime(2027, 2, 23, 0, 0, 0, 1, tzinfo=UTC), False),
        (datetime(2027, 2, 23, 5, tzinfo=UTC), False),
    ],
)
def test_unlock_date_only_means_exactly_midnight_utc(instant, date_only):
    assert Unlock(instant).date_only is date_only


def test_unlock_is_kept_in_utc():
    # Midnight on the 23rd in Pacific is 08:00 UTC: a time of day, not a date-only value.
    local_midnight = Unlock(datetime(2027, 2, 23, tzinfo=PACIFIC_STANDARD))
    assert local_midnight.instant == datetime(2027, 2, 23, 8, tzinfo=UTC)
    assert local_midnight.instant.tzinfo is UTC
    assert local_midnight.date_only is False
    assert local_midnight.iso() == "2027-02-23T08:00Z"

    # While 4 pm on the 22nd in Pacific is midnight UTC on the 23rd: date-only.
    evening = Unlock(datetime(2027, 2, 22, 16, tzinfo=PACIFIC_STANDARD))
    assert evening.date_only is True
    assert evening.iso() == "2027-02-23"


def test_unlock_requires_a_timezone():
    with pytest.raises(ValueError):
        Unlock(datetime(2027, 2, 23, 16))


def test_unlock_iso_is_to_the_minute():
    assert Unlock(datetime(2027, 2, 18, 16, 0, 59, tzinfo=UTC)).iso() == "2027-02-18T16:00Z"
    assert Unlock(datetime(2027, 12, 3, 5, 7, tzinfo=UTC)).iso() == "2027-12-03T05:07Z"


def test_unlock_is_immutable_and_equal_by_instant():
    first = Unlock(datetime(2027, 2, 18, 16, tzinfo=UTC))
    same_instant = Unlock(datetime(2027, 2, 18, 8, tzinfo=PACIFIC_STANDARD))

    assert first == same_instant
    assert len({first, same_instant}) == 1  # usable in a set, to drop duplicate unlocks
    assert first != Unlock(datetime(2027, 2, 23, 16, tzinfo=UTC))
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.instant = datetime(2028, 1, 1, tzinfo=UTC)
