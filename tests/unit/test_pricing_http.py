"""The one HTTP policy."""

import email.message
import http.client
import io
import socket
import unittest
import urllib.error
import urllib.request
from typing import List, Mapping, Optional, Sequence, Tuple, Union

from tests.replay.fake_cloud import VirtualClock
from tests.replay.scenarios import FACTS
from zoorik import __version__
from zoorik.errors import PriceListUnreachable, UnexpectedResponse
from zoorik.pricing.http import RETRY_WAITS, TIMEOUT, UrllibHttpClient

URL = "https://prices.azure.com/api/retail/prices?%24filter=x"
Outcome = Union[bytes, Exception]


# How Azure's price list writes the header that names the seconds to wait; header names are compared without case.
AZURE_WAIT = "x-ms-ratelimit-retailPrices-retry-after"


def http_error(code: int, headers: Optional[Mapping[str, str]] = None) -> urllib.error.HTTPError:
    """Make the error urllib raises for an HTTP status, holding the server's answer as urlopen's does."""
    message = email.message.Message()
    for name, value in ({} if headers is None else headers).items():
        message[name] = value
    return urllib.error.HTTPError(URL, code, "status", message, io.BytesIO(b"error page"))


class Server:
    """Stands in for the network: gives each fetch the next outcome, and keeps each request and timeout."""

    def __init__(self, outcomes: Sequence[Outcome]) -> None:
        """Answer with outcomes, in order."""
        self._outcomes = list(outcomes)
        self.requests: List[urllib.request.Request] = []
        self.timeouts: List[float] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> bytes:
        """Give the next outcome: a body, or a raised failure."""
        self.requests.append(request)
        self.timeouts.append(timeout)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class HttpPolicyTest(unittest.TestCase):
    """UrllibHttpClient."""

    def setUp(self) -> None:
        """Start a virtual clock."""
        self.clock = VirtualClock(FACTS.started)

    def fetch(self, outcomes: Sequence[Outcome]) -> Tuple[object, Server]:
        """Fetch URL from a server that answers with outcomes; give the answer and the server."""
        server = Server(outcomes)
        return UrllibHttpClient(self.clock, server).get_json(URL), server

    def test_a_failure_that_passes_is_tried_again(self) -> None:
        """503, then 503, then 200: the third answer is given, after waits of 2 s and 4 s."""
        answer, server = self.fetch([http_error(503), http_error(503), b'{"Items": []}'])
        self.assertEqual(answer, {"Items": []})
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.clock.monotonic(), sum(RETRY_WAITS))
        self.assertEqual(RETRY_WAITS, (2.0, 4.0))

    def test_throttling_and_broken_connections_are_tried_again(self) -> None:
        """429, a refused connection, a timeout and a broken answer all count as failures that may pass."""
        failures: List[Exception] = [
            http_error(429),
            urllib.error.URLError(ConnectionRefusedError()),
            socket.timeout(),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
        ]
        for failure in failures:
            answer, _ = self.fetch([failure, b"[]"])
            self.assertEqual(answer, [], failure)

    def test_a_throttled_request_waits_as_long_as_its_answer_says(self) -> None:
        """429 waits the seconds the Azure price list's header names, else the standard one's, else 2 s."""
        cases = [
            ({AZURE_WAIT: "60"}, 60.0),
            ({"Retry-After": "30"}, 30.0),
            ({"Retry-After": "30", AZURE_WAIT: "60"}, 60.0),
            ({AZURE_WAIT: "None", "Retry-After": "30"}, 30.0),
            ({"Retry-After": "Mon, 05 Jan 2026 09:31:00 GMT"}, 2.0),
            ({AZURE_WAIT: ""}, 2.0),
            ({AZURE_WAIT: "-60"}, 2.0),
            ({}, 2.0),
        ]
        for headers, seconds in cases:
            with self.subTest(headers):
                started = self.clock.monotonic()
                answer, server = self.fetch([http_error(429, headers), b"[]"])
                self.assertEqual(answer, [])
                self.assertEqual(len(server.requests), 2)
                self.assertEqual(self.clock.monotonic() - started, seconds)

    def test_only_a_throttled_answer_says_how_long_to_wait(self) -> None:
        """Every answer of the price list names seconds; a server's own failure waits its 2 s and 4 s all the same."""
        unavailable = http_error(503, {AZURE_WAIT: "60", "Retry-After": "60"})
        answer, _ = self.fetch([unavailable, http_error(500, {AZURE_WAIT: "60"}), b"[]"])
        self.assertEqual(answer, [])
        # 2 + 4 = 6 s.
        self.assertEqual(self.clock.monotonic(), 6.0)

    def test_a_request_throttled_three_times_is_unreachable(self) -> None:
        """A request is tried 3 times, so it waits twice; each wait is the one its own answer names."""
        server = Server([http_error(429, {AZURE_WAIT: seconds}) for seconds in ("60", "45", "60")])
        with self.assertRaisesRegex(
            PriceListUnreachable, r"^the public price list \(prices\.azure\.com\) is not reachable$"
        ):
            UrllibHttpClient(self.clock, server).get_json(URL)
        self.assertEqual(len(server.requests), 3)
        # 60 + 45 = 105 s.
        self.assertEqual(self.clock.monotonic(), 105.0)

    def test_a_refused_request_stops_at_once(self) -> None:
        """A 404 is not tried again, and is named with its status."""
        with self.assertRaisesRegex(
            PriceListUnreachable, r"^the public price list \(prices\.azure\.com\) refused the request \(HTTP 404\)$"
        ):
            self.fetch([http_error(404)])
        self.assertEqual(self.clock.monotonic(), 0.0)

    def test_each_error_answer_is_closed(self) -> None:
        """The answer an HTTP error holds is closed, whether the request is tried again or stops."""
        errors = [http_error(503), http_error(404)]
        with self.assertRaises(PriceListUnreachable):
            self.fetch(errors)
        self.assertEqual([error.fp.closed for error in errors], [True, True])

    def test_three_failures_are_unreachable(self) -> None:
        """After three failures that may pass, the price list is named as not reachable."""
        server = Server([http_error(500), http_error(502), urllib.error.URLError("no route")])
        with self.assertRaisesRegex(
            PriceListUnreachable, r"^the public price list \(prices\.azure\.com\) is not reachable$"
        ):
            UrllibHttpClient(self.clock, server).get_json(URL)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.clock.monotonic(), 6.0)

    def test_an_answer_that_is_not_json_is_unexpected(self) -> None:
        """A body that is not JSON raises UnexpectedResponse naming the price list."""
        with self.assertRaisesRegex(UnexpectedResponse, r"the public price list \(prices\.azure\.com\) gave no JSON"):
            self.fetch([b"<html>maintenance</html>"])

    def test_each_request_names_the_tool_and_waits_60_seconds(self) -> None:
        """Each request carries the user agent with the package's version, and a 60 s timeout."""
        _, server = self.fetch([b"{}"])
        self.assertEqual(server.requests[0].get_header("User-agent"), f"zoorik-assessment/{__version__}")
        self.assertEqual(server.requests[0].full_url, URL)
        self.assertEqual(server.timeouts, [TIMEOUT])
        self.assertEqual(TIMEOUT, 60.0)
