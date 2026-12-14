"""Tests for the collector watchdog, stuck-job handling, and liveness probe."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from src.api.health.routes import evaluate_collector_liveness
from src.scheduler.watchdog import (
    EXIT,
    HOLD,
    OK,
    CollectorWatchdog,
    backoff_stall_seconds,
    evaluate_watchdog,
    load_restart_count,
)
from src.utils.connectivity import internet_reachable

STALL = 900


class TestEvaluateWatchdog:
    def test_ok_while_progressing_and_skips_probe(self):
        probe = MagicMock(return_value=True)
        d = evaluate_watchdog(now=1000, last_progress=500, stall_seconds=STALL,
                              authenticated=True, internet_check=probe)
        assert d.action == OK
        probe.assert_not_called()

    def test_exit_when_stalled_and_internet_up(self):
        d = evaluate_watchdog(now=2000, last_progress=1000, stall_seconds=STALL,
                              authenticated=True, internet_check=lambda: True)
        assert d.action == EXIT
        assert d.stalled_seconds == 1000

    def test_hold_when_stalled_and_internet_down(self):
        d = evaluate_watchdog(now=5000, last_progress=1000, stall_seconds=STALL,
                              authenticated=True, internet_check=lambda: False)
        assert d.action == HOLD
        assert "internet" in d.reason

    def test_hold_when_not_authenticated(self):
        probe = MagicMock(return_value=True)
        d = evaluate_watchdog(now=5000, last_progress=1000, stall_seconds=STALL,
                              authenticated=False, internet_check=probe)
        assert d.action == HOLD
        probe.assert_not_called()

    def test_disabled_when_threshold_zero(self):
        d = evaluate_watchdog(now=10**9, last_progress=0, stall_seconds=0,
                              authenticated=True, internet_check=lambda: True)
        assert d.action == OK

    def test_exactly_at_threshold_exits(self):
        d = evaluate_watchdog(now=1900, last_progress=1000, stall_seconds=STALL,
                              authenticated=True, internet_check=lambda: True)
        assert d.action == EXIT


class TestCollectorWatchdog:
    def _wd(self, last_progress, internet=True, auth=True, now=10_000):
        exit_func = MagicMock()
        wd = CollectorWatchdog(
            get_last_progress=lambda: last_progress,
            is_authenticated=auth if callable(auth) else (lambda: auth),
            internet_check=lambda: internet,
            stall_seconds=STALL,
            check_interval=60,
            exit_func=exit_func,
            clock=lambda: now,
        )
        return wd, exit_func

    def test_exits_nonzero_when_stalled_with_internet(self):
        wd, exit_func = self._wd(last_progress=0)
        assert wd.check_once().action == EXIT
        exit_func.assert_called_once_with(1)

    def test_does_not_exit_during_internet_outage(self):
        wd, exit_func = self._wd(last_progress=0, internet=False)
        assert wd.check_once().action == HOLD
        exit_func.assert_not_called()

    def test_does_not_exit_when_progressing(self):
        wd, exit_func = self._wd(last_progress=9_900)
        assert wd.check_once().action == OK
        exit_func.assert_not_called()

    def test_auth_lookup_error_assumes_authenticated(self):
        def broken():
            raise RuntimeError("db locked")

        wd, exit_func = self._wd(last_progress=0, auth=broken)
        assert wd.check_once().action == EXIT

    def test_on_tick_receives_decision(self):
        ticks = []
        wd = CollectorWatchdog(lambda: 9_999, lambda: True, lambda: True, STALL, 60,
                               on_tick=ticks.append, exit_func=MagicMock(), clock=lambda: 10_000)
        wd.check_once()
        assert ticks and ticks[0].action == OK

    def test_disabled_watchdog_starts_no_thread(self):
        wd = CollectorWatchdog(lambda: 0, lambda: True, lambda: True, 0, 60)
        wd.start()
        assert wd._thread is None


MAX_STALL = 4 * 3600


class TestRestartBackoff:
    """Consecutive restarts with no progress double the threshold, persisted across exits."""

    def _boot(self, state_path, progress, now):
        # Each "process" builds a fresh watchdog that reads the state file.
        exit_func = MagicMock()
        wd = CollectorWatchdog(
            get_last_progress=lambda: progress[0],
            is_authenticated=lambda: True,
            internet_check=lambda: True,
            stall_seconds=STALL,
            check_interval=60,
            exit_func=exit_func,
            clock=lambda: now[0],
            state_path=state_path,
            max_stall_seconds=MAX_STALL,
        )
        return wd, exit_func

    def test_threshold_doubles_across_consecutive_restarts(self, tmp_path):
        state = tmp_path / "wd.json"
        expected = [STALL, 2 * STALL, 4 * STALL, 8 * STALL]
        now = [0.0]
        for threshold in expected:
            progress = [now[0]]  # process start; no real progress follows
            wd, exit_func = self._boot(state, progress, now)
            assert wd.stall_seconds == threshold
            now[0] += threshold - 1
            assert wd.check_once().action == OK
            now[0] += 1
            assert wd.check_once().action == EXIT
            exit_func.assert_called_once_with(1)
        assert load_restart_count(state) == len(expected)

    def test_threshold_is_capped(self, tmp_path):
        state = tmp_path / "wd.json"
        state.write_text('{"consecutive_restarts": 50, "last_restart": 0}')
        wd, _ = self._boot(state, [0.0], [0.0])
        assert wd.stall_seconds == MAX_STALL
        assert backoff_stall_seconds(STALL, 10**6, MAX_STALL) == MAX_STALL
        assert backoff_stall_seconds(STALL, 3, MAX_STALL) == 8 * STALL

    def test_resets_after_progress(self, tmp_path):
        state = tmp_path / "wd.json"
        state.write_text('{"consecutive_restarts": 3, "last_restart": 0}')
        progress, now = [1000.0], [1000.0]
        wd, exit_func = self._boot(state, progress, now)
        assert wd.stall_seconds == 8 * STALL

        progress[0] = now[0] = 1030.0  # a collection succeeded
        assert wd.check_once().action == OK
        assert wd.restart_count == 0
        assert wd.stall_seconds == STALL
        assert load_restart_count(state) == 0

        now[0] += STALL  # stalls again: back to the base threshold
        assert wd.check_once().action == EXIT
        assert load_restart_count(state) == 1

    @pytest.mark.parametrize("content", [None, "", "{not json", "[]", '{"consecutive_restarts": "x"}',
                                         '{"consecutive_restarts": -4}', "null"])
    def test_missing_or_corrupt_state_counts_as_zero(self, tmp_path, content):
        state = tmp_path / "wd.json"
        if content is not None:
            state.write_text(content)
        assert load_restart_count(state) == 0
        now = [0.0]
        wd, exit_func = self._boot(state, [0.0], now)
        assert wd.stall_seconds == STALL
        now[0] = STALL
        assert wd.check_once().action == EXIT
        assert load_restart_count(state) == 1

    def test_unwritable_state_still_exits(self, tmp_path):
        state = tmp_path / "missing-dir" / "wd.json"
        wd, exit_func = self._boot(state, [0.0], [float(STALL)])
        assert wd.check_once().action == EXIT
        exit_func.assert_called_once_with(1)

    def test_no_backoff_without_state_path(self):
        wd = CollectorWatchdog(lambda: 0, lambda: True, lambda: True, STALL, 60,
                               exit_func=MagicMock(), clock=lambda: STALL)
        wd.check_once()
        assert wd.stall_seconds == STALL


class TestInternetReachable:
    def test_true_when_any_target_connects(self):
        with patch("src.utils.connectivity.socket.create_connection") as conn:
            conn.side_effect = [OSError("unreachable"), MagicMock()]
            assert internet_reachable([("10.255.255.1", 443), ("1.1.1.1", 443)], 0.1)

    def test_false_when_all_fail(self):
        with patch("src.utils.connectivity.socket.create_connection", side_effect=OSError):
            assert not internet_reachable([("a", 1), ("b", 2)], 0.1)


@pytest.fixture
def scheduler():
    with patch("src.scheduler.jobs.get_settings") as mock_settings, \
         patch("src.scheduler.jobs.internet_reachable", return_value=True):
        mock_settings.return_value = MagicMock(
            collection_interval_devices=30,
            collection_interval_network=60,
            notification_check_interval=60,
        )
        from src.scheduler.jobs import CollectorScheduler

        sched = CollectorScheduler()
        yield sched
        sched._executor.shutdown(wait=False)


class TestStuckJobs:
    def test_stuck_job_is_not_resubmitted_and_counts_as_failure(self, scheduler):
        release = threading.Event()
        calls = []

        def hang():
            calls.append(1)
            release.wait(10)
            return {"success": True}

        try:
            first = scheduler._run_with_timeout("network_collector", hang, timeout=0.2)
            assert first.get("timeout")
            second = scheduler._run_with_timeout("network_collector", hang, timeout=0.2)
            assert second.get("stuck") and not second.get("success")
            assert not second.get("skipped")  # callers record it as a failure
            assert len(calls) == 1  # never piled a second thread into the pool
        finally:
            release.set()

    def test_collector_runs_again_once_stuck_thread_finishes(self, scheduler):
        release = threading.Event()

        def hang():
            release.wait(10)
            return {"success": True}

        scheduler._run_with_timeout("device_collector", hang, timeout=0.1)
        release.set()
        time.sleep(0.2)
        result = scheduler._run_with_timeout("device_collector", lambda: {"success": True}, timeout=5)
        assert result == {"success": True}

    def test_refuses_resubmit_while_inflight_then_recovers(self, scheduler):
        release = threading.Event()
        calls = []

        def work():
            calls.append(1)
            if len(calls) == 1:
                release.wait(10)
            return {"success": True}

        try:
            assert scheduler._run_with_timeout("network_collector", work, timeout=0.1).get("timeout")
            stuck_future = scheduler._inflight["network_collector"]
            assert not stuck_future.done()

            for _ in range(3):
                result = scheduler._run_with_timeout("network_collector", work, timeout=5)
                assert result.get("stuck")
            assert len(calls) == 1
            assert scheduler._inflight["network_collector"] is stuck_future
        finally:
            release.set()

        stuck_future.result(timeout=5)
        result = scheduler._run_with_timeout("network_collector", work, timeout=5)
        assert result == {"success": True}
        assert len(calls) == 2
        assert "network_collector" not in scheduler._inflight

    def test_stuck_run_recorded_as_failure_by_collector(self, scheduler):
        stuck = {"success": False, "error": "Previous run stuck for 120s", "stuck": True}
        with patch.object(scheduler, "_run_with_timeout", return_value=stuck):
            scheduler._run_device_collector()
        assert scheduler._consecutive_failures["device_collector"] == 1


    def test_done_callback_tolerates_missing_start_time(self, caplog):
        from concurrent.futures import Future

        from src.scheduler.jobs import _log_stuck_run_finished

        f: Future = Future()
        with caplog.at_level("WARNING", logger="src.scheduler.jobs"):
            _log_stuck_run_finished("device_collector", f)
        assert "unknown time" in caplog.text

        f._eerovista_started = time.time() - 42  # type: ignore[attr-defined]
        caplog.clear()
        with caplog.at_level("WARNING", logger="src.scheduler.jobs"):
            _log_stuck_run_finished("device_collector", f)
        assert "after 42s" in caplog.text


class TestWatchdogProgress:
    def test_productive_run_updates_progress(self, scheduler):
        scheduler._last_progress = 0
        with patch.object(scheduler, "_run_with_timeout",
                          return_value={"success": True, "items_collected": 3}), \
             patch("src.scheduler.jobs.get_db_context"), \
             patch("src.scheduler.jobs.EeroClientWrapper"), \
             patch.object(scheduler, "_retry_auth_migrations_if_needed"), \
             patch("src.services.dns_service.update_dns_on_device_change"):
            scheduler._run_device_collector()
        assert scheduler._last_progress > 0

    def test_successful_empty_run_updates_progress_and_watchdog_stays_ok(self, scheduler):
        scheduler._last_progress = 0
        with patch.object(scheduler, "_run_with_timeout",
                          return_value={"success": True, "items_collected": 0}), \
             patch("src.scheduler.jobs.get_db_context"), \
             patch("src.scheduler.jobs.EeroClientWrapper"), \
             patch.object(scheduler, "_confirm_wan_outage"):
            scheduler._run_network_collector()
        assert scheduler._last_progress > 0

        exit_func = MagicMock()
        wd = CollectorWatchdog(
            get_last_progress=lambda: scheduler._last_progress,
            is_authenticated=lambda: True,
            internet_check=lambda: True,
            stall_seconds=STALL,
            check_interval=60,
            exit_func=exit_func,
            clock=lambda: scheduler._last_progress + STALL - 1,
        )
        assert wd.check_once().action == OK
        exit_func.assert_not_called()

    @pytest.mark.parametrize("result", [
        {"success": False, "error": "timeout", "timeout": True},
        {"success": False, "error": "API error"},
        {"success": False, "error": "Previous run stuck for 120s", "stuck": True},
        {"success": False, "skipped": True},
    ])
    def test_failed_or_timed_out_run_does_not_update_progress(self, scheduler, result):
        scheduler._last_progress = 0
        with patch.object(scheduler, "_run_with_timeout", return_value=result), \
             patch("src.scheduler.jobs.get_db_context"), \
             patch("src.scheduler.jobs.EeroClientWrapper"), \
             patch.object(scheduler, "_confirm_wan_outage"):
            scheduler._run_network_collector()
        assert scheduler._last_progress == 0

    def test_raising_run_does_not_update_progress(self, scheduler):
        scheduler._last_progress = 0
        with patch.object(scheduler, "_run_with_timeout", side_effect=RuntimeError("boom")), \
             patch.object(scheduler, "_confirm_wan_outage"):
            scheduler._run_device_collector()
            scheduler._run_network_collector()
        assert scheduler._last_progress == 0


class TestLiveness:
    def test_healthy_with_fresh_heartbeat(self):
        live = {"last_updated": 1000, "last_progress": 990, "watchdog": {"action": "ok"}}
        assert evaluate_collector_liveness(live, now=1010, web_uptime_seconds=50,
                                           stale_after_seconds=300, stall_seconds=STALL) == []

    def test_stale_heartbeat_unhealthy(self):
        live = {"last_updated": 1000, "last_progress": 1000}
        problems = evaluate_collector_liveness(live, now=1400, web_uptime_seconds=5000,
                                               stale_after_seconds=300, stall_seconds=STALL)
        assert any("stale" in p for p in problems)

    def test_long_stall_unhealthy_unless_holding(self):
        live = {"last_updated": 10_000, "last_progress": 10_000 - 3 * STALL,
                "watchdog": {"action": "ok"}}
        assert evaluate_collector_liveness(live, now=10_000, web_uptime_seconds=5000,
                                           stale_after_seconds=300, stall_seconds=STALL)
        live["watchdog"] = {"action": "hold"}
        assert evaluate_collector_liveness(live, now=10_000, web_uptime_seconds=5000,
                                           stale_after_seconds=300, stall_seconds=STALL) == []

    def test_long_stall_tolerated_up_to_backed_off_threshold(self):
        live = {"last_updated": 10_000, "last_progress": 10_000 - 3 * STALL,
                "watchdog": {"action": "ok", "stall_seconds": 4 * STALL}}
        assert evaluate_collector_liveness(live, now=10_000, web_uptime_seconds=5000,
                                           stale_after_seconds=300, stall_seconds=STALL) == []
        live["watchdog"]["stall_seconds"] = "garbage"
        assert evaluate_collector_liveness(live, now=10_000, web_uptime_seconds=5000,
                                           stale_after_seconds=300, stall_seconds=STALL)

    def test_missing_file_ok_during_startup_grace(self):
        assert evaluate_collector_liveness({}, now=0, web_uptime_seconds=30,
                                           stale_after_seconds=300, stall_seconds=STALL) == []
        assert evaluate_collector_liveness({}, now=0, web_uptime_seconds=3600,
                                           stale_after_seconds=300, stall_seconds=STALL)
