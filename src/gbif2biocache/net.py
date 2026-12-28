"""Reading from the portal's services without giving up at the first hiccup.

A conversion makes thousands of calls over minutes or hours; a name that does not resolve
for a second, a reset connection or a 503 must not throw the whole run away. A call that
only reads is tried again a few times; an answer that says the request is wrong is not.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

WAITS = (2, 5, 15)  # seconds before the second, third and fourth try
TRANSIENT_STATUS = {429, 502, 503, 504}


def read(request, timeout: float, waits=WAITS, sleep=time.sleep, opener=urllib.request.urlopen) -> bytes:
    """The body of the answer to a request (a URL or a `urllib.request.Request`)."""
    for attempt in range(len(waits) + 1):
        try:
            with opener(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in TRANSIENT_STATUS or attempt == len(waits):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == len(waits):
                raise
        sleep(waits[attempt])
    raise AssertionError("unreachable")
