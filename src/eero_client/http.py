"""HTTP timeout enforcement for the eero-client library.

eero-client's ``APIClient`` creates a plain ``requests.Session`` and never
passes ``timeout``, so a request to a stalled eero cloud endpoint blocks until
the kernel gives up on the TCP connection (~15+ minutes). ``install_http_timeouts``
swaps that session for a ``TimeoutSession`` that applies a default timeout.

Each ``APIClient`` still gets its own session; eeroVista builds a fresh
``EeroClientWrapper`` (and therefore a fresh ``APIClient``) per collector run and
per web request, so sessions are never shared across threads.
"""

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 20.0


class TimeoutSession(requests.Session):
    """requests.Session that applies a default timeout when the caller passes none."""

    def __init__(
        self, timeout: tuple[float, float] = (DEFAULT_CONNECT_TIMEOUT, DEFAULT_READ_TIMEOUT)
    ):
        super().__init__()
        self.default_timeout = timeout

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        # timeout is the 7th positional parameter after url (params, data, headers,
        # cookies, files, auth, timeout); respect it if passed positionally.
        if kwargs.get("timeout") is None and len(args) < 7:
            kwargs["timeout"] = self.default_timeout
        return super().request(method, url, *args, **kwargs)


_installed_timeout: tuple[float, float] | None = None


def install_http_timeouts(
    connect: float | None = None, read: float | None = None
) -> tuple[float, float]:
    """Make every eero-client APIClient use a TimeoutSession.

    Patches ``APIClient.__init__`` on the class itself, so every module that
    imported ``APIClient`` by name picks it up. Safe to call more than once; the
    latest values win for clients created afterwards.
    """
    global _installed_timeout

    if connect is None or read is None:
        from src.config import get_settings

        settings = get_settings()
        connect = settings.eero_api_connect_timeout if connect is None else connect
        read = settings.eero_api_read_timeout if read is None else read

    from eero.client.api_client import APIClient

    timeout = (float(connect), float(read))

    # Always wrap the library's own __init__, never a previously installed wrapper.
    orig_init = getattr(APIClient, "_eerovista_orig_init", None)
    if orig_init is None:
        orig_init = APIClient.__init__
        APIClient._eerovista_orig_init = orig_init  # type: ignore[attr-defined]

    def _init(self: Any, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        # The original __init__ may have stored state (e.g. the session cookie) on
        # its plain session; carry it over to the timeout-enforcing one.
        old_session = getattr(self, "session", None)
        new_session = TimeoutSession(timeout=timeout)
        if isinstance(old_session, requests.Session):
            new_session.cookies.update(old_session.cookies)
            new_session.headers.update(old_session.headers)
            old_session.close()
        self.session = new_session

    APIClient.__init__ = _init  # type: ignore[method-assign]
    _installed_timeout = timeout
    logger.info(f"eero API HTTP timeouts installed: connect={timeout[0]}s read={timeout[1]}s")
    return timeout


def get_installed_timeout() -> tuple[float, float] | None:
    """Return the (connect, read) timeout installed into eero-client, if any."""
    return _installed_timeout
