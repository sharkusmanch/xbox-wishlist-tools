"""Read a public Xbox wishlist and write its release calendar.

    python xwc.py --wishlist <ID or Share link> --output-dir output --timezone America/Los_Angeles

Five data files are written to the output directory: ``wishlist.json``, ``successful.txt``,
``concrete.txt``, ``wishlist.ics`` and ``wishlist.meta.json`` (when the run was, how many products,
and the SHA-256 of ``wishlist.json``; it is moved into place last). A run either replaces all five
or changes none of them.

Every run that got as far as reading its options also writes ``status.json`` (``outcome`` ``ok`` or
``failed``, ``error`` the class name of the failure or null, ``attempt_at``, and ``generation``: the
``generated_at`` of the data left in place, null if none), after the data files. A usage error
writes nothing. It never holds the wishlist ID, a URL or a message.

Exit status: 0 for success; 1 when the wishlist or the store could not be read, or the files could
not be written (the files already there are left as they were); 2 for a usage error.

None of the tool's own messages names the wishlist ID or a URL: the ID is a capability, and what
is printed ends up in job logs.
"""

import argparse
import json
import logging
import os
import sys
import urllib.parse
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from xbox_wishlist.http import Client, FetchError
from xbox_wishlist.model import GameRecord
from xbox_wishlist.pipeline import CrossCheckError, EmptyWishlistError, collect
from xbox_wishlist.render import render_ics, render_json, render_lines, render_meta, write_outputs
from xbox_wishlist.wishlist import WishlistFormatError, WishlistIdError, parse_wishlist_id

WISHLIST_ENV = "XBOX_WISHLIST"

_WISHLIST_PATH = "/xboxcomfd/wishlist/"  # what the URL of a wishlist read starts with
# What the service answers to a read it will not serve: 401 for a list that is not Public or an ID
# that is malformed, 403 and 404 for the like, and 500 for a well-formed ID that names no list.
_UNREADABLE = (401, 403, 404, 500)
_LIBRARY_LOGGER = "xbox_wishlist"


def main(
    argv: list[str] | None = None,
    *,
    client: Client | None = None,
    now: datetime | None = None,
) -> int:
    """Run the tool and give back its exit status (0 or 1).

    ``argv`` defaults to the command line. ``client`` is what makes the requests (anything with
    the ``get_json`` method of ``http.Client``), and defaults to a real one. ``now`` is the time the
    run is judged and stamped at, a timezone-aware datetime that defaults to the current time in UTC.

    A usage error (an option that is not understood, a time zone that does not exist, a wishlist
    that is missing or is not an ID) ends the run through argparse, as ``SystemExit(2)``.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        wishlist_id = parse_wishlist_id(args.wishlist)
    except WishlistIdError as error:
        parser.error(str(error))  # exits with status 2

    client = Client() if client is None else client
    now = datetime.now(UTC) if now is None else now

    with _warnings_on_stderr():
        try:
            records = collect(client, wishlist_id, market=args.market, locale=args.locale, now=now)
        except FetchError as error:
            return _fail(_describe(error), args.output_dir, now, error)
        except (WishlistFormatError, EmptyWishlistError, CrossCheckError) as error:
            return _fail(str(error), args.output_dir, now, error)
        try:
            # Every file is rendered before the first is written, and write_outputs puts them in
            # place only when all have been written out, so a failure in either leaves the old ones.
            write_outputs(args.output_dir, _outputs(records, args, now))
        except (OSError, UnicodeEncodeError) as error:
            return _fail(f"could not write the outputs: {error}", args.output_dir, now, error)
        _record_status(args.output_dir, now, error=None, generation=_iso(now))

    print(_summary(records, args.output_dir))
    return 0


# --- the command line ---------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xwc.py",
        description=(
            "Turn a public Xbox wishlist into a release calendar (wishlist.ics), two text lists "
            "(successful.txt, concrete.txt), a JSON dump (wishlist.json), its sidecar (wishlist.meta.json) and the outcome of the run (status.json)."
        ),
        epilog=(
            "exit status: 0 success; 1 the wishlist or the store could not be read, or the files "
            "could not be written (the data files already there are left as they were; status.json records the failure); 2 usage error"
        ),
    )
    # The default is read when the parser is built, so it follows the environment of each run. Its
    # help must not show the default: that is the wishlist ID itself.
    parser.add_argument(
        "--wishlist",
        default=os.environ.get(WISHLIST_ENV),
        metavar="ID_OR_LINK",
        help=(
            "the wishlist ID, or the link from the Share button on xbox.com/wishlist "
            f"(default: the {WISHLIST_ENV} environment variable)"
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        metavar="DIR",
        help="where the files go; created if needed (default: %(default)s)",
    )
    parser.add_argument("--market", default="US", help="the store's market (default: %(default)s)")
    parser.add_argument(
        "--locale", default="en-US", help="the store's language and region (default: %(default)s)"
    )
    parser.add_argument(
        "--timezone",
        type=_zone,
        default="UTC",
        metavar="ZONE",
        help=(
            "the time zone of the times in event descriptions, such as America/Los_Angeles "
            "(default: %(default)s); the events themselves are always in UTC"
        ),
    )
    parser.add_argument(
        "--include-addons",
        action="store_true",
        help="put add-ons (DLC) on the calendar too; they are always in the text lists and the JSON",
    )
    return parser


def _zone(name: str) -> ZoneInfo:
    """The time zone called ``name``, for argparse: an unknown name is a usage error."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # ZoneInfo refuses a name that is not a relative path with ValueError, and a name that is a
        # directory can raise OSError on some platforms. All of them mean "no such zone".
        raise argparse.ArgumentTypeError(
            f"unknown time zone {name!r} (use a name such as America/Los_Angeles; "
            "pip install tzdata if the system has no time zone database)"
        ) from None


