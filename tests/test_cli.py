"""Tests for the command line: its options, its exit codes, and what it writes or leaves alone.

Everything here is invented: "Example Quest" titles, ``9TEST...`` product IDs, made-up Game Pass tier
names and one made-up wishlist ID. The times in the expected strings are worked out by hand from the
zone rules, not by running the code under test.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.factories import (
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
from xwc import main

SCRIPT = Path(__file__).resolve().parent.parent / "xwc.py"
NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)

OUTPUT_FILES = (
    "wishlist.json",
    "successful.txt",
    "concrete.txt",
    "wishlist.ics",
    "wishlist.meta.json",
)

QUEST = "9TESTBASE001"  # a game that is not out yet, with two editions
PREMIUM = "9TESTPREM001"  # its Premium edition, which unlocks five days ahead of the launch
STANDARD = "9TESTSTD0001"  # its Standard edition, which unlocks with the launch
RACER = "9TESTLIVE001"  # a game that is already out
SEQUEL = "9TESTUNAN001"  # a game with no date at all
PACK = "9TESTADDON01"  # an add-on that is on pre-order
GONE = "9TESTGONE001"  # a product the catalog does not return
BROKEN = "9TESTBRKN001"  # a game the catalog can no longer be read for
TIER = "9TESTPASS001"  # a Game Pass tier

PREMIUM_UNLOCKS = "2027-02-18T16:00:00.0000000Z"  # Thu 18 Feb 2027, 8:00 AM PST
STANDARD_UNLOCKS = "2027-02-23T16:00:00.0000000Z"  # Tue 23 Feb 2027, 8:00 AM PST
PACK_UNLOCKS = "2027-03-01T08:00:00.0000000Z"
RACER_SINCE = "2025-05-01T04:00:00.0000000Z"
GONE_UNLOCKS = "2027-01-15T05:00:00.0000000Z"

WISHLIST_URL = (
    f"https://emerald.xboxservices.com/xboxcomfd/wishlist/{TEST_LIST_ID}?locale=en-US&details=true"
)
GAME_PASS_URL = f"https://emerald.xboxservices.com/xboxcomfd/products/{QUEST}?locale=en-US"
CATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products?bigIds="

NOT_PUBLIC = (
    "could not read the wishlist (HTTP {status}): "
    "check it is set to Public and that the ID comes from the Share link"
)


@pytest.fixture(autouse=True)
def no_ambient_wishlist(monkeypatch):
    # The environment variable is the CLI's fallback: one set on the machine running the tests
    # must not decide what they read.
    monkeypatch.delenv("XBOX_WISHLIST", raising=False)


# --- the invented store -----------------------------------------------------------


def edition(pid, title, unlocks):
    """An edition bundle of ``QUEST``, on pre-order until ``unlocks``."""
    return dcat_product(
        pid,
        title,
        related=[(QUEST, "Parent")],
        skus=[
            sku(
                "0017",
                preorder=True,
                bundled=[(QUEST, True)],
                availabilities=[availability(preorder_date=unlocks)],
            )
        ],
    )


def on_sale(pid, title, since):
    """A game that has been on sale since ``since``."""
    return dcat_product(
        pid, title, orig=since, skus=[sku(availabilities=[availability(orig=since)])]
    )


def preordered(pid, title, unlocks):
    """A game, not a bundle, on pre-order until ``unlocks``."""
    return dcat_product(
        pid,
        title,
        skus=[sku("0017", preorder=True, availabilities=[availability(preorder_date=unlocks)])],
    )


def make_client(listed, *products, emerald_products=None, wishlist_id=TEST_LIST_ID, cls=FakeClient):
    """The three services, with a wishlist of the ``listed`` summaries, a catalog holding
    ``products`` and Game Pass answers from ``emerald_products``."""
    entries = [
        (entry["productId"], "0010", f"2026-10-{day:02d}T12:00:00.0000000Z")
        for day, entry in enumerate(listed, start=1)
    ]
    return cls(
        wishlists={wishlist_id: wishlist_payload(entries, listed)},
        catalog={product["ProductId"]: product for product in products},
        emerald_products=emerald_products,
    )


def store(*, listed_extra=(), cls=FakeClient):
    """A wishlist of four products, and the store that describes them.

    The Premium edition of a game that is not out (concrete, and the game joins Game Pass at its
    launch), a game that is out (released), a game with no date (unannounced) and a pre-ordered
    add-on (concrete, but not a game).
    """
    return make_client(
        [
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
            summary(RACER, "Example Racer", release_date=RACER_SINCE),
            summary(SEQUEL, "Example Sequel"),
            summary(PACK, "Example Quest Season Pass", kind="Durable", release_date=PACK_UNLOCKS),
            *listed_extra,
        ],
        dcat_product(QUEST, "Example Quest", related=[(PREMIUM, "Bundle"), (STANDARD, "Bundle")]),
        edition(PREMIUM, "Example Quest Premium Edition", PREMIUM_UNLOCKS),
        edition(STANDARD, "Example Quest Standard Edition", STANDARD_UNLOCKS),
        on_sale(RACER, "Example Racer", RACER_SINCE),
        dcat_product(SEQUEL, "Example Sequel"),
        dcat_product(
            PACK,
            "Example Quest Season Pass",
            kind="Durable",
            skus=[
                sku(
                    "0017", preorder=True, availabilities=[availability(preorder_date=PACK_UNLOCKS)]
                )
            ],
        ),
        dcat_product(TIER, "Example Pass Ultimate", kind="PASS"),
        emerald_products={
            QUEST: emerald_product(QUEST, {TIER: (STANDARD_UNLOCKS, None)}),
            SEQUEL: emerald_product(SEQUEL, {}),  # known to Game Pass, on no tier
        },
        cls=cls,
    )


class CatalogDown(FakeClient):
    """A fake whose Display Catalog answers every request with a 503."""

    def get_json(self, url, *, emerald=False):
        if url.startswith(CATALOG_URL):
            message = "HTTP 503 from displaycatalog.mp.microsoft.com (gave up after 3 attempts)"
            raise FetchError(message, status=503, url=url)
        return super().get_json(url, emerald=emerald)


# --- running it and looking at what it left ---------------------------------------


def run(client, out, *args, wishlist=TEST_LIST_ID):
    """``main`` against ``client``, writing into ``out``; the exit status."""
    return main(["--wishlist", wishlist, "--output-dir", str(out), *args], client=client, now=NOW)


def seed_outputs(out: Path) -> dict[str, bytes]:
    """The five data files as an earlier run left them, with contents that no run would write."""
    out.mkdir(parents=True, exist_ok=True)
    before = {name: f"left by an earlier run: {name}\r\n".encode() for name in OUTPUT_FILES}
    for name, data in before.items():
        (out / name).write_bytes(data)
    return before


def contents(out: Path) -> dict[str, bytes]:
    """Every file in ``out`` (hidden ones included, so a stray temporary shows) and its bytes."""
    return {path.name: path.read_bytes() for path in out.iterdir()}


def run_failing(client, tmp_path, capsys, *args):
    """Run against a directory that already holds outputs and expect a failed run.

    A failed run exits 1, prints nothing on stdout, leaves the outputs as they were (byte for byte,
    and no temporary file beside them, except that ``status.json`` may appear or change) and names
    neither the wishlist ID nor a URL. Gives back what it printed on stderr.
    """
    out = tmp_path / "out"
    before = seed_outputs(out)

    status = run(client, out, *args)

    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    after = contents(out)
    after.pop("status.json", None)
    assert after == before
    assert TEST_LIST_ID not in captured.err
    assert "://" not in captured.err
    return captured.err


def status_of(out: Path) -> dict:
    return json.loads((out / "status.json").read_text(encoding="utf-8"))


def calendar_of(out: Path) -> dict[str, dict[str, str]]:
    """Each event of ``out/wishlist.ics`` by product ID, as ``{property name: raw value}``.

    Parameters stay part of the name (``DTSTART;VALUE=DATE``). Folding is undone.
    """
    ics = (out / "wishlist.ics").read_bytes().decode("utf-8")
    assert ics.endswith("\r\n")
    found: dict[str, dict[str, str]] = {}
    event: dict[str, str] | None = None
    for line in ics.removesuffix("\r\n").replace("\r\n ", "").split("\r\n"):
        if line == "BEGIN:VEVENT":
            event = {}
        elif line == "END:VEVENT":
            found[event["UID"].removesuffix("@xbox-wishlist-tools")] = event
            event = None
        elif event is not None:
            name, _, value = line.partition(":")
            event[name] = value
    return found


def description_of(event: dict[str, str]) -> list[str]:
    r"""An event's DESCRIPTION, one entry per line: ``\n`` is a line break, ``\,`` a comma."""
    text = re.sub(
        r"\\(.)", lambda match: "\n" if match[1] in "nN" else match[1], event["DESCRIPTION"]
    )
    return text.split("\n")


