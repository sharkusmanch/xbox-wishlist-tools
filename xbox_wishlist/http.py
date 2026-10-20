"""HTTP client for the wishlist, Display Catalog and Game Pass endpoints.

Standard library only. The client never sends credentials: there is no
``Authorization`` header, ever. Requests flagged ``emerald`` carry the
``X-MS-API-Version`` and ``MS-CV`` headers that service insists on. Transient
failures (network errors, 429 and 5xx) are retried with backoff; every other
failure is reported at once.
"""

import base64
import http.client
import itertools
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from email.message import Message
from typing import Any

from xbox_wishlist import __version__

USER_AGENT = (
    f"xbox-wishlist-tools/{__version__} (+https://github.com/sharkusmanch/xbox-wishlist-tools)"
)

REQUEST_TIMEOUT = 60  # seconds allowed for each request
BACKOFF_SECONDS = 2  # pause before the second attempt; doubled before each later one
MAX_RETRY_AFTER = 30  # ceiling, in seconds, on a server-supplied Retry-After


class FetchError(Exception):
    """A request failed, or its answer was unusable.

    ``status`` is the HTTP status of the failed response, or ``None`` when there was
    none (a network error, or a body that is not JSON). ``url`` is the URL requested.
    """

    def __init__(self, message: str = "", *, status: int | None = None, url: str = "") -> None:
        if not message:
            message = f"HTTP {status}" if status is not None else "request failed"
        super().__init__(message)
        self.status = status
        self.url = url


class NotFound(FetchError):
    """The server answered 404."""

    def __init__(self, message: str = "", *, status: int | None = 404, url: str = "") -> None:
        super().__init__(message, status=status, url=url)


def new_correlation_vector() -> str:
    """A fresh Microsoft correlation vector: 22 random base64 characters, then ``.0``."""
    return base64.b64encode(secrets.token_bytes(16)).decode("ascii").rstrip("=") + ".0"


def _build_request(url: str, *, emerald: bool) -> urllib.request.Request:
    request = urllib.request.Request(url, method="GET")
    request.add_header("User-Agent", USER_AGENT)
    if emerald:
        request.add_header("X-MS-API-Version", "1.0")
        request.add_header("MS-CV", new_correlation_vector())
    return request


def _retry_after_seconds(headers: Message | None) -> int | None:
    """The pause a ``Retry-After`` header asks for, capped; ``None`` if it gives no usable seconds.

    The HTTP-date form of the header is not interpreted: it falls back to the normal backoff.
    """
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return None
    try:
        seconds = int(value.strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER)


def _decode_json(body: bytes, *, host: str, url: str) -> Any:
    try:
        return json.loads(body)
    except ValueError as exc:  # JSONDecodeError, or bytes that are not valid text
        raise FetchError(f"invalid JSON from {host}", url=url) from exc


class Client:
    """GETs JSON with the headers and retry policy these endpoints need.

    ``opener(request, timeout=...)`` performs one request and returns a response
    that is a context manager with a ``read()`` method, as ``urllib.request.urlopen``
    (the default) does; a non-2xx answer must surface as ``urllib.error.HTTPError``.
    ``sleep`` is injectable so tests need not wait.
    """

    def __init__(
        self,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 3,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._opener = opener if opener is not None else urllib.request.urlopen
        self._sleep = sleep
        self._max_attempts = max_attempts

    def get_json(self, url: str, *, emerald: bool = False) -> Any:
        """GET ``url`` and return its decoded JSON body.

        Network errors, 429 and 5xx answers are retried, ``max_attempts`` tries in all,
        pausing 2 s then 4 s (or the server's ``Retry-After``, at most 30 s). A 404 raises
        ``NotFound`` and any other failure ``FetchError``, at once. ``emerald`` adds the
        headers the emerald service requires, with a fresh correlation vector per request.

        Failure messages name the host but not the URL: a wishlist URL carries the
        wishlist ID, which belongs in neither logs nor alerts. ``FetchError.url`` has it.
        """
        host = urllib.parse.urlsplit(url).hostname or "the server"
        for attempt in itertools.count(1):
            request = _build_request(url, emerald=emerald)
            retry_after = None
            try:
                # Pass the timeout by keyword: urlopen's second positional parameter is `data`.
                with self._opener(request, timeout=REQUEST_TIMEOUT) as response:
                    body = response.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                retry_after = _retry_after_seconds(exc.headers)
                exc.close()
                problem = f"HTTP {status} from {host}"
                if status == 404:
                    raise NotFound(problem, status=status, url=url) from exc
                if status != 429 and status < 500:
                    raise FetchError(problem, status=status, url=url) from exc
                cause = exc
            except (OSError, http.client.HTTPException) as exc:
                # Includes URLError and the timeouts, resets and truncated bodies that
                # urllib lets through unwrapped.
                status = None
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                problem = f"network error talking to {host}: {reason}"
                cause = exc
            else:
                return _decode_json(body, host=host, url=url)

            if attempt >= self._max_attempts:
                if attempt > 1:
                    problem += f" (gave up after {attempt} attempts)"
                raise FetchError(problem, status=status, url=url) from cause
            self._sleep(
                retry_after if retry_after is not None else BACKOFF_SECONDS * 2 ** (attempt - 1)
            )
