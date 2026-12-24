"""Cutting the power of the dish with an HTTP request."""
import aiohttp

from .errors import PowerSwitchFailed

TIMEOUT = 5  # seconds


async def http_off(url):
    """POST to `url`. Anything but a 2xx answer raises PowerSwitchFailed.

    The URL can contain credentials, and the errors of the client quote it. They are
    therefore neither passed on nor chained.
    """
    status = None
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as session:
            async with session.post(url, allow_redirects=False) as response:
                status = response.status
    except (aiohttp.ClientError, OSError, ValueError):  # TimeoutError is an OSError
        pass
    if status is None:
        raise PowerSwitchFailed("switching off was not confirmed: no answer from the power "
                                "switch") from None
    if not 200 <= status < 300:
        raise PowerSwitchFailed("switching off was not confirmed: the power switch answered "
                                f"with status {status}")