# --- a run that works -------------------------------------------------------------


def test_success_writes_five_data_files_and_the_status(tmp_path, capsys):
    out = tmp_path / "out"

    status = run(store(), out)

    captured = capsys.readouterr()
    assert status == 0
    assert sorted(contents(out)) == sorted([*OUTPUT_FILES, "status.json"])  # and no temporary
    assert captured.out == f"4 items: 2 concrete, 1 released, 0 estimated, 1 unannounced -> {out}\n"
    assert captured.err == ""  # a clean run is a quiet one
    assert TEST_LIST_ID not in captured.out

    # One event for each game that has a date: the Premium edition and the released game. The
    # unannounced game has none, and the add-on is left off unless asked for.
    assert set(calendar_of(out)) == {PREMIUM, RACER}

    assert (out / "concrete.txt").read_text(encoding="utf-8") == (
        "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
        "Example Quest Season Pass\t\t2027-03-01T08:00Z\n"
    )
    assert (out / "successful.txt").read_text(encoding="utf-8") == (
        "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
        "Example Quest Season Pass\t\t2027-03-01T08:00Z\n"
        "Example Racer\t\t2025-05-01T04:00Z\n"
    )
    records = json.loads((out / "wishlist.json").read_text(encoding="utf-8"))
    assert [(record["productId"], record["kind"]) for record in records] == [
        (PACK, "concrete"),
        (RACER, "released"),
        (PREMIUM, "concrete"),
        (SEQUEL, "unannounced"),
    ]