# --- what a run prints --------------------------------------------------------------


class _LevelPrefix(logging.Formatter):
    """``warning: message``: the level in lower case, a colon and the message."""

    def format(self, record: logging.LogRecord) -> str:
        return f"{record.levelname.lower()}: {super().format(record)}"


@contextmanager
def _warnings_on_stderr() -> Iterator[None]:
    """For the length of a run, print what the library logs to stderr, as ``warning: message``.

    The library reports each gap in the data that costs a game some detail as a logged warning, and
    leaves it to the program to say where those go. The handler is taken off again afterwards, so a
    process that makes several runs does not print a warning once per run made before it.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_LevelPrefix())
    library = logging.getLogger(_LIBRARY_LOGGER)
    library.addHandler(handler)
    try:
        yield
    finally:
        library.removeHandler(handler)


def _fail(message: str, output_dir: Path, now: datetime, error: Exception) -> int:
    """Report a failed run: the message on stderr, the run recorded in ``status.json``, exit 1."""
    print(message, file=sys.stderr)
    _record_status(output_dir, now, error=type(error).__name__, generation=_generation_in(output_dir))
    return 1


def _iso(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _generation_in(output_dir: Path) -> str | None:
    """The ``generated_at`` of the ``wishlist.meta.json`` in place, or None if there is no usable one."""
    try:
        meta = json.loads((Path(output_dir) / "wishlist.meta.json").read_text(encoding="utf-8"))
        generated_at = meta["generated_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return generated_at if isinstance(generated_at, str) else None


def _record_status(
    output_dir: Path, now: datetime, *, error: str | None, generation: str | None
) -> None:
    """Write ``status.json`` for this run. A failure to write it only adds a line on stderr.

    ``error`` is the class name of what went wrong and nothing else: no message, URL or ID.
    """
    status = {
        "outcome": "ok" if error is None else "failed",
        "error": error,
        "attempt_at": _iso(now),
        "generation": generation,
    }
    try:
        write_outputs(output_dir, {"status.json": json.dumps(status, indent=2) + "\n"})
    except (OSError, UnicodeEncodeError) as failure:
        print(f"could not write the status file: {failure}", file=sys.stderr)


def _describe(error: FetchError) -> str:
    """What to tell the user about a failed request: its message, or advice for a wishlist read.

    Only reading the wishlist can fail for want of the list being Public, so only that request
    (told apart by its URL, which is not printed) gets the advice.
    """
    if error.status not in _UNREADABLE or not _is_wishlist_read(error.url):
        return str(error)
    advice = (
        f"could not read the wishlist (HTTP {error.status}): "
        "check it is set to Public and that the ID comes from the Share link"
    )
    if error.status == 500:  # also what an outage of the service looks like
        advice += " (or Microsoft's service is failing)"
    return advice


def _is_wishlist_read(url: str) -> bool:
    return urllib.parse.urlsplit(url).path.startswith(_WISHLIST_PATH)


def _summary(records: list[GameRecord], output_dir: Path) -> str:
    kinds = Counter(record.kind for record in records)
    return (
        f"{len(records)} items: {kinds['concrete']} concrete, {kinds['released']} released, "
        f"{kinds['estimated']} estimated, {kinds['unannounced']} unannounced -> {output_dir}"
    )


# --- what a run writes --------------------------------------------------------------


def _outputs(records: list[GameRecord], args: argparse.Namespace, now: datetime) -> dict[str, str]:
    """The text of each output file, by file name."""
    json_text = render_json(records)
    return {
        "wishlist.json": json_text,
        "successful.txt": render_lines(records, concrete_only=False),
        "concrete.txt": render_lines(records, concrete_only=True),
        "wishlist.ics": render_ics(
            records,
            tz=args.timezone,
            locale=args.locale,
            generated_at=now,
            include_addons=args.include_addons,
        ),
        # Last: write_outputs moves the files in this order, so a reader that sees the new
        # sidecar finds the four files it describes already in place.
        "wishlist.meta.json": render_meta(json_text, len(records), now),
    }


if __name__ == "__main__":
    raise SystemExit(main())
