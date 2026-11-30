"""The one HTTP policy: every public price list the run fetches goes through UrllibHttpClient."""

import http.client
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional, Union

from zoorik import __version__
from zoorik.cloud.fields import parse_json
from zoorik.errors import PriceListUnreachable
from zoorik.system.clock import Clock

# A failure that may pass is tried 3 times: it waits 2 s after the first try and 4 s after the second, or the seconds
# a throttled answer names.
RETRY_WAITS = (2.0, 4.0)
# The header a throttled answer names those seconds in: the Azure price list's own, else the standard one.
WAIT_HEADERS = ("x-ms-ratelimit-retailprices-retry-after", "Retry-After")
TIMEOUT = 60.0
USER_AGENT = f"zoorik-assessment/{__version__}"
TOO_MANY_REQUESTS = 429
SERVER_ERRORS = 500

Fetch = Callable[[urllib.request.Request, float], bytes]


def urlopen_body(request: urllib.request.Request, timeout: float) -> bytes:
    """Send request and give the whole body of the answer."""
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        body: bytes = answer.read()
    return body


@dataclass(frozen=True)
class MayPass:
    """A failure that may pass on a later try, and the seconds its answer says to wait; None when it names none."""

    wait: Optional[float]


def may_pass(error: urllib.error.HTTPError) -> Optional[MayPass]:
    """Give the failure when it may pass: the server throttled the request, or failed itself; None for any other."""
    if error.code == TOO_MANY_REQUESTS:
        named = [error.headers.get(header, "") for header in WAIT_HEADERS]
        # A header may also hold a date, or nothing.
        return MayPass(next((float(seconds) for seconds in named if seconds.isdecimal()), None))
    return MayPass(None) if error.code >= SERVER_ERRORS else None


class UrllibHttpClient:
    """Fetches JSON from public URLs, trying again while a failure may pass."""

    def __init__(self, clock: Clock, fetch: Fetch = urlopen_body) -> None:
        """Wait between tries on clock; fetch sends one request, and tests replace it."""
        self._clock = clock
        self._fetch = fetch

    def get_json(self, url: str) -> object:
        """GET url and give its body, parsed as JSON."""
        source = f"the public price list ({urllib.parse.urlsplit(url).hostname})"
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        for wait in (*RETRY_WAITS, None):
            answer = self._try(request, source)
            if isinstance(answer, bytes):
                return parse_json(answer.decode("utf-8", errors="replace"), source)
            # After the last try there is nothing to wait for.
            if wait is not None:
                self._clock.sleep(wait if answer.wait is None else answer.wait)
        raise PriceListUnreachable(f"{source} is not reachable")

    def _try(self, request: urllib.request.Request, source: str) -> Union[bytes, MayPass]:
        """Send request once: give its body, or the failure when it may pass; raise any other failure."""
        try:
            return self._fetch(request, TIMEOUT)
        except urllib.error.HTTPError as error:
            # The error holds the server's open answer; closing it frees the connection now, not at garbage collection.
            error.close()
            failure = may_pass(error)
            if failure is None:
                raise PriceListUnreachable(f"{source} refused the request (HTTP {error.code})") from None
            return failure
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            # The connection could not be made, broke off or timed out, which may pass.
            return MayPass(None)