def test_meta_describes_the_json_it_sits_beside(tmp_path):
    out = tmp_path / "out"

    assert run(store(), out) == 0

    raw = (out / "wishlist.json").read_bytes()
    meta = json.loads((out / "wishlist.meta.json").read_text(encoding="utf-8"))
    assert meta["sha256"] == hashlib.sha256(raw).hexdigest()
    assert meta["count"] == len(json.loads(raw))
    assert meta["generated_at"] == "2026-10-20T12:00:00Z"


def test_meta_is_the_last_data_file_moved_into_place(tmp_path, monkeypatch):
    out = tmp_path / "out"
    moved = []
    real_replace = os.replace

    def recording_replace(source, destination):
        moved.append(Path(destination).name)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", recording_replace)

    assert run(store(), out) == 0

    assert len(moved) == 6
    assert sorted(moved[:4]) == sorted(set(OUTPUT_FILES) - {"wishlist.meta.json"})
    assert moved[4] == "wishlist.meta.json"
    assert moved[5] == "status.json"


def test_wishlist_json_is_still_a_bare_list(tmp_path):
    out = tmp_path / "out"

    assert run(store(), out) == 0

    assert isinstance(json.loads((out / "wishlist.json").read_text(encoding="utf-8")), list)


def test_success_replaces_the_previous_outputs(tmp_path):
    out = tmp_path / "out"
    before = seed_outputs(out)

    assert run(store(), out) == 0

    after = contents(out)
    assert sorted(after) == sorted([*OUTPUT_FILES, "status.json"])
    assert all(after[name] != before[name] for name in OUTPUT_FILES)


