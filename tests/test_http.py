"""Tests for the HTTP client: request headers, retry policy and error mapping.

Most tests drive ``Client`` through a fake opener that records the requests it
receives and replays scripted results. The loopback tests at the end run the same
client against a real local HTTP server, because only that exercises urllib itself:
the headers that reach the wire, real ``HTTPError`` objects and the timeout argument.
"""

import email.message
import http.client
import http.server
import io
import re
import socket
import threading
import urllib.error
import urllib.request
from collections import deque

import pytest

from xbox_wishlist.http import (
    USER_AGENT,
    Client,
    FetchError,
    NotFound,
    new_correlation_vector,
)

URL = "https://emerald.example.test/products/9TEST0000001?locale=en-US"
CV_PATTERN = re.compile(r"[A-Za-z0-9+/]{22}\.0")
OK = b'{"ok": 1}'


class FakeOpener:
    """Stands in for ``urllib.request.urlopen``.

    Scripted results are replayed in order: an exception is raised, ``bytes`` become
    the body of a 200 response, anything else is returned as the response itself.
    """

    def __init__(self, *results):
        self._results = deque(results)
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if not self._results:
            raise AssertionError("the client made more requests than were scripted")
        result = self._results.popleft()
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, bytes):
            return io.BytesIO(result)
        return result

    @property
    def calls(self):
        return len(self.requests)


class DroppedConnection:
    """A 200 response whose body read fails part-way, as when the connection drops."""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        raise http.client.IncompleteRead(b'{"ok"')


def http_error(status, retry_after=None):
    """The ``HTTPError`` urllib raises for a non-2xx answer."""
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(URL, status, f"scripted {status}", headers, io.BytesIO(b""))


def make_client(*results, **kwargs):
    """A ``Client`` wired to a fake opener and a recording ``sleep``."""
    opener = FakeOpener(*results)
    sleeps = []
    return Client(opener=opener, sleep=sleeps.append, **kwargs), opener, sleeps


def headers_of(request):
    """The request's headers keyed by lower-cased name (urllib capitalises them its own way)."""
    return {name.lower(): value for name, value in request.header_items()}


# --- correlation vector and request headers ---------------------------------


def test_correlation_vector_shape():
    first, second = new_correlation_vector(), new_correlation_vector()

    assert re.fullmatch(r"[A-Za-z0-9+/]{22}\.0", first)
    assert re.fullmatch(r"[A-Za-z0-9+/]{22}\.0", second)
    assert first != second


def test_user_agent_names_the_tool_and_its_repository():
    assert USER_AGENT == (
        "xbox-wishlist-tools/0.1.0 (+https://github.com/sharkusmanch/xbox-wishlist-tools)"
    )


def test_emerald_headers():
    client, opener, _ = make_client(OK, OK)

    client.get_json(URL, emerald=True)
    client.get_json(URL, emerald=False)

    emerald, plain = (headers_of(request) for request in opener.requests)
    assert emerald["x-ms-api-version"] == "1.0"
    assert CV_PATTERN.fullmatch(emerald["ms-cv"])
    assert emerald["user-agent"].startswith("xbox-wishlist-tools/0.1.0")
    assert "authorization" not in emerald
    # Only emerald wants the version and correlation headers; every request names the tool.
    assert "ms-cv" not in plain
    assert "x-ms-api-version" not in plain
    assert plain["user-agent"].startswith("xbox-wishlist-tools/0.1.0")
    assert "authorization" not in plain


def test_correlation_vector_is_fresh_for_every_attempt():
    client, opener, _ = make_client(http_error(503), OK)

    client.get_json(URL, emerald=True)

    first, second = (headers_of(request)["ms-cv"] for request in opener.requests)
    assert first != second


def test_request_timeout_is_sixty_seconds():
    client, opener, _ = make_client(OK)

    client.get_json(URL)

    assert opener.timeouts == [60]


def test_default_opener_is_urlopen(monkeypatch):
    calls = []

    def fake_urlopen(request, data=None, timeout=None):
        # Same parameter order as urllib.request.urlopen: a positional timeout would land in `data`.
        calls.append((request, data, timeout))
        return io.BytesIO(OK)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert Client().get_json(URL) == {"ok": 1}

    [(request, data, timeout)] = calls
    assert request.full_url == URL
    assert data is None
    assert timeout == 60


