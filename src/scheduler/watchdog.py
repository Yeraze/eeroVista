"""Collector watchdog.

Exits the collector process when eero data collection has made no progress for
too long while the host still has internet access. supervisord then restarts
the collector, clearing any wedged threads. While the internet is down (or the
app isn't authenticated) the watchdog holds off: a restart wouldn't help, and
collectors recover on their own once the eero API is reachable again.
"""

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

OK = "ok"
HOLD = "hold"
EXIT = "exit"


@dataclass(frozen=True)
class WatchdogDecision:
    action: str  # OK, HOLD, or EXIT
    reason: str
    stalled_seconds: float


def evaluate_watchdog(
    now: float,
    last_progress: float,
    stall_seconds: float,
    authenticated: bool,
    internet_check: Callable[[], bool],
) -> WatchdogDecision:
    """Decide whether the collector process should exit.

    internet_check is only invoked once the stall threshold is crossed.
    """
    stalled = max(0.0, now - last_progress)
    if stall_seconds <= 0:
        return WatchdogDecision(OK, "watchdog disabled", stalled)
    if stalled < stall_seconds:
        return WatchdogDecision(OK, "collectors making progress", stalled)
    if not authenticated:
        return WatchdogDecision(
            HOLD, "not authenticated with eero; restart would not help", stalled
        )
    if not internet_check():
        return WatchdogDecision(HOLD, "internet unreachable; waiting for recovery", stalled)
    return WatchdogDecision(
        EXIT,
        f"no successful device/network collection for {int(stalled)}s while internet is reachable",
        stalled,
    )


def _hard_exit(code: int) -> None:
    logging.shutdown()
    # os._exit skips thread joins; hung collector threads must not block shutdown.
    # supervisord (autorestart=true) restarts the collector process after this exit.
    os._exit(code)


class CollectorWatchdog:
    """Background thread that periodically applies evaluate_watchdog."""

    def __init__(
        self,
        get_last_progress: Callable[[], float],
        is_authenticated: Callable[[], bool],
        internet_check: Callable[[], bool],
        stall_seconds: float,
        check_interval: float,
        on_tick: Callable[[WatchdogDecision], None] | None = None,
        exit_func: Callable[[int], None] = _hard_exit,
        clock: Callable[[], float] = time.time,
    ):
        self._get_last_progress = get_last_progress
        self._is_authenticated = is_authenticated
        self._internet_check = internet_check
        self.stall_seconds = stall_seconds
        self.check_interval = check_interval
        self._on_tick = on_tick
        self._exit = exit_func
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_action = OK
        self.last_decision: WatchdogDecision | None = None

    def start(self) -> None:
        if self.stall_seconds <= 0:
            logger.info("Collector watchdog disabled (COLLECTOR_WATCHDOG_STALL_SECONDS=0)")
            return
        self._thread = threading.Thread(target=self._loop, name="collector-watchdog", daemon=True)
        self._thread.start()
        logger.info(
            f"Collector watchdog started: stall threshold {self.stall_seconds}s, "
            f"check every {self.check_interval}s"
        )

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.check_interval):
            try:
                self.check_once()
            except Exception as e:
                logger.error(f"Collector watchdog check failed: {e}", exc_info=True)

    def check_once(self) -> WatchdogDecision:
        try:
            authenticated = self._is_authenticated()
        except Exception as e:
            # If we can't tell, assume authenticated so a wedged process can still restart.
            logger.warning(f"Watchdog could not determine auth state: {e}")
            authenticated = True

        decision = evaluate_watchdog(
            now=self._clock(),
            last_progress=self._get_last_progress(),
            stall_seconds=self.stall_seconds,
            authenticated=authenticated,
            internet_check=self._internet_check,
        )
        self.last_decision = decision

        if decision.action == HOLD and self._last_action != HOLD:
            logger.warning(
                f"WATCHDOG: collectors stalled {int(decision.stalled_seconds)}s but holding: {decision.reason}"
            )
        elif decision.action == OK and self._last_action == HOLD:
            logger.info("WATCHDOG: collectors recovered")
        self._last_action = decision.action

        if self._on_tick:
            try:
                self._on_tick(decision)
            except Exception as e:
                logger.debug(f"Watchdog on_tick failed: {e}")

        if decision.action == EXIT:
            logger.critical(f"WATCHDOG: exiting collector process for restart: {decision.reason}")
            self._exit(1)
        return decision
