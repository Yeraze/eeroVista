"""Collector watchdog.

Exits the collector process when eero data collection has made no progress for
too long while the host still has internet access. supervisord then restarts
the collector, clearing any wedged threads. While the internet is down (or the
app isn't authenticated) the watchdog holds off: a restart wouldn't help, and
collectors recover on their own once the eero API is reachable again.

Consecutive restarts without progress in between (e.g. eero's cloud is down
while the internet is up) double the stall threshold each time, up to a cap.
The count lives in a small state file so it survives the process exit.
"""

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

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


def backoff_stall_seconds(base: float, restarts: int, max_seconds: float) -> float:
    """Stall threshold after `restarts` consecutive restarts: base * 2^restarts, capped."""
    if base <= 0 or restarts <= 0:
        return base
    # Bound the exponent so huge counts can't overflow before the cap applies.
    return min(base * 2 ** min(restarts, 32), max(base, max_seconds))


def load_restart_count(path: Path) -> int:
    """Consecutive watchdog restarts recorded in `path`; 0 if missing or corrupt."""
    try:
        count = int(json.loads(path.read_text()).get("consecutive_restarts", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
    return max(0, count)


def save_restart_state(path: Path, count: int, now: float) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"consecutive_restarts": count, "last_restart": int(now)}, f)
            os.replace(tmp, path)
        except Exception:
            os.unlink(tmp)
            raise
    except Exception as e:
        logger.warning(f"Watchdog could not write restart state {path}: {e}")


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
        state_path: Path | None = None,
        max_stall_seconds: float = 0,
    ):
        self._get_last_progress = get_last_progress
        self._is_authenticated = is_authenticated
        self._internet_check = internet_check
        self.base_stall_seconds = stall_seconds
        self.max_stall_seconds = max_stall_seconds
        self._state_path = state_path
        self.restart_count = load_restart_count(state_path) if state_path else 0
        self.stall_seconds = backoff_stall_seconds(
            stall_seconds, self.restart_count, max_stall_seconds
        )
        # Progress newer than this is real progress made by this process.
        self._baseline_progress = get_last_progress()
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
        if self.restart_count:
            logger.warning(
                f"WATCHDOG: backoff level {self.restart_count} after {self.restart_count} "
                f"consecutive restart(s) without progress; stall threshold "
                f"{int(self.stall_seconds)}s (base {int(self.base_stall_seconds)}s, "
                f"max {int(self.max_stall_seconds)}s)"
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

        last_progress = self._get_last_progress()
        if self.restart_count and last_progress > self._baseline_progress:
            logger.info(
                f"WATCHDOG: collectors made progress; resetting restart backoff "
                f"(was level {self.restart_count}, stall threshold back to "
                f"{int(self.base_stall_seconds)}s)"
            )
            self.restart_count = 0
            self.stall_seconds = self.base_stall_seconds
            if self._state_path:
                save_restart_state(self._state_path, 0, self._clock())

        decision = evaluate_watchdog(
            now=self._clock(),
            last_progress=last_progress,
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
            restarts = self.restart_count + 1
            next_stall = (
                backoff_stall_seconds(self.base_stall_seconds, restarts, self.max_stall_seconds)
                if self._state_path
                else self.stall_seconds
            )
            logger.critical(
                f"WATCHDOG: exiting collector process for restart: {decision.reason} "
                f"(consecutive restart {restarts}; next stall threshold {int(next_stall)}s)"
            )
            if self._state_path:
                save_restart_state(self._state_path, restarts, self._clock())
            self._exit(1)
        return decision
