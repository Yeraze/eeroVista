# Configuration Reference

Complete reference for eeroVista configuration options.

## Environment Variables

All configuration is done through environment variables in `docker-compose.yml` or Docker run commands.

### Database Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_PATH` | `/data/eerovista.db` | Path to SQLite database file |

### Collection Intervals

| Variable | Default | Description |
|----------|---------|-------------|
| `COLLECTION_INTERVAL_DEVICES` | `30` | Seconds between device metric collections |
| `COLLECTION_INTERVAL_NETWORK` | `60` | Seconds between network metric collections |

**Recommendations**:
- **Devices**: 30-60 seconds for near real-time tracking
- **Network**: 60-300 seconds for overall health monitoring

### eero API Timeouts & Collector Watchdog

| Variable | Default | Description |
|----------|---------|-------------|
| `EERO_API_CONNECT_TIMEOUT` | `5` | Seconds to wait when connecting to the eero cloud API |
| `EERO_API_READ_TIMEOUT` | `20` | Seconds to wait for an eero API response before failing the request |
| `COLLECTOR_WATCHDOG_STALL_SECONDS` | `900` | Restart the collector process if no device/network collection has returned data for this long while the internet is reachable. `0` disables |
| `COLLECTOR_WATCHDOG_CHECK_INTERVAL` | `60` | Seconds between watchdog checks |
| `COLLECTOR_WATCHDOG_MAX_STALL_SECONDS` | `14400` | Cap for the restart backoff: each consecutive watchdog restart with no successful collection in between doubles the stall threshold (900s → 1800s → 3600s …) up to this value. Resets once a collection succeeds |
| `CONNECTIVITY_CHECK_HOSTS` | `1.1.1.1:443,8.8.8.8:443` | `host:port` targets for the independent internet check (TCP connect; any success = online) |
| `CONNECTIVITY_CHECK_TIMEOUT` | `3` | Seconds per connectivity-check connection attempt |
| `OUTAGE_INFER_FROM_GAPS` | `false` | Legacy: count any gap in network readings as a WAN outage. When off, outages come only from the eero API reporting the WAN down or from offline readings recorded after the connectivity check confirms the internet is down. Those confirmed readings are only written when the account has a single network; with multiple networks the check can't tell which WAN is down, so only eero API-reported WAN status is used |

The watchdog never restarts the collector while the connectivity check fails (it waits for the WAN to recover) or while eeroVista is not authenticated. `GET /api/health/live` returns `503` when the collector process is dead, wedged, or stalled; the image's Docker `HEALTHCHECK` uses it, so pair with an autoheal container if you want unhealthy containers restarted automatically.

### Data Retention

| Variable | Default | Description |
|----------|---------|-------------|
| `DATA_RETENTION_RAW_DAYS` | `7` | Days to keep raw time-series data |
| `DATA_RETENTION_HOURLY_DAYS` | `30` | Days to keep hourly aggregates |
| `DATA_RETENTION_DAILY_DAYS` | `365` | Days to keep daily aggregates |

**Disk Usage Estimates** (per day of raw data):
- ~10 MB for 10 devices
- ~50 MB for 50 devices
- ~100 MB for 100 devices

### Notifications

| Variable | Default | Description |
|----------|---------|-------------|
| `NOTIFICATION_CHECK_INTERVAL` | `60` | Seconds between notification rule evaluations |