# --- retries -----------------------------------------------------------------


def test_retries_503_then_succeeds():
    client, opener, sleeps = make_client(http_error(503), http_error(503), OK)

    assert client.get_json(URL) == {"ok": 1}
    assert sleeps == [2, 4]
    assert opener.calls == 3


def test_retry_after_capped():
    client, opener, sleeps = make_client(http_error(429, retry_after="120"), OK)

    assert client.get_json(URL) == {"ok": 1}
    assert sleeps == [30]
    assert opener.calls == 2


@pytest.mark.parametrize(
    ("retry_after", "expected_sleep"),
    [
        ("7", 7),
        ("0", 0),
        (" 12 ", 12),
        ("30", 30),
        ("31", 30),
        # Not a usable number of seconds: fall back to the normal backoff.
        ("-5", 2),
        ("soon", 2),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 2),
        ("", 2),
    ],
)
def test_retry_after_values(retry_after, expected_sleep):
    client, _, sleeps = make_client(http_error(429, retry_after=retry_after), OK)

    client.get_json(URL)

    assert sleeps == [expected_sleep]


def test_retry_after_is_honoured_on_5xx():
    client, _, sleeps = make_client(http_error(503, retry_after="5"), OK)

    client.get_json(URL)

    assert sleeps == [5]


def test_gives_up_after_three_attempts():
    client, opener, sleeps = make_client(http_error(500), http_error(500), http_error(500))

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    assert excinfo.value.status == 500
    assert excinfo.value.url == URL
    assert not isinstance(excinfo.value, NotFound)
    assert opener.calls == 3
    assert sleeps == [2, 4]  # no pointless sleep after the last attempt


def test_max_attempts_is_configurable():
    client, opener, sleeps = make_client(http_error(503), http_error(503), max_attempts=2)

    with pytest.raises(FetchError):
        client.get_json(URL)

    assert opener.calls == 2
    assert sleeps == [2]


@pytest.mark.parametrize("attempts", [0, -1])
def test_max_attempts_must_be_positive(attempts):
    with pytest.raises(ValueError):
        Client(opener=FakeOpener(), max_attempts=attempts)


def test_network_error_retried():
    client, opener, sleeps = make_client(urllib.error.URLError("connection refused"), OK)

    assert client.get_json(URL) == {"ok": 1}
    assert sleeps == [2]
    assert opener.calls == 2


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
        ConnectionResetError("reset by peer"),
        http.client.RemoteDisconnected("closed without a response"),
        http.client.IncompleteRead(b"par"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_transient_errors_are_retried(error):
    client, _, sleeps = make_client(error, OK)

    assert client.get_json(URL) == {"ok": 1}
    assert sleeps == [2]


def test_truncated_body_is_retried():
    client, _, sleeps = make_client(DroppedConnection(), OK)

    assert client.get_json(URL) == {"ok": 1}
    assert sleeps == [2]


def test_network_errors_exhaust_into_fetcherror_without_status():
    error = urllib.error.URLError("no route to host")
    client, opener, sleeps = make_client(error, error, error)

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    assert excinfo.value.status is None
    assert excinfo.value.url == URL
    assert excinfo.value.__cause__ is error
    assert opener.calls == 3
    assert sleeps == [2, 4]


# --- failures that are not retried ------------------------------------------


def test_404_raises_notfound_without_retry():
    client, opener, sleeps = make_client(http_error(404))

    with pytest.raises(NotFound) as excinfo:
        client.get_json(URL)

    assert excinfo.value.status == 404
    assert excinfo.value.url == URL
    assert opener.calls == 1
    assert sleeps == []


def test_401_raises_fetcherror_without_retry():
    client, opener, sleeps = make_client(http_error(401))

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    assert excinfo.value.status == 401
    assert excinfo.value.url == URL
    assert not isinstance(excinfo.value, NotFound)
    assert opener.calls == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [400, 403, 408, 410])
