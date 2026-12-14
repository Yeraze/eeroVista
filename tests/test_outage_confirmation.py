"""A collector timeout/error must not be logged as a WAN outage unless an
independent connectivity check confirms the internet is down."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.models.database import Base, NetworkMetric
from src.services.isp_reliability_service import (
    detect_outages,
    get_uptime_stats,
    record_confirmed_wan_outage,
)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _add(db, minutes_ago, status="online", name="net"):
    db.add(
        NetworkMetric(
            network_name=name,
            timestamp=datetime.now(UTC) - timedelta(minutes=minutes_ago),
            wan_status=status,
        )
    )


def _readings_with_collector_stall(db):
    """1-min readings with an 18-minute hole (collector hung on the eero API)."""
    for m in (40, 39, 38, 37, 36):
        _add(db, m)
    for m in (18, 17, 16, 15):
        _add(db, m)
    db.commit()


class TestGapIsNotAnOutage:
    def test_collector_stall_gap_not_reported_as_outage(self, db_session):
        _readings_with_collector_stall(db_session)
        assert detect_outages(db_session, "net", days=1, infer_from_gaps=False) == []

    def test_default_comes_from_settings_and_is_off(self, db_session, monkeypatch):
        monkeypatch.delenv("OUTAGE_INFER_FROM_GAPS", raising=False)
        _readings_with_collector_stall(db_session)
        assert detect_outages(db_session, "net", days=1) == []

    def test_gap_does_not_reduce_uptime(self, db_session, monkeypatch):
        monkeypatch.delenv("OUTAGE_INFER_FROM_GAPS", raising=False)
        _readings_with_collector_stall(db_session)
        stats = get_uptime_stats(db_session, "net")
        assert stats["uptime_24h_pct"] == 100.0
        assert stats["total_outages_30d"] == 0

    def test_legacy_setting_restores_gap_outages(self, db_session, monkeypatch):
        monkeypatch.setenv("OUTAGE_INFER_FROM_GAPS", "true")
        _readings_with_collector_stall(db_session)
        outages = detect_outages(db_session, "net", days=1)
        assert [o["type"] for o in outages] == ["gap"]

    def test_eero_reported_offline_is_still_an_outage(self, db_session):
        _add(db_session, 10, "online")
        _add(db_session, 9, "offline")
        _add(db_session, 8, "offline")
        _add(db_session, 7, "online")
        db_session.commit()
        outages = detect_outages(db_session, "net", days=1, infer_from_gaps=False)
        assert len(outages) == 1
        assert outages[0]["type"] == "status"


class TestRecordConfirmedOutage:
    def test_single_network_gets_offline_reading(self, db_session):
        _add(db_session, 5, name="home")
        _add(db_session, 4, name="home")
        _add(db_session, 60 * 48, name="old")  # outside lookback
        db_session.commit()

        names = record_confirmed_wan_outage(db_session)

        assert names == ["home"]
        offline = db_session.query(NetworkMetric).filter_by(wan_status="offline").all()
        assert [m.network_name for m in offline] == ["home"]

    def test_multiple_networks_record_nothing(self, db_session, caplog):
        _add(db_session, 5, name="home")
        _add(db_session, 4, name="cabin")
        db_session.commit()

        with caplog.at_level("WARNING"):
            names = record_confirmed_wan_outage(db_session)

        assert names == []
        assert db_session.query(NetworkMetric).filter_by(wan_status="offline").count() == 0
        assert "eero API-reported WAN status" in caplog.text

    def test_no_recent_networks_records_nothing(self, db_session):
        _add(db_session, 60 * 48, name="old")
        db_session.commit()
        assert record_confirmed_wan_outage(db_session) == []
        assert db_session.query(NetworkMetric).filter_by(wan_status="offline").count() == 0

    def test_confirmed_readings_become_status_outage(self, db_session):
        _add(db_session, 5)
        db_session.commit()
        record_confirmed_wan_outage(db_session)
        outages = detect_outages(db_session, "net", days=1, infer_from_gaps=False)
        assert len(outages) == 1
        assert outages[0]["type"] == "status"
        assert outages[0].get("ongoing") is True


@pytest.fixture
def scheduler():
    with patch("src.scheduler.jobs.get_settings") as mock_settings:
        mock_settings.return_value = MagicMock(
            collection_interval_devices=30,
            collection_interval_network=60,
            notification_check_interval=60,
        )
        from src.scheduler.jobs import CollectorScheduler

        sched = CollectorScheduler()
        yield sched
        sched._executor.shutdown(wait=False)


class TestSchedulerOutageDecision:
    @pytest.mark.parametrize(
        "result",
        [
            {"success": False, "error": "Operation timed out after 60 seconds", "timeout": True},
            {"success": False, "error": "Previous run stuck for 120s", "stuck": True},
            {"success": False, "error": "ReadTimeout"},
            {"success": True, "items_collected": 0, "errors": 1},  # client swallowed API error
        ],
    )
    def test_collector_failure_with_internet_up_is_not_outage(self, scheduler, result):
        with patch.object(scheduler, "_run_with_timeout", return_value=result), \
             patch("src.scheduler.jobs.internet_reachable", return_value=True) as probe, \
             patch("src.services.isp_reliability_service.record_confirmed_wan_outage") as record:
            scheduler._run_network_collector()
        probe.assert_called_once()
        record.assert_not_called()

    def test_collector_failure_with_internet_down_records_outage(self, scheduler):
        result = {"success": False, "error": "timed out", "timeout": True}
        with patch.object(scheduler, "_run_with_timeout", return_value=result), \
             patch("src.scheduler.jobs.internet_reachable", return_value=False), \
             patch("src.scheduler.jobs.get_db_context") as ctx, \
             patch(
                 "src.services.isp_reliability_service.record_confirmed_wan_outage",
                 return_value=["net"],
             ) as record:
            ctx.return_value.__enter__.return_value = MagicMock()
            scheduler._run_network_collector()
        record.assert_called_once()

    def test_productive_run_skips_probe(self, scheduler):
        result = {"success": True, "items_collected": 1}
        with patch.object(scheduler, "_run_with_timeout", return_value=result), \
             patch("src.scheduler.jobs.internet_reachable") as probe:
            scheduler._run_network_collector()
        probe.assert_not_called()

    def test_skipped_run_skips_probe(self, scheduler):
        with patch.object(scheduler, "_run_with_timeout", return_value={"skipped": True}), \
             patch("src.scheduler.jobs.internet_reachable") as probe:
            scheduler._run_network_collector()
        probe.assert_not_called()