Notification delivery is configured through the web UI Settings page using [Apprise](https://github.com/caronc/apprise) URLs. Apprise supports 100+ notification services including:

- **Email**: `mailto://user:pass@smtp.example.com`
- **Slack**: `slack://TokenA/TokenB/TokenC`
- **Discord**: `discord://WebhookID/WebhookToken`
- **Telegram**: `tgram://BotToken/ChatID`
- **Microsoft Teams**: `msteams://TokenA/TokenB/TokenC`
- **Webhooks**: `json://hostname/path` or `xml://hostname/path`

Multiple URLs can be configured (space-separated) to deliver to multiple services simultaneously. See the [Apprise wiki](https://github.com/caronc/apprise/wiki) for the full list of supported services.

### Logging

| Variable | Default | Description |
|----------|---------|-------------|
| `LOG_LEVEL` | `INFO` | Logging level: DEBUG, INFO, WARNING, ERROR, CRITICAL |

### Performance

| Variable | Default | Description |
|----------|---------|-------------|
| `WEB_CONCURRENCY` | `4` | Number of uvicorn worker processes. Increase for networks with 100+ devices. |

### Authentication

| Variable | Default | Description |
|----------|---------|-------------|
| `EERO_SESSION_TOKEN` | (empty) | Pre-authenticated session token (advanced) |

**Note**: Session token is normally stored in the database after first-run wizard. Only set this variable for advanced use cases like container recreation.

## Docker Compose Example

```yaml
version: '3.8'

services:
  eerovista:
    image: eerovista:latest
    container_name: eerovista
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - ./data:/data
    environment:
      # Database
      - DATABASE_PATH=/data/eerovista.db

      # Collection intervals (seconds)
      - COLLECTION_INTERVAL_DEVICES=30
      - COLLECTION_INTERVAL_NETWORK=60

      # Notifications
      - NOTIFICATION_CHECK_INTERVAL=60

      # Data retention (days)
      - DATA_RETENTION_RAW_DAYS=7
      - DATA_RETENTION_HOURLY_DAYS=30
      - DATA_RETENTION_DAILY_DAYS=365

      # Logging
      - LOG_LEVEL=INFO
```

## Performance Tuning

### High-Frequency Monitoring

For near real-time device tracking:
```yaml
environment:
  - COLLECTION_INTERVAL_DEVICES=15    # Collect every 15 seconds
  - DATA_RETENTION_RAW_DAYS=3         # Keep less raw data
```

**Trade-offs**:
- More API calls to Eero (watch for rate limits)
- Higher disk usage
- Better temporal resolution

### Low-Resource Mode

For minimal resource usage:
```yaml
environment:
  - COLLECTION_INTERVAL_DEVICES=120   # Collect every 2 minutes
  - COLLECTION_INTERVAL_NETWORK=300   # Collect every 5 minutes
  - DATA_RETENTION_RAW_DAYS=3         # Keep 3 days raw
  - DATA_RETENTION_HOURLY_DAYS=14     # Keep 2 weeks hourly
```

**Trade-offs**:
- Lower disk usage
- Fewer API calls
- Less granular data

## Volume Mounts

### Data Directory

Mount `/data` for persistent database storage:
```yaml
volumes:
  - ./data:/data              # Local directory
  - /mnt/nas/eerovista:/data  # Network storage
  - eerovista-data:/data      # Named volume
```

### Database Backup

To backup the database:
```bash
# While container is running
docker compose exec eerovista sqlite3 /data/eerovista.db ".backup /data/backup.db"

# Copy backup out
docker cp eerovista:/data/backup.db ./eerovista-backup-$(date +%Y%m%d).db
```

## Network Configuration

### Custom Port

Change the exposed port:
```yaml
ports:
  - "3000:8080"  # Access on http://localhost:3000
```

### Reverse Proxy

Example nginx configuration:
```nginx
server {
    listen 80;
    server_name eerovista.example.com;

    location / {
        proxy_pass http://localhost:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## Security Considerations

### Read-Only Database Access

The web UI has read-only access to the database. Only background collectors can write data.

### Session Token Security

- Session tokens are stored encrypted in the database
- Never commit `docker-compose.yml` with `EERO_SESSION_TOKEN` set
- Use environment file for secrets:

```yaml
env_file:
  - .env.secrets  # Add to .gitignore
```

### Network Isolation

Run on a dedicated Docker network:
```yaml
networks:
  eerovista-net:
    driver: bridge

services:
  eerovista:
    networks:
      - eerovista-net
```

## Troubleshooting Configuration

### View Current Configuration

```bash
# Show environment variables
docker compose exec eerovista env | grep -E "COLLECTION|RETENTION|LOG_LEVEL"

# Check database settings
docker compose exec eerovista sqlite3 /data/eerovista.db "SELECT * FROM config;"
```

### Reset Configuration

To reset to defaults, remove the database and restart:
```bash
docker compose down
rm data/eerovista.db
docker compose up -d
```

**Warning**: This deletes all collected data.

## Advanced: Custom Configuration File

(Future enhancement: Support for YAML/JSON configuration file)

Currently, all configuration is through environment variables. A future version may support:
```yaml
# eerovista.yml
database:
  path: /data/eerovista.db

collectors:
  devices:
    interval: 30
    enabled: true
  network:
    interval: 60
    enabled: true

retention:
  raw_days: 7
  hourly_days: 30
  daily_days: 365
```
