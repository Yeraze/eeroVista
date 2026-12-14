"""Independent internet connectivity check (does not touch the eero API)."""

import logging
import socket
from collections.abc import Iterable

logger = logging.getLogger(__name__)


def internet_reachable(
    targets: Iterable[tuple[str, int]] | None = None,
    timeout: float | None = None,
) -> bool:
    """Return True if a TCP connection to any target succeeds within timeout.

    Targets default to settings.connectivity_check_hosts (public anycast IPs, so
    no DNS lookup is needed and a broken resolver doesn't look like an outage).
    """
    if targets is None or timeout is None:
        from src.config import get_settings

        settings = get_settings()
        if targets is None:
            targets = settings.get_connectivity_check_targets()
        if timeout is None:
            timeout = settings.connectivity_check_timeout

    for host, port in targets:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError as e:
            logger.debug(f"Connectivity check to {host}:{port} failed: {e}")
    return False