def test_calendar_is_crlf_and_stamped_with_the_run_time(tmp_path):
    out = tmp_path / "out"

    assert run(store(), out) == 0

    raw = (out / "wishlist.ics").read_bytes()
    assert raw.startswith(b"BEGIN:VCALENDAR\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b"")  # no bare line feed
    assert calendar_of(out)[PREMIUM]["DTSTAMP"] == "20261020T120000Z"


def test_event_is_at_the_unlock_in_utc_with_the_text_in_the_display_zone(tmp_path):
    out = tmp_path / "out"

    assert run(store(), out, "--timezone", "America/Los_Angeles") == 0

    premium = calendar_of(out)[PREMIUM]
    assert premium["DTSTART"] == "20270218T160000Z"  # the unlock, whatever the display zone
    assert premium["DTEND"] == "20270218T170000Z"
    assert premium["SUMMARY"] == "Example Quest Premium Edition (Game Pass)"
    assert premium["URL"] == "https://www.xbox.com/en-US/games/store/x/9TESTPREM001"
    lines = description_of(premium)
    assert "Unlocks: Thu 18 Feb 2027, 8:00 AM PST" in lines
    assert "Standard launch: Tue 23 Feb 2027, 8:00 AM PST" in lines
    assert "Game Pass — Example Pass Ultimate: Tue 23 Feb 2027, 8:00 AM PST" in lines


def test_display_zone_defaults_to_utc(tmp_path):
    out = tmp_path / "out"

    assert run(store(), out) == 0

    premium = calendar_of(out)[PREMIUM]
    assert premium["DTSTART"] == "20270218T160000Z"
    assert "Unlocks: Thu 18 Feb 2027, 4:00 PM UTC" in description_of(premium)


def test_addons_are_on_the_calendar_only_when_asked_for(tmp_path):
    plain, with_addons = tmp_path / "plain", tmp_path / "with-addons"

    assert run(store(), plain) == 0
    assert run(store(), with_addons, "--include-addons") == 0

    assert set(calendar_of(plain)) == {PREMIUM, RACER}
    assert set(calendar_of(with_addons)) == {PACK, PREMIUM, RACER}
    # The text lists have the add-on either way.
    assert "Example Quest Season Pass" in (plain / "concrete.txt").read_text(encoding="utf-8")


def test_market_and_locale_reach_the_requests_and_the_store_link(tmp_path):
    out = tmp_path / "out"
    client = store()

    assert run(client, out, "--market", "GB", "--locale", "en-GB") == 0

    urls = [url for url, _ in client.calls]
    assert urls[0].endswith("?locale=en-GB&details=true")
    catalog_urls = [url for url in urls if "/v7.0/" in url]
    assert catalog_urls
    assert all(url.endswith("&market=GB&languages=en-GB") for url in catalog_urls)
    assert any("/xboxcomfd/products/" in url and url.endswith("?locale=en-GB") for url in urls)
    assert (
        calendar_of(out)[PREMIUM]["URL"] == "https://www.xbox.com/en-GB/games/store/x/9TESTPREM001"
    )


def test_output_dir_is_created(tmp_path):
    out = tmp_path / "deeper" / "still" / "out"

    assert run(store(), out) == 0

    assert sorted(contents(out)) == sorted([*OUTPUT_FILES, "status.json"])


def test_output_dir_defaults_to_output_in_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert main(["--wishlist", TEST_LIST_ID], client=store(), now=NOW) == 0

    assert sorted(contents(tmp_path / "output")) == sorted([*OUTPUT_FILES, "status.json"])


def test_the_current_time_is_used_when_none_is_given(tmp_path, capsys):
    # Dates are set against the real clock (a month ahead, a month back), so the test holds whatever
    # day it runs on.
    clock = datetime.now(UTC)
    ahead = (clock + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    back = (clock - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    client = make_client(
        [
            summary(QUEST, "Example Quest", release_date=ahead),
            summary(RACER, "Example Racer", release_date=back),
        ],
        preordered(QUEST, "Example Quest", ahead),
        on_sale(RACER, "Example Racer", back),
        emerald_products={QUEST: emerald_product(QUEST, {})},
    )

    status = main(["--wishlist", TEST_LIST_ID, "--output-dir", str(tmp_path)], client=client)

    assert status == 0
    assert capsys.readouterr().out.startswith("2 items: 1 concrete, 1 released, 0 estimated")
    stamp = datetime.strptime(calendar_of(tmp_path)[QUEST]["DTSTAMP"], "%Y%m%dT%H%M%SZ")
    assert abs(datetime.now(UTC) - stamp.replace(tzinfo=UTC)) < timedelta(minutes=5)


# --- a run that cannot finish -----------------------------------------------------


def test_private_wishlist_exit1_outputs_untouched(tmp_path, capsys):
    # A list that is not Public (or an ID that is wrong) is a 401 from the service.
    err = run_failing(FakeClient(), tmp_path, capsys)

    assert err == NOT_PUBLIC.format(status=401) + "\n"
    assert "Public" in err
    assert "Share" in err


def test_unknown_wishlist_id_exit1_with_the_service_failing_hint(tmp_path, capsys):
    # A well-formed ID that names no list is answered with a 500 (a malformed one is a 401), after
    # the client has retried it: so a mistyped ID gets the same advice, with the other cause named.
    failure = FetchError(
        "HTTP 500 from emerald.xboxservices.com (gave up after 3 attempts)",
        status=500,
        url=WISHLIST_URL,
    )

    err = run_failing(FakeClient(wishlists={TEST_LIST_ID: failure}), tmp_path, capsys)

    assert err == NOT_PUBLIC.format(status=500) + " (or Microsoft's service is failing)\n"


@pytest.mark.parametrize("status", [403, 404])
def test_other_unreadable_answers_get_the_same_hint(status, tmp_path, capsys):
    failed = NotFound if status == 404 else FetchError
    failure = failed(
        f"HTTP {status} from emerald.xboxservices.com", status=status, url=WISHLIST_URL
    )

    err = run_failing(FakeClient(wishlists={TEST_LIST_ID: failure}), tmp_path, capsys)

    assert err == NOT_PUBLIC.format(status=status) + "\n"


@pytest.mark.parametrize(
    "failure",
    [
        FetchError(
            "HTTP 503 from emerald.xboxservices.com (gave up after 3 attempts)",
            status=503,
            url=WISHLIST_URL,
        ),
        FetchError(
            "network error talking to emerald.xboxservices.com: timed out "
            "(gave up after 3 attempts)",
            url=WISHLIST_URL,
        ),
        FetchError("invalid JSON from emerald.xboxservices.com", url=WISHLIST_URL),
    ],
    ids=["503", "network", "not-json"],
)
def test_wishlist_failures_that_say_nothing_about_visibility_get_no_hint(failure, tmp_path, capsys):
    err = run_failing(FakeClient(wishlists={TEST_LIST_ID: failure}), tmp_path, capsys)

    assert err == str(failure) + "\n"
    assert "Public" not in err


def test_catalog_failure_exit1_with_its_message(tmp_path, capsys):
    err = run_failing(store(cls=CatalogDown), tmp_path, capsys)

    assert err == "HTTP 503 from displaycatalog.mp.microsoft.com (gave up after 3 attempts)\n"


def test_a_game_pass_500_is_not_taken_for_a_bad_wishlist(tmp_path, capsys):
    # Only the wishlist read says anything about the list being Public: a 500 from another request
    # is just a failed request.
    failure = FetchError(
        "HTTP 500 from emerald.xboxservices.com (gave up after 3 attempts)",
        status=500,
        url=GAME_PASS_URL,
    )
    client = store()
    client.emerald_products[QUEST] = failure

    err = run_failing(client, tmp_path, capsys)

    assert err == str(failure) + "\n"
    assert "Public" not in err


def test_wishlist_of_the_wrong_shape_exit1(tmp_path, capsys):
    client = FakeClient(wishlists={TEST_LIST_ID: {"wishlists": []}})

    err = run_failing(client, tmp_path, capsys)

    assert err == "the wishlist response has no 'wishlists' entry\n"


def test_empty_wishlist_exit1(tmp_path, capsys):
    err = run_failing(make_client([]), tmp_path, capsys)

    assert err == "the wishlist has no products\n"


def test_catalog_with_none_of_the_wishlist_exit1(tmp_path, capsys):
    # The catalog answers, but with none of the products on the list: rather than describe every
    # one from the wishlist alone, the run fails and the last good outputs stay.
    client = make_client(
        [
            summary(PREMIUM, "Example Quest Premium Edition", release_date=PREMIUM_UNLOCKS),
            summary(RACER, "Example Racer", release_date=RACER_SINCE),
        ]
    )

    err = run_failing(client, tmp_path, capsys)

    assert err == (
        "the catalog returned none of the products on the wishlist (2 asked for); "
        "is it failing, or has its format changed?\n"
    )


def test_cross_check_failure_exit1(tmp_path, capsys):
    # The wishlist says the store sells this game with a release date; the catalog shows no date and
    # nothing to buy, as if its format had changed.
    client = make_client(
        [summary(BROKEN, "Example Unreadable Quest", release_date=PREMIUM_UNLOCKS)],
        dcat_product(
            BROKEN,
            "Example Unreadable Quest",
            orig=None,
            skus=[sku("0017", preorder=True, availabilities=[availability(("Details",))])],
        ),
    )

    err = run_failing(client, tmp_path, capsys)

    assert BROKEN in err
    assert "catalog" in err
    assert "Example" not in err  # product IDs only


@pytest.mark.parametrize("dated", [True, False], ids=["in-the-calendar", "in-the-json-only"])
def test_text_that_cannot_be_written_exit1_outputs_untouched(dated, tmp_path, capsys):
    # A lone surrogate in a title is fine in the JSON the store sends but cannot be encoded as
    # UTF-8, so no file can hold it. A dated game's title meets that limit while the calendar is
    # being built; an undated game's, only when the first file is written.
    title = "Example \ud800 Quest"
    client = make_client(
        [summary(RACER, title, release_date=RACER_SINCE if dated else None)],
        on_sale(RACER, title, RACER_SINCE) if dated else dcat_product(RACER, title),
        emerald_products={RACER: emerald_product(RACER, {})},
    )

    err = run_failing(client, tmp_path, capsys)

    assert err.startswith("could not write the outputs: ")


def test_unwritable_output_dir_exit1(tmp_path, capsys):
    blocker = tmp_path / "not-a-directory"
    blocker.write_bytes(b"a file where the output directory should be")

    status = run(store(), blocker)

    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    assert captured.err.startswith("could not write the outputs: ")
    assert TEST_LIST_ID not in captured.err
    assert blocker.read_bytes() == b"a file where the output directory should be"


# --- the run status ---------------------------------------------------------------


def test_success_writes_an_ok_status_last(tmp_path, monkeypatch):
    out = tmp_path / "out"
    moved = []
    real_replace = os.replace

    def recording_replace(source, destination):
        moved.append(Path(destination).name)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", recording_replace)

    assert run(store(), out) == 0

    assert moved[-1] == "status.json"
    assert status_of(out) == {
        "outcome": "ok",
        "error": None,
        "attempt_at": "2026-10-20T12:00:00Z",
        "generation": "2026-10-20T12:00:00Z",
    }
    meta = json.loads((out / "wishlist.meta.json").read_text(encoding="utf-8"))
    assert status_of(out)["generation"] == meta["generated_at"]
    assert sorted(contents(out)) == sorted([*OUTPUT_FILES, "status.json"])


def _store_unreadable():
    return store(cls=CatalogDown)


def _wishlist_unreadable():
    return FakeClient(wishlists={TEST_LIST_ID: {"wishlists": []}})


def _cross_check_failure():
    return make_client(
        [summary(BROKEN, "Example Unreadable Quest", release_date=PREMIUM_UNLOCKS)],
        dcat_product(
            BROKEN,
            "Example Unreadable Quest",
            orig=None,
            skus=[sku("0017", preorder=True, availabilities=[availability(("Details",))])],
        ),
    )


@pytest.mark.parametrize(
    ("make", "error"),
    [
        (_store_unreadable, "FetchError"),
        (_wishlist_unreadable, "WishlistFormatError"),
        (lambda: make_client([]), "EmptyWishlistError"),
        (_cross_check_failure, "CrossCheckError"),
    ],
    ids=["store", "wishlist", "empty", "cross-check"],
)
def test_each_failure_writes_a_failed_status_and_keeps_the_feed(make, error, tmp_path, capsys):
    out = tmp_path / "out"
    before = seed_outputs(out)
    (out / "wishlist.meta.json").write_text(
        '{"generated_at": "2026-10-20T11:45:00Z", "count": 1, "sha256": "x"}\n', encoding="utf-8"
    )
    before["wishlist.meta.json"] = (out / "wishlist.meta.json").read_bytes()

    assert run(make(), out) == 1

    capsys.readouterr()
    after = contents(out)
    assert after.pop("status.json")
    assert after == before
    assert status_of(out) == {
        "outcome": "failed",
        "error": error,
        "attempt_at": "2026-10-20T12:00:00Z",
        "generation": "2026-10-20T11:45:00Z",
    }


@pytest.mark.parametrize("meta", [None, b"not json", b"[1]", b'{"count": 1}'], ids=["absent", "bad", "list", "no-key"])
def test_failure_with_no_usable_previous_feed_has_a_null_generation(meta, tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    if meta is not None:
        (out / "wishlist.meta.json").write_bytes(meta)

    assert run(FakeClient(), out) == 1

    assert "Public" in capsys.readouterr().err  # the message is the usual one
    assert status_of(out)["generation"] is None
    assert status_of(out)["outcome"] == "failed"


def test_a_failure_to_write_the_data_is_a_failed_run(tmp_path, capsys):
    title = "Example \ud800 Quest"
    client = make_client(
        [summary(RACER, title)], dcat_product(RACER, title),
        emerald_products={RACER: emerald_product(RACER, {})},
    )
    out = tmp_path / "out"

    assert run(client, out) == 1

    assert capsys.readouterr().err.startswith("could not write the outputs: ")
    assert status_of(out)["error"] == "UnicodeEncodeError"
    assert sorted(contents(out)) == ["status.json"]


def test_status_never_names_the_wishlist_or_a_url(tmp_path, capsys):
    out = tmp_path / "out"
    failure = FetchError("HTTP 401 from emerald.xboxservices.com", status=401, url=WISHLIST_URL)

    assert run(FakeClient(wishlists={TEST_LIST_ID: failure}), out) == 1

    text = (out / "status.json").read_text(encoding="utf-8")
    assert TEST_LIST_ID not in text
    assert "http" not in text.lower()
    assert "xboxservices" not in text


def test_a_status_that_cannot_be_written_changes_nothing_else(tmp_path, capsys, monkeypatch):
    import xwc

    real = xwc.write_outputs

    def refusing(directory, files):
        if "status.json" in files:
            raise OSError("disk full")
        real(directory, files)

    monkeypatch.setattr(xwc, "write_outputs", refusing)
    out = tmp_path / "out"

    assert run(store(), out) == 0
    ok = capsys.readouterr()
    assert ok.out.startswith("4 items")
    assert ok.err.splitlines() == ["could not write the status file: disk full"]

    assert run(FakeClient(), out) == 1
    failed = capsys.readouterr()
    assert failed.err.splitlines()[0].startswith("could not read the wishlist")
    assert len(failed.err.splitlines()) == 2
    assert failed.err.splitlines()[1] == "could not write the status file: disk full"


def test_usage_errors_write_nothing(tmp_path):
    out = tmp_path / "out"
    before = seed_outputs(out)

    for args, wishlist in [(("--timezone", "Mars/Olympus"), TEST_LIST_ID), ((), "not an id")]:
        with pytest.raises(SystemExit) as stopped:
            run(store(), out, *args, wishlist=wishlist)
        assert stopped.value.code == 2

    assert contents(out) == before
    missing = tmp_path / "never"
    with pytest.raises(SystemExit):
        main(["--output-dir", str(missing), "--bogus"], client=store(), now=NOW)
    assert not missing.exists()


# --- warnings ---------------------------------------------------------------------


def test_a_data_gap_is_one_warning_line_and_the_run_still_succeeds(tmp_path, capsys):
    # The catalog does not return one product: it is described from the wishlist alone, and the
    # pipeline says so once. The CLI adds no line of its own about it.
    out = tmp_path / "out"
    client = store(
        listed_extra=[summary(GONE, "Example Vanished Quest", release_date=GONE_UNLOCKS)]
    )

    status = run(client, out)

    captured = capsys.readouterr()
    assert status == 0
    [warning] = captured.err.splitlines()
    assert warning.startswith("warning: ")
    assert GONE in warning
    assert "://" not in warning
    assert TEST_LIST_ID not in warning
    assert captured.out.splitlines() == [
        f"5 items: 3 concrete, 1 released, 0 estimated, 1 unannounced -> {out}"
    ]
    records = json.loads((out / "wishlist.json").read_text(encoding="utf-8"))
    [gone] = [record for record in records if record["productId"] == GONE]
    assert (gone["catalogMissing"], gone["unlock"]) == (True, "2027-01-15T05:00Z")


def test_warnings_are_printed_once_however_many_runs_a_process_makes(tmp_path, capsys):
    def gap_client():
        return store(listed_extra=[summary(GONE, "Example Vanished Quest")])

    run(gap_client(), tmp_path / "first")
    capsys.readouterr()
    run(gap_client(), tmp_path / "second")

    assert len(capsys.readouterr().err.splitlines()) == 1


# --- the options ------------------------------------------------------------------


def test_bad_timezone_exit2(tmp_path, capsys):
    client = store()
    out = tmp_path / "out"

    with pytest.raises(SystemExit) as stopped:
        run(client, out, "--timezone", "Mars/Olympus")

    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "Mars/Olympus" in err
    assert "--timezone" in err
    assert client.calls == []  # nothing was asked of the services
    assert not out.exists()


def test_env_fallback_accepts_share_link(monkeypatch, tmp_path):
    # What the Share button gives, query and all, in the environment variable a container sets.
    monkeypatch.setenv(
        "XBOX_WISHLIST",
        f"https://www.xbox.com/en-US/wishlist/{TEST_LIST_ID}?ocid=invented_campaign",
    )
    client = store()

    status = main(["--output-dir", str(tmp_path / "out")], client=client, now=NOW)

    assert status == 0
    assert client.calls[0] == (WISHLIST_URL, True)  # the bare ID, and nothing of the link
    assert not any("ocid" in url or "invented_campaign" in url for url, _ in client.calls)


def test_the_flag_beats_the_environment(monkeypatch, tmp_path):
    other = "FEDCBA9876543210" * 4 + "F"
    monkeypatch.setenv("XBOX_WISHLIST", TEST_LIST_ID)  # not in the fake's wishlists: it would 401
    client = make_client(
        [summary(RACER, "Example Racer", release_date=RACER_SINCE)],
        on_sale(RACER, "Example Racer", RACER_SINCE),
        wishlist_id=other,
    )

    status = run(client, tmp_path / "out", wishlist=other)

    assert status == 0
    assert other in client.calls[0][0]


def test_missing_wishlist_exit2(tmp_path, capsys):
    client = store()

    with pytest.raises(SystemExit) as stopped:
        main(["--output-dir", str(tmp_path / "out")], client=client, now=NOW)

    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "no wishlist ID given" in err
    assert "Share" in err
    assert client.calls == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://www.xbox.com/en-US/wishlist?xr=shellnav", "no wishlist ID in it"),
        ("not an id", "not a wishlist ID"),
        ("", "no wishlist ID given"),
    ],
    ids=["plain-page", "garbage", "empty"],
)
def test_invalid_wishlist_exit2_with_the_id_error(value, expected, tmp_path, capsys):
    client = store()

    with pytest.raises(SystemExit) as stopped:
        run(client, tmp_path / "out", wishlist=value)

    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert expected in err
    assert "Share" in err
    if value:
        assert value not in err  # a rejected value can be a mistyped real ID
    assert client.calls == []


def test_help_does_not_print_the_wishlist_from_the_environment(monkeypatch, capsys):
    monkeypatch.setenv("XBOX_WISHLIST", TEST_LIST_ID)

    with pytest.raises(SystemExit) as stopped:
        main(["--help"], client=store(), now=NOW)

    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert TEST_LIST_ID not in out
    for option in ("--wishlist", "--output-dir", "--market", "--locale", "--timezone"):
        assert option in out
    assert "--include-addons" in out
    assert "XBOX_WISHLIST" in out


# --- the program ------------------------------------------------------------------


def test_script_exits_with_the_status_main_gives(tmp_path):
    # Run as `python xwc.py` from elsewhere, as a container does: the package must be found beside
    # the script, and the exit status must be the one main() chose. No wishlist is given, so
    # nothing is fetched.
    env = {name: value for name, value in os.environ.items() if name != "XBOX_WISHLIST"}

    done = subprocess.run(
        [sys.executable, str(SCRIPT)],
        check=False,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 2
    assert done.stdout == ""
    assert "no wishlist ID given" in done.stderr
    assert list(tmp_path.iterdir()) == []


# --- pinned bytes, and the gaps between the writes ----------------------------------

PINNED_SUCCESSFUL = (
    "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
    "Example Quest Season Pass\t\t2027-03-01T08:00Z\n"
    "Example Racer\t\t2025-05-01T04:00Z\n"
)
PINNED_CONCRETE = (
    "Example Quest Premium Edition\t\t2027-02-18T16:00Z\n"
    "Example Quest Season Pass\t\t2027-03-01T08:00Z\n"
)
# 2025-05-01 04:00Z is 9:00 PM on 30 April in Los Angeles (PDT); 2027-02-18 16:00Z is 8:00 AM PST.
# Lines are folded at 75 octets, a fold being CRLF and a space.
PINNED_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "PRODID:-//xbox-wishlist-tools//EN\r\n"
    "CALSCALE:GREGORIAN\r\n"
    "X-WR-CALNAME:Xbox Wishlist\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:9TESTLIVE001@xbox-wishlist-tools\r\n"
    "DTSTAMP:20261020T120000Z\r\n"
    "DTSTART:20250501T040000Z\r\n"
    "DTEND:20250501T050000Z\r\n"
    "SUMMARY:Example Racer\r\n"
    "DESCRIPTION:https://www.xbox.com/en-US/games/store/x/9TESTLIVE001\\nUnlocks:\r\n"
    "  Wed 30 Apr 2025\\, 9:00 PM PDT\\nPlatforms: Xbox Series X|S\\, PC\r\n"
    "URL:https://www.xbox.com/en-US/games/store/x/9TESTLIVE001\r\n"
    "CATEGORIES:game_release\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:9TESTPREM001@xbox-wishlist-tools\r\n"
    "DTSTAMP:20261020T120000Z\r\n"
    "DTSTART:20270218T160000Z\r\n"
    "DTEND:20270218T170000Z\r\n"
    "SUMMARY:Example Quest Premium Edition (Game Pass)\r\n"
    "DESCRIPTION:https://www.xbox.com/en-US/games/store/x/9TESTPREM001\\nUnlocks:\r\n"
    "  Thu 18 Feb 2027\\, 8:00 AM PST\\nStandard launch: Tue 23 Feb 2027\\, 8:00 AM\r\n"
    "  PST\\nGame Pass — Example Pass Ultimate: Tue 23 Feb 2027\\, 8:00 AM PST\\n\r\n"
    " Platforms: Xbox Series X|S\\, PC\\nPre-order\r\n"
    "URL:https://www.xbox.com/en-US/games/store/x/9TESTPREM001\r\n"
    "CATEGORIES:game_release\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)
RECORD_KEYS = [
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


def test_the_bytes_of_the_text_and_calendar_outputs_and_the_key_order_of_the_json_are_pinned(
    tmp_path,
):
    out = tmp_path / "out"

    assert run(store(), out, "--timezone", "America/Los_Angeles") == 0

    assert (out / "successful.txt").read_bytes() == PINNED_SUCCESSFUL.encode("utf-8")
    assert (out / "concrete.txt").read_bytes() == PINNED_CONCRETE.encode("utf-8")
    assert (out / "wishlist.ics").read_bytes() == PINNED_ICS.encode("utf-8")
    records = json.loads((out / "wishlist.json").read_text(encoding="utf-8"))
    assert all(list(record) == RECORD_KEYS for record in records)
    assert list(records[2]["editions"][0]) == ["productId", "title", "unlock"]
    assert list(records[2]["gamePass"][0]) == ["name", "entry", "exit"]
    assert list(json.loads((out / "wishlist.meta.json").read_text(encoding="utf-8"))) == [
        "generated_at",
        "count",
        "sha256",
    ]
    assert list(status_of(out)) == ["outcome", "error", "attempt_at", "generation"]


def _break_the_status_write(monkeypatch, failure):
    """Make ``write_outputs`` raise ``failure`` for ``status.json`` only; it does the rest."""
    import xwc

    real = xwc.write_outputs

    def refusing(directory, files):
        if "status.json" in files:
            raise failure
        real(directory, files)

    monkeypatch.setattr(xwc, "write_outputs", refusing)


def _an_earlier_ok_run(out):
    """A run an hour before ``NOW``, whose data and ``ok`` status the tests then look at."""
    earlier = NOW - timedelta(hours=1)
    assert main(["--wishlist", TEST_LIST_ID, "--output-dir", str(out)], client=store(), now=earlier) == 0
    return contents(out)


def test_an_unexpected_error_after_the_data_is_written_leaves_the_new_feed_beside_the_old_status(
    tmp_path, monkeypatch
):
    out = tmp_path / "out"
    before = _an_earlier_ok_run(out)
    _break_the_status_write(monkeypatch, RuntimeError("not an OSError"))

    with pytest.raises(RuntimeError):  # uncaught: the process would exit non-zero with a traceback
        run(store(), out)

    after = contents(out)
    assert after["status.json"] == before["status.json"]  # the old status, still "ok" for the old run
    assert status_of(out)["generation"] == "2026-10-20T11:00:00Z"
    assert after["wishlist.meta.json"] != before["wishlist.meta.json"]  # but the data is the new run's
    assert json.loads(after["wishlist.meta.json"])["generated_at"] == "2026-10-20T12:00:00Z"
    assert sorted(after) == sorted([*OUTPUT_FILES, "status.json"])  # and no temporary is left


def test_a_status_that_cannot_be_written_after_the_data_leaves_the_old_status_beside_the_new_data(
    tmp_path, capsys, monkeypatch
):
    out = tmp_path / "out"
    before = _an_earlier_ok_run(out)
    capsys.readouterr()
    _break_the_status_write(monkeypatch, OSError("disk full"))

    assert run(store(), out) == 0  # the run itself succeeded

    after = contents(out)
    assert after["status.json"] == before["status.json"]
    assert json.loads(after["wishlist.meta.json"])["generated_at"] == "2026-10-20T12:00:00Z"
    assert "could not write the status file: disk full" in capsys.readouterr().err


def test_an_unhandled_error_before_the_data_is_written_leaves_the_previous_ok_status(tmp_path):
    class Exploding(FakeClient):
        def get_json(self, url, *, emerald=False):
            raise RuntimeError("not a FetchError")

    out = tmp_path / "out"
    before = _an_earlier_ok_run(out)

    with pytest.raises(RuntimeError):
        run(Exploding(), out)

    assert contents(out) == before  # no failed status was written: the old "ok" still stands
    assert status_of(out)["outcome"] == "ok"


@pytest.mark.parametrize(
    "generated_at", [None, 5, ["2026-10-20T11:45:00Z"], {"at": "x"}, True], ids=["null", "int", "list", "dict", "bool"]
)
def test_a_previous_meta_without_a_string_generated_at_gives_a_null_generation(
    generated_at, tmp_path, capsys
):
    out = tmp_path / "out"
    out.mkdir()
    (out / "wishlist.meta.json").write_text(json.dumps({"generated_at": generated_at}), encoding="utf-8")

    assert run(FakeClient(), out) == 1

    capsys.readouterr()
    assert status_of(out)["generation"] is None
    assert status_of(out)["outcome"] == "failed"
