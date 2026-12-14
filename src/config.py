"""Configuration management for eeroVista."""

import logging
import os
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings

from src import __version__

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Application
    app_name: str = "eeroVista"
    version: str = __version__
    debug: bool = False

    # Database
    database_path: str = "/data/eerovista.db"

    # Timezone for date/time display and daily bandwidth aggregation
    # Use IANA timezone names (e.g., "America/Los_Angeles", "America/New_York", "Europe/London")
    # Supports both TZ (standard) and TIMEZONE environment variables, with TZ taking precedence
    # Defaults to UTC if not specified
    timezone: str = os.getenv("TZ", "UTC")

    # Collection intervals (seconds)
    collection_interval_devices: int = 30
    collection_interval_network: int = 60

    # Data retention (days)
    data_retention_raw_days: int = 7
    data_retention_hourly_days: int = 30
    data_retention_daily_days: int = 365

    # Logging
    log_level: str = "INFO"

    # Eero authentication (optional - normally stored in database)
    eero_session_token: Optional[str] = None

    # Encryption key for storing sensitive data (auto-generated if not provided)
    encryption_key: Optional[str] = None

    # Offline detection
    # Number of consecutive offline readings required before triggering an offline notification.
    # Higher values reduce false positives from brief API glitches or collection failures.
    # With a 30s collection interval: 3 = ~90s before declaring offline, 5 = ~150s.
    offline_consecutive_threshold: int = 3

    # Minimum duration in seconds the device/node must have consecutive offline readings
    # before triggering a notification. Prevents flapping when glitchy records accumulate
    # quickly but over a short time window.
    offline_min_duration_seconds: int = 90

    # Notifications
    notification_check_interval: int = 60  # seconds between notification checks

    # eero cloud API HTTP timeouts (seconds). eero-client sets none, so without
    # these a stalled request blocks a collector thread until the kernel drops
    # the TCP connection (~15+ minutes).
    eero_api_connect_timeout: float = 5.0
    eero_api_read_timeout: float = 20.0

    # Collector watchdog: exit the collector process (supervisord restarts it)
    # when no device/network collection has succeeded for this many seconds
    # while the host still has internet connectivity. 0 disables the watchdog.
    collector_watchdog_stall_seconds: int = 900
    collector_watchdog_check_interval: int = 60
    # Each consecutive watchdog restart without progress in between doubles the
    # stall threshold, up to this many seconds (e.g. eero's cloud is down).
    collector_watchdog_max_stall_seconds: int = 14400
    # Comma-separated host:port targets for the independent connectivity check.
    # Internet is considered up if any one accepts a TCP connection.
    connectivity_check_hosts: str = "1.1.1.1:443,8.8.8.8:443"
    connectivity_check_timeout: float = 3.0

    # Legacy behavior: treat any gap in network readings as a WAN outage.
    # Disabled by default because collector stalls (not WAN loss) also produce
    # gaps. Real outages are recorded as offline readings when the independent
    # connectivity check confirms the internet is down.
    outage_infer_from_gaps: bool = False

    # MQTT (Home Assistant integration) - disabled by default
    mqtt_enabled: bool = False
    mqtt_broker: str = "localhost"
    mqtt_port: int = 1883
    mqtt_username: Optional[str] = None
    mqtt_password: Optional[str] = None
    mqtt_topic_prefix: str = "eerovista"
    mqtt_discovery_prefix: str = "homeassistant"
    mqtt_client_id: str = "eerovista"
    mqtt_publish_interval: int = 60  # seconds between MQTT publishes
    mqtt_qos: int = 1  # 0=at most once, 1=at least once, 2=exactly once
    mqtt_retain: bool = True  # retain messages for HA discovery

    # MCP server (Model Context Protocol) - read-only query API for AI agents
    # Exposes a curated set of network-status tools over Streamable HTTP at `mcp_path`.
    # SECURITY: the endpoint has NO authentication. Only enable it when eeroVista is
    # behind a trusted reverse proxy or on a network you control. Disabled by default.
    mcp_enabled: bool = False
    mcp_path: str = "/mcp"
    # Comma-separated Host header values to accept (DNS-rebinding protection).
    # Required when running behind a reverse proxy: set this to the public
    # hostname(s) clients use, e.g. "eero.example.com". localhost is always
    # allowed. Use "*" to trust the proxy entirely (disables host checking).
    mcp_allowed_hosts: str = ""

    @field_validator("offline_consecutive_threshold")
    @classmethod
    def validate_offline_threshold(cls, v: int) -> int:
        """Ensure consecutive threshold is at least 1."""
        if v < 1:
            raise ValueError("offline_consecutive_threshold must be >= 1")
        return v

    @field_validator("offline_min_duration_seconds")
    @classmethod
    def validate_offline_min_duration(cls, v: int) -> int:
        """Ensure minimum duration is non-negative."""
        if v < 0:
            raise ValueError("offline_min_duration_seconds must be >= 0")
        return v

    @field_validator("mcp_path")
    @classmethod
    def validate_mcp_path(cls, v: str) -> str:
        """Ensure the MCP mount path is a non-root absolute path without a trailing slash."""
        if not v.startswith("/"):
            raise ValueError("mcp_path must start with '/'")
        v = v.rstrip("/")
        if not v:
            raise ValueError("mcp_path must not be the root path '/'")
        return v

    @field_validator("eero_api_connect_timeout", "eero_api_read_timeout", "connectivity_check_timeout")
    @classmethod
    def validate_positive_timeout(cls, v: float) -> float:
        """Ensure network timeouts are positive."""
        if v <= 0:
            raise ValueError("timeouts must be > 0")
        return v

    def get_connectivity_check_targets(self) -> list[tuple[str, int]]:
        """Parse connectivity_check_hosts into (host, port) tuples; port defaults to 443."""
        targets = []
        for item in self.connectivity_check_hosts.split(","):
            item = item.strip()
            if not item:
                continue
            host, sep, port = item.rpartition(":")
            if sep and port.isdigit():
                targets.append((host, int(port)))
            else:
                targets.append((item, 443))
        return targets

    def get_mcp_allowed_hosts(self) -> list[str]:
        """Parse the comma-separated MCP allowed-hosts setting into a list."""
        return [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]

    def get_timezone(self) -> ZoneInfo:
        """Get the configured timezone as a ZoneInfo object."""
        try:
            return ZoneInfo(self.timezone)
        except Exception as e:
            # Fallback to UTC if timezone is invalid
            logger.warning(
                f"Invalid timezone '{self.timezone}': {e}. Falling back to UTC. "
                f"Use IANA timezone names (e.g., 'America/New_York', 'Europe/London')"
            )
            return ZoneInfo("UTC")

    class Config:
        """Pydantic config."""

        env_file = ".env"
        case_sensitive = False


def get_settings() -> Settings:
    """Get application settings singleton."""
    return Settings()


def ensure_data_directory() -> Path:
    """Ensure data directory exists and return Path object."""
    settings = get_settings()
    db_path = Path(settings.database_path)
    data_dir = db_path.parent

    # Create directory if it doesn't exist
    data_dir.mkdir(parents=True, exist_ok=True)

    return data_dir