def test_other_client_errors_fail_without_retry(status):
    client, opener, sleeps = make_client(http_error(status))

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    assert excinfo.value.status == status
    assert not isinstance(excinfo.value, NotFound)
    assert opener.calls == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "body",
    [b"", b"<html>down for maintenance</html>", b"\x80\x81 is not text"],
    ids=["empty", "html", "not-utf8"],
)
def test_invalid_json_raises_fetcherror(body):
    client, opener, sleeps = make_client(body)

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    assert not isinstance(excinfo.value, NotFound)
    assert excinfo.value.status is None
    assert excinfo.value.url == URL
    assert opener.calls == 1
    assert sleeps == []


# --- the error type ----------------------------------------------------------


@pytest.mark.parametrize(
    "results",
    [
        [http_error(503)] * 3,
        [urllib.error.URLError("no route to host")] * 3,
        [http_error(404)],
        [http_error(401)],
        [b"<html>down for maintenance</html>"],
    ],
    ids=["5xx", "network", "404", "401", "bad-json"],
)
def test_error_messages_name_the_host_but_not_the_path(results):
    # A wishlist request's path carries the wishlist ID; it stays out of logs.
    client, _, _ = make_client(*results)

    with pytest.raises(FetchError) as excinfo:
        client.get_json(URL)

    message = str(excinfo.value)
    assert "emerald.example.test" in message
    assert "9TEST0000001" not in message
    assert "locale" not in message


def test_fetcherror_can_be_built_from_a_status_alone():
    error = FetchError(status=401)

    assert error.status == 401
    assert error.url == ""
    assert "401" in str(error)


def test_notfound_is_a_fetcherror_with_status_404():
    error = NotFound()

    assert isinstance(error, FetchError)
    assert error.status == 404
    assert "404" in str(error)


# --- against a real local server ---------------------------------------------

# The default opener honours proxy environment variables, which would hijack 127.0.0.1.
LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def no_sleep(seconds):
    pass


class LoopbackServer:
    """A local HTTP server that replays scripted responses and records each request."""

    def __init__(self):
        self.responses = deque()
        self.seen = []  # (path, lower-cased headers) per request received
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                outer.seen.append((self.path, headers))
                status, extra, body = (
                    outer.responses.popleft() if outer.responses else (500, {}, b"unscripted")
                )
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    def respond(self, status, body=b"", headers=None):
        self.responses.append((status, headers or {}, body))

    def url(self, path):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}{path}"

    def start(self):
        self._thread.start()

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join()


@pytest.fixture
def server():
    loopback = LoopbackServer()
    loopback.start()
    yield loopback
    loopback.stop()


def test_loopback_headers_reach_the_server(server):
    server.respond(200, OK)
    client = Client(opener=LOOPBACK_OPENER, sleep=no_sleep)

    target = "/xboxcomfd/products/9TEST0000001?locale=en-US"
    result = client.get_json(server.url(target), emerald=True)

    assert result == {"ok": 1}
    assert len(server.seen) == 1
    path, headers = server.seen[0]
    assert path == target
    assert headers["x-ms-api-version"] == "1.0"
    assert CV_PATTERN.fullmatch(headers["ms-cv"])
    assert headers["user-agent"] == USER_AGENT
    assert "authorization" not in headers


@pytest.mark.parametrize(("status", "expected"), [(404, NotFound), (401, FetchError)])
def test_loopback_http_errors_map_to_exceptions(server, status, expected):
    server.respond(status)
    client = Client(opener=LOOPBACK_OPENER, sleep=no_sleep)

    with pytest.raises(FetchError) as excinfo:
        client.get_json(server.url("/x"))

    assert type(excinfo.value) is expected
    assert excinfo.value.status == status
    assert len(server.seen) == 1


def test_loopback_retries_honour_retry_after(server):
    server.respond(429, headers={"Retry-After": "120"})
    server.respond(503)
    server.respond(200, OK)
    sleeps = []
    client = Client(opener=LOOPBACK_OPENER, sleep=sleeps.append)

    assert client.get_json(server.url("/x")) == {"ok": 1}
    assert sleeps == [30, 4]  # capped Retry-After, then the second backoff step
    assert len(server.seen) == 3


def test_loopback_connection_refused_is_retried_then_fails():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # The socket is closed again, so nothing listens on `port`.
    sleeps = []
    client = Client(opener=LOOPBACK_OPENER, sleep=sleeps.append)

    with pytest.raises(FetchError) as excinfo:
        client.get_json(f"http://127.0.0.1:{port}/x")

    assert excinfo.value.status is None
    assert sleeps == [2, 4]
