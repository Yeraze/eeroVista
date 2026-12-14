"""Background job scheduler using APScheduler."""

import json
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Callable, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.collectors import DataUsageCollector, DeviceCollector, NetworkCollector, RoutingCollector, SpeedtestCollector
from src.config import get_settings
from src.eero_client import EeroClientWrapper
from src.scheduler.watchdog import CollectorWatchdog, WatchdogDecision
from src.utils.connectivity import internet_reachable
from src.utils.database import get_db_context

logger = logging.getLogger(__name__)

# Default timeout for API operations (seconds)
DEFAULT_COLLECTOR_TIMEOUT = 60


class CollectorScheduler:
    """Manages scheduled data collection tasks."""

    def __init__(self):
        """Initialize scheduler."""
        self.scheduler: Optional[AsyncIOScheduler] = None
        self.settings = get_settings()
        self._migrations_retried = False  # Track if we've retried auth-dependent migrations
        self._mqtt_publisher = None  # Initialized on start if MQTT enabled
        self._consecutive_failures = {
            "device_collector": 0,
            "network_collector": 0,
            "data_usage_collector": 0,
            "speedtest_collector": 0,
            "routing_collector": 0,
            "notification_checker": 0,
        }
        self._max_consecutive_failures = 3  # Threshold for health alerts
        # Use 8 workers (2x collectors) for resilience if threads hang
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="collector")
        # Explicit initialization for all collectors
        self._running_collectors: dict[str, bool] = {
            "device_collector": False,
            "network_collector": False,
            "data_usage_collector": False,
            "speedtest_collector": False,
            "routing_collector": False,
            "notification_checker": False,
        }
        self._lock = threading.Lock()
        # Futures whose thread outlived its timeout; a collector with a stuck
        # future is not resubmitted, so it can hold at most one pool worker.
        self._inflight: dict[str, Future] = {}
        # Last time a device/network collection actually returned data. Starts at
        # init so the watchdog gives a full stall window after startup.
        self._last_progress = time.time()
        self._watchdog: Optional[CollectorWatchdog] = None
        self._last_watchdog_decision: Optional[WatchdogDecision] = None

    def start(self) -> None:
        """Start the scheduler and add collection jobs."""
        if self.scheduler and self.scheduler.running:
            logger.warning("Scheduler already running")
            return

        logger.info("Starting collector scheduler")
        self.scheduler = AsyncIOScheduler()

        # Add collection jobs using configured intervals
        device_interval = self.settings.collection_interval_devices
        network_interval = self.settings.collection_interval_network

        # Device collector
        self.scheduler.add_job(
            func=self._run_device_collector,
            trigger=IntervalTrigger(seconds=device_interval),
            id="device_collector",
            name="Device Collector",
            replace_existing=True,
        )

        # Data usage collector (server-computed bandwidth totals)
        # eero updates hourly buckets once per hour; run at :05 past to
        # ensure the previous hour's data has landed.
        self.scheduler.add_job(
            func=self._run_data_usage_collector,
            trigger=CronTrigger(minute=5),
            id="data_usage_collector",
            name="Data Usage Collector",
            replace_existing=True,
        )

        # Network collector
        self.scheduler.add_job(
            func=self._run_network_collector,
            trigger=IntervalTrigger(seconds=network_interval),
            id="network_collector",
            name="Network Collector",
            replace_existing=True,
        )

        # Speedtest collector - use network interval
        # (passive collection, won't trigger tests)
        self.scheduler.add_job(
            func=self._run_speedtest_collector,
            trigger=IntervalTrigger(seconds=network_interval),
            id="speedtest_collector",
            name="Speedtest Collector",
            replace_existing=True,
        )

        # Routing collector - run hourly (reservations/forwards change infrequently)
        routing_interval = 3600  # 1 hour
        self.scheduler.add_job(
            func=self._run_routing_collector,
            trigger=IntervalTrigger(seconds=routing_interval),
            id="routing_collector",
            name="Routing Collector",
            replace_existing=True,
        )

        # Notification checker - always registered, reads URLs from DB per-run
        notification_interval = self.settings.notification_check_interval
        self.scheduler.add_job(
            func=self._run_notification_checker,
            trigger=IntervalTrigger(seconds=notification_interval),
            id="notification_checker",
            name="Notification Checker",
            replace_existing=True,
        )
        logger.info(f"Notification checker registered: {notification_interval}s interval")

        # Database cleanup - run daily at 3 AM to remove old records
        self.scheduler.add_job(
            func=self._run_database_cleanup,
            trigger=CronTrigger(hour=3, minute=0),
            id="database_cleanup",
            name="Database Cleanup",
            replace_existing=True,
        )

        # MQTT publisher (if enabled)
        if self.settings.mqtt_enabled:
            self._init_mqtt()
            mqtt_interval = self.settings.mqtt_publish_interval
            self.scheduler.add_job(
                func=self._run_mqtt_publisher,
                trigger=IntervalTrigger(seconds=mqtt_interval),
                id="mqtt_publisher",
                name="MQTT Publisher",
                replace_existing=True,
            )
            self._consecutive_failures["mqtt_publisher"] = 0
            self._running_collectors["mqtt_publisher"] = False
            logger.info(f"MQTT publisher registered: {mqtt_interval}s interval")

        # Poll for trigger file (lets web workers request immediate collection)
        self.scheduler.add_job(
            func=self._check_trigger_file,
            trigger=IntervalTrigger(seconds=10),
            id="trigger_check",
            name="Trigger File Check",
            replace_existing=True,
        )

        # Start the scheduler
        self.scheduler.start()

        # Watchdog runs in its own thread so it works even if the scheduler or
        # the collector pool is wedged.
        self._watchdog = CollectorWatchdog(
            get_last_progress=lambda: self._last_progress,
            is_authenticated=_is_eero_authenticated,
            internet_check=internet_reachable,
            stall_seconds=self.settings.collector_watchdog_stall_seconds,
            check_interval=self.settings.collector_watchdog_check_interval,
            on_tick=self._on_watchdog_tick,
            state_path=_get_watchdog_state_path(),
            max_stall_seconds=self.settings.collector_watchdog_max_stall_seconds,
        )
        self._watchdog.start()
        logger.info(
            f"Scheduler started - device collector: {device_interval}s, "
            f"network/speedtest collectors: {network_interval}s, "
            f"routing collector: {routing_interval}s, "
            f"database cleanup: daily at 3:00 AM"
        )

        # Run collectors immediately on startup
        logger.info("Running initial data collection...")
        self._run_device_collector()
        self._run_data_usage_collector()
        self._run_network_collector()
        self._run_speedtest_collector()
        self._run_routing_collector()

    def _run_with_timeout(
        self,
        collector_id: str,
        func: Callable[[], dict],
        timeout: int = DEFAULT_COLLECTOR_TIMEOUT
    ) -> dict:
        """Run a collector function with timeout protection.

        This prevents collectors from hanging indefinitely if the eero API
        times out or becomes unresponsive. If a collector is already running,
        the new invocation is skipped to prevent job pileup.

        Note: Python's ThreadPoolExecutor.cancel() only prevents tasks from
        starting, it cannot interrupt running threads. If a timeout occurs,
        the thread may continue running in the background until completion.
        The running state tracking prevents new invocations from piling up.

        Args:
            collector_id: Unique identifier for the collector
            func: The collector function to run (must return dict)
            timeout: Maximum seconds to wait (default: 60)

        Returns:
            dict with success status and any error information
        """
        # Check if this collector is already running
        with self._lock:
            stuck = self._inflight.get(collector_id)
            if stuck is not None and not stuck.done():
                stuck_for = int(time.time() - getattr(stuck, "_eerovista_started", time.time()))
                logger.error(
                    f"{collector_id} not started - previous run still stuck after {stuck_for}s "
                    f"(thread cannot be interrupted). Counting as failure."
                )
                return {
                    "success": False,
                    "error": f"Previous run stuck for {stuck_for}s",
                    "stuck": True,
                }
            self._inflight.pop(collector_id, None)
            if self._running_collectors.get(collector_id, False):
                logger.warning(
                    f"{collector_id} skipped - previous run still in progress. "
                    f"This may indicate the eero API is slow or unresponsive."
                )
                return {
                    "success": False,
                    "error": "Previous run still in progress",
                    "skipped": True,
                }
            self._running_collectors[collector_id] = True

        try:
            # Submit the work to the thread pool with timeout
            future = self._executor.submit(func)
            future._eerovista_started = time.time()  # type: ignore[attr-defined]
            try:
                result = future.result(timeout=timeout)
                return result
            except FuturesTimeoutError:
                logger.error(
                    f"{collector_id} TIMEOUT after {timeout}s - "
                    f"eero API may be unresponsive. Thread may continue in background."
                )
                # cancel() only prevents queued tasks from starting; it cannot
                # stop a running thread. Track it so we don't pile up more.
                if not future.cancel():
                    with self._lock:
                        self._inflight[collector_id] = future
                    future.add_done_callback(
                        lambda f, cid=collector_id: _log_stuck_run_finished(cid, f)
                    )
                return {
                    "success": False,
                    "error": f"Operation timed out after {timeout} seconds",
                    "timeout": True,
                }
        finally:
            # Always clear the running flag so next scheduled run can proceed
            with self._lock:
                self._running_collectors[collector_id] = False

    def stop(self) -> None:
        """Stop the scheduler and cleanup resources."""
        if self._watchdog:
            self._watchdog.stop()

        if self.scheduler and self.scheduler.running:
            logger.info("Stopping collector scheduler")
            self.scheduler.shutdown()
            self.scheduler = None

        # Disconnect MQTT client
        if self._mqtt_publisher:
            logger.info("Disconnecting MQTT client")
            self._mqtt_publisher.stop()

        # Shutdown the thread pool executor, waiting for in-flight operations
        # to complete to avoid data corruption from interrupted transactions
        if hasattr(self, '_executor'):
            logger.info("Shutting down collector thread pool (waiting for in-flight tasks)")
            self._executor.shutdown(wait=True)

    def run_all_collectors_now(self) -> None:
        """Trigger immediate collection run for all collectors."""
        logger.info("Running all collectors immediately")
        self._run_device_collector()
        self._run_data_usage_collector()
        self._run_network_collector()
        self._run_speedtest_collector()
        self._run_routing_collector()

    def _run_device_collector(self) -> None:
        """Run the device collector with timeout protection."""
        collector_id = "device_collector"

        def _do_collect():
            with get_db_context() as db:
                client = EeroClientWrapper(db)
                collector = DeviceCollector(db, client)
                return collector.run()

        try:
            result = self._run_with_timeout(collector_id, _do_collect)

            if result.get("skipped"):
                # Don't record as failure if skipped due to already running
                return

            if result.get("success"):
                logger.info(
                    f"Device collection complete: {result.get('items_collected')} devices"
                )
                self._record_progress(result)
                self._record_success(collector_id)

                # Only run side effects if collection completed successfully (not timed out)
                # These run outside the timeout wrapper to avoid background execution on timeout
                with get_db_context() as db:
                    client = EeroClientWrapper(db)
                    # Retry auth-dependent migrations after first successful authentication
                    self._retry_auth_migrations_if_needed(client)

                # Update DNS hosts file after successful device collection
                try:
                    from src.services.dns_service import update_dns_on_device_change
                    update_dns_on_device_change()
                except Exception as dns_error:
                    logger.error(f"DNS update failed: {dns_error}", exc_info=True)
            else:
                error = result.get('error', 'Unknown error')
                if result.get("timeout"):
                    logger.error(f"Device collection timed out: {error}")
                else:
                    logger.error(f"Device collection failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Device collector error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _run_data_usage_collector(self) -> None:
        """Run the data usage collector with timeout protection."""
        collector_id = "data_usage_collector"

        def _do_collect():
            with get_db_context() as db:
                client = EeroClientWrapper(db)
                collector = DataUsageCollector(db, client)
                return collector.run()

        try:
            result = self._run_with_timeout(collector_id, _do_collect)

            if result.get("skipped"):
                return

            if result.get("success"):
                logger.info(
                    f"Data usage collection complete: {result.get('items_collected', 0)} networks"
                )
                self._record_success(collector_id)
            else:
                error = result.get('error', 'Unknown error')
                if result.get("timeout"):
                    logger.error(f"Data usage collection timed out: {error}")
                else:
                    logger.error(f"Data usage collection failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Data usage collector error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _run_network_collector(self) -> None:
        """Run the network collector with timeout protection."""
        collector_id = "network_collector"

        def _do_collect():
            with get_db_context() as db:
                client = EeroClientWrapper(db)
                collector = NetworkCollector(db, client)
                return collector.run()

        try:
            result = self._run_with_timeout(collector_id, _do_collect)

            if result.get("skipped"):
                return

            if result.get("success"):
                logger.info("Network collection complete")
                self._record_progress(result)
                self._record_success(collector_id)
            else:
                error = result.get('error', 'Unknown error')
                if result.get("timeout"):
                    logger.error(f"Network collection timed out: {error}")
                else:
                    logger.error(f"Network collection failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Network collector error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))
            result = {"success": False, "error": str(e)}

        if not _is_productive(result):
            self._confirm_wan_outage(result)

    def _confirm_wan_outage(self, result: dict) -> None:
        """After a network collection that returned no data, decide whether it was a WAN outage.

        A collector timeout or API error is NOT an outage by itself. Only when an
        independent connectivity check also fails is an offline reading recorded.
        """
        reason = result.get("error") or "no data returned"
        try:
            if internet_reachable():
                logger.warning(
                    f"Network collection returned no data ({reason}) but internet is reachable - "
                    f"treating as collector/API failure, not a WAN outage"
                )
                return

            from src.services.isp_reliability_service import record_confirmed_wan_outage

            with get_db_context() as db:
                networks = record_confirmed_wan_outage(db)
            logger.warning(
                f"WAN outage confirmed by connectivity check ({reason}); "
                f"recorded offline reading for: {', '.join(networks) or 'none'}"
            )
        except Exception as e:
            logger.error(f"Failed to evaluate WAN outage: {e}", exc_info=True)

    def _run_speedtest_collector(self) -> None:
        """Run the speedtest collector with timeout protection."""
        collector_id = "speedtest_collector"

        def _do_collect():
            with get_db_context() as db:
                client = EeroClientWrapper(db)
                collector = SpeedtestCollector(db, client)
                return collector.run()

        try:
            result = self._run_with_timeout(collector_id, _do_collect)

            if result.get("skipped"):
                return

            if result.get("success"):
                items = result.get("items_collected", 0)
                if items > 0:
                    logger.info(f"Speedtest collection complete: {items} new results")
                self._record_success(collector_id)
            else:
                error = result.get('error', 'Unknown error')
                if result.get("timeout"):
                    logger.error(f"Speedtest collection timed out: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Speedtest collector error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _run_routing_collector(self) -> None:
        """Run the routing collector with timeout protection."""
        collector_id = "routing_collector"

        def _do_collect():
            with get_db_context() as db:
                client = EeroClientWrapper(db)
                collector = RoutingCollector(db, client)
                return collector.run()

        try:
            result = self._run_with_timeout(collector_id, _do_collect)

            if result.get("skipped"):
                return

            if result.get("success"):
                logger.info(
                    f"Routing collection complete: "
                    f"{result.get('reservations_added', 0)} reservations added, "
                    f"{result.get('reservations_updated', 0)} updated, "
                    f"{result.get('forwards_added', 0)} forwards added, "
                    f"{result.get('forwards_updated', 0)} updated"
                )
                self._record_success(collector_id)
            else:
                error = result.get('error', 'Unknown error')
                if result.get("timeout"):
                    logger.error(f"Routing collection timed out: {error}")
                else:
                    logger.error(f"Routing collection failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Routing collector error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _run_notification_checker(self) -> None:
        """Run the notification checker with timeout protection."""
        collector_id = "notification_checker"

        def _do_check():
            from src.api.notifications import get_apprise_urls
            from src.services.notification_service import NotificationService
            with get_db_context() as db:
                urls = get_apprise_urls(db)
                if not urls:
                    return {"success": True, "rules_checked": 0, "notifications_sent": 0}
                service = NotificationService(db, apprise_urls=urls)
                return service.check_all_rules()

        try:
            result = self._run_with_timeout(collector_id, _do_check, timeout=30)

            if result.get("skipped"):
                return

            if result.get("success"):
                sent = result.get("notifications_sent", 0)
                if sent > 0:
                    logger.info(
                        f"Notification check complete: {result.get('rules_checked', 0)} rules checked, "
                        f"{sent} notification(s) sent"
                    )
                self._record_success(collector_id)
            else:
                error = result.get("error", "Unknown error")
                logger.error(f"Notification check failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"Notification checker error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _init_mqtt(self) -> None:
        """Initialize MQTT client and publisher."""
        from src.mqtt.client import MQTTClient
        from src.mqtt.publisher import MQTTPublisher

        mqtt_client = MQTTClient(self.settings)
        self._mqtt_publisher = MQTTPublisher(mqtt_client, self.settings)
        logger.info(
            f"MQTT initialized: broker={self.settings.mqtt_broker}:{self.settings.mqtt_port}"
        )

    def _run_mqtt_publisher(self) -> None:
        """Run the MQTT publisher with timeout protection."""
        if not self._mqtt_publisher:
            return

        collector_id = "mqtt_publisher"

        def _do_publish():
            with get_db_context() as db:
                return self._mqtt_publisher.publish(db)

        try:
            result = self._run_with_timeout(collector_id, _do_publish, timeout=30)

            if result.get("skipped"):
                return

            if result.get("success"):
                items = result.get("items_published", 0)
                if items > 0:
                    logger.debug(f"MQTT publish complete: {items} messages")
                self._record_success(collector_id)
            else:
                error = result.get("error", "Unknown error")
                logger.error(f"MQTT publish failed: {error}")
                self._record_failure(collector_id, error)

        except Exception as e:
            logger.error(f"MQTT publisher error: {e}", exc_info=True)
            self._record_failure(collector_id, str(e))

    def _run_database_cleanup(self) -> None:
        """Run database cleanup to remove old records."""
        try:
            from src.config import get_settings
            from src.utils.cleanup import run_all_cleanup_tasks

            settings = get_settings()

            with get_db_context() as db:
                # Use configured retention days
                result = run_all_cleanup_tasks(db, retention_days=settings.data_retention_raw_days)

                if result.get("success"):
                    logger.info(
                        f"Database cleanup complete: "
                        f"{result.get('total_records_deleted', 0)} records deleted"
                    )
                else:
                    logger.error("Database cleanup failed")

        except Exception as e:
            logger.error(f"Database cleanup error: {e}", exc_info=True)

    def _retry_auth_migrations_if_needed(self, eero_client) -> None:
        """Retry auth-dependent migrations if not already done and client is authenticated.

        Args:
            eero_client: EeroClientWrapper instance
        """
        if self._migrations_retried:
            return

        if not eero_client.is_authenticated():
            return

        from src.migrations.runner import has_pending_auth_migrations, retry_auth_migrations

        if has_pending_auth_migrations():
            logger.info("Authenticated - retrying pending migrations")
            retry_auth_migrations(eero_client)
            self._migrations_retried = True

    def _record_progress(self, result: dict) -> None:
        """Mark watchdog progress for any successful collection, even an empty one.

        Requiring items_collected > 0 here would make the watchdog restart-loop
        accounts whose successful runs legitimately return nothing. Hung, timed-out,
        stuck, and failed runs never report success, so they still don't count.
        """
        if result.get("success"):
            self._last_progress = time.time()

    def _on_watchdog_tick(self, decision: WatchdogDecision) -> None:
        self._last_watchdog_decision = decision
        # Also serves as a heartbeat: the health file stays fresh while the
        # process is alive, even if every collector is failing.
        self._write_health_file()

    def _write_health_file(self) -> None:
        """Write collector health status to a file for cross-process visibility."""
        import os
        import tempfile
        try:
            health_path = _get_health_file_path()
            data: dict = self.get_health_status()
            data["_last_updated"] = int(time.time())
            data["_last_progress"] = int(self._last_progress)
            if self._last_watchdog_decision is not None:
                data["_watchdog"] = {
                    "action": self._last_watchdog_decision.action,
                    "reason": self._last_watchdog_decision.reason,
                }
                if self._watchdog is not None:
                    data["_watchdog"]["stall_seconds"] = self._watchdog.stall_seconds
            fd, tmp = tempfile.mkstemp(dir=health_path.parent, suffix=".tmp")
            try:
                os.write(fd, json.dumps(data).encode())
                os.close(fd)
                os.replace(tmp, health_path)
            except Exception:
                os.close(fd)
                os.unlink(tmp)
        except Exception:
            pass

    def _check_trigger_file(self) -> None:
        """Check for a trigger file requesting immediate collection."""
        trigger_path = _get_trigger_file_path()
        if trigger_path.exists():
            try:
                trigger_path.unlink()
                logger.info("Trigger file detected — running all collectors now")
                self.run_all_collectors_now()
            except Exception as e:
                logger.error(f"Failed to process collector trigger: {e}")

    def _record_success(self, collector_id: str) -> None:
        """Record successful collector run and reset failure counter.

        Args:
            collector_id: The collector identifier
        """
        if collector_id in self._consecutive_failures:
            # Reset consecutive failure count on success
            previous_failures = self._consecutive_failures[collector_id]
            self._consecutive_failures[collector_id] = 0

            # Log recovery if there were previous failures
            if previous_failures > 0:
                logger.info(
                    f"{collector_id} recovered after {previous_failures} consecutive failure(s)"
                )
        self._write_health_file()

    def _record_failure(self, collector_id: str, error_msg: str) -> None:
        """Record collector failure and check health status.

        Args:
            collector_id: The collector identifier
            error_msg: The error message from the failure
        """
        if collector_id not in self._consecutive_failures:
            self._consecutive_failures[collector_id] = 0

        self._consecutive_failures[collector_id] += 1
        failure_count = self._consecutive_failures[collector_id]

        logger.warning(
            f"{collector_id} failed {failure_count} consecutive time(s): {error_msg}"
        )

        # Alert on reaching threshold
        if failure_count == self._max_consecutive_failures:
            logger.error(
                f"HEALTH ALERT: {collector_id} has failed {failure_count} consecutive times! "
                f"Collector may be stuck. Last error: {error_msg}"
            )
        elif failure_count > self._max_consecutive_failures:
            # Log periodic reminders for prolonged failures
            if failure_count % 5 == 0:
                logger.error(
                    f"HEALTH ALERT: {collector_id} still failing after {failure_count} attempts"
                )
        self._write_health_file()

    def get_health_status(self) -> dict:
        """Get current health status of all collectors.

        Returns:
            dict with health status for each collector
        """
        status = {}
        with self._lock:
            running_collectors = dict(self._running_collectors)

        for collector_id, failures in self._consecutive_failures.items():
            is_running = running_collectors.get(collector_id, False)
            # Health is based on failure count only - running is a normal state
            is_healthy = failures < self._max_consecutive_failures

            if failures == 0:
                collector_status = "healthy"
            elif failures < self._max_consecutive_failures:
                collector_status = "degraded"
            elif failures < self._max_consecutive_failures * 2:
                collector_status = "critical"
            else:
                collector_status = "failed"

            status[collector_id] = {
                "healthy": is_healthy,
                "consecutive_failures": failures,
                "currently_running": is_running,
                "status": collector_status
            }
        return status


def _is_productive(result: dict) -> bool:
    """True if a collector run actually retrieved data from the eero API.

    Used to decide whether to probe for a WAN outage, not for watchdog progress.

    Collectors report success=True even when the eero client swallowed an API
    error and returned nothing, so success alone doesn't prove the API works.
    """
    return bool(result.get("success")) and (result.get("items_collected") or 0) > 0


def _is_eero_authenticated() -> bool:
    from src.eero_client.auth import AuthManager

    with get_db_context() as db:
        return AuthManager(db).is_authenticated()


# Global scheduler instance
_scheduler: Optional[CollectorScheduler] = None


def get_scheduler() -> CollectorScheduler:
    """Get or create the global scheduler instance."""
    global _scheduler
    if _scheduler is None:
        _scheduler = CollectorScheduler()
    return _scheduler


def _log_stuck_run_finished(collector_id: str, future: Future) -> None:
    started = getattr(future, "_eerovista_started", None)
    elapsed = f"{int(time.time() - started)}s" if started is not None else "an unknown time"
    logger.warning(f"{collector_id} stuck run finally finished after {elapsed}")


def _get_data_dir() -> Path:
    settings = get_settings()
    return Path(settings.database_path).parent


def _get_health_file_path() -> Path:
    return _get_data_dir() / ".collector_health.json"


def _get_watchdog_state_path() -> Path:
    return _get_data_dir() / ".collector_watchdog_state.json"


def _get_trigger_file_path() -> Path:
    return _get_data_dir() / ".collector_trigger"


# The collector process rewrites the health file at least every
# collector_watchdog_check_interval; older than this means it's dead or wedged.
HEALTH_FILE_STALE_SECONDS = 300


def read_collector_liveness() -> dict:
    """Read collector process liveness metadata from the shared health file.

    Returns {} if the file is missing/corrupt, else a dict with
    last_updated, last_progress (epoch seconds) and watchdog (last decision).
    """
    try:
        data = json.loads(_get_health_file_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return {
        "last_updated": data.get("_last_updated"),
        "last_progress": data.get("_last_progress"),
        "watchdog": data.get("_watchdog"),
    }


def read_collector_health() -> dict:
    """Read collector health status from the shared file.

    Used by web workers to get health from the dedicated collector process.
    Returns empty dict if file is missing/corrupt, or marks all collectors
    as unhealthy if the file is stale (>5 min old).
    """
    import time
    health_path = _get_health_file_path()
    try:
        data = json.loads(health_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    last_updated = data.get("_last_updated")
    # Drop metadata keys so callers only see per-collector entries
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    if last_updated and (time.time() - last_updated) > HEALTH_FILE_STALE_SECONDS:
        for v in data.values():
            if isinstance(v, dict):
                v["healthy"] = False
                v["status"] = "stale"
    return data


def trigger_collector_run() -> None:
    """Signal the collector process to run all collectors immediately."""
    trigger_path = _get_trigger_file_path()
    try:
        trigger_path.touch()
    except OSError:
        logger.error("Failed to write collector trigger file")
