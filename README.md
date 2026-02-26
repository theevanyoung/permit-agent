# permit-agent

Monitors Recreation.gov for first-come-first-served (FCFS) wilderness permit
availability and automatically books them the moment a slot opens — including
a sub-second polling burst timed to known permit release windows.

## How it works

| Mode | Trigger | Poll interval |
|---|---|---|
| **Relaxed** | Default | Every 5 minutes |
| **Aggressive** | T−10 min before `release_time` | Every 500 ms |

APScheduler flips the mode flag at the right time. When a slot is detected,
`booker.py` fires the reservation POST immediately and sends a Pushover push
with the confirmation number. `--dry-run` lets you verify timing without
accidentally booking anything.

## Prerequisites

- Python 3.11+
- A [Recreation.gov](https://www.recreation.gov) account
- (Optional) A [Pushover](https://pushover.net) account for mobile alerts

## Installation

```bash
git clone https://github.com/you/permit-agent
cd permit-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

**1. Credentials** — copy and fill in `.env`:
```bash
cp .env.example .env
# edit .env with your Recreation.gov email/password
```

**2. Permits** — copy and edit `config.json`:
```bash
cp config.json.example config.json
```

Key fields per target:

| Field | Description |
|---|---|
| `permit_id` | Recreation.gov permit ID (from the URL) |
| `name` | Human-readable label used in logs and notifications |
| `dates` | List of desired dates (`YYYY-MM-DD`) |
| `party_size` | Number of people |
| `release_time` | Daily FCFS release time (`HH:MM`, 24-hour) |
| `release_timezone` | IANA timezone string, e.g. `America/Los_Angeles` |

Optional top-level tuning keys:

| Key | Default | Description |
|---|---|---|
| `aggressive_window_minutes` | `10` | Minutes before `release_time` to enter aggressive mode |
| `relaxed_interval_seconds` | `300` | Seconds between polls in relaxed mode |
| `aggressive_interval_ms` | `500` | Milliseconds between polls in aggressive mode |

### Finding a permit ID

Navigate to the permit page on Recreation.gov. The ID is the numeric segment
in the URL, e.g. `recreation.gov/permits/233261` → `"permit_id": "233261"`.

## Running

```bash
# Normal run
python agent.py

# Dry run — detects availability, logs the POST payload, but never submits it
python agent.py --dry-run

# Custom paths
python agent.py --config /etc/permit-agent/config.json --log-file /var/log/permit-agent.log
```

Logs are written to `permit-agent.log` (newline-delimited JSON) and to stdout
(human-readable via structlog's ConsoleRenderer).

## Running as a systemd service on Raspberry Pi

### 1. Install

```bash
sudo cp -r /home/evan/permit-agent /opt/permit-agent
sudo chown -R pi:pi /opt/permit-agent
cd /opt/permit-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env
cp config.json.example config.json && nano config.json
```

### 2. Create the service unit

```bash
sudo nano /etc/systemd/system/permit-agent.service
```

Paste:

```ini
[Unit]
Description=Recreation.gov FCFS permit monitor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/opt/permit-agent
EnvironmentFile=/opt/permit-agent/.env
ExecStart=/opt/permit-agent/.venv/bin/python agent.py \
    --config /opt/permit-agent/config.json \
    --log-file /var/log/permit-agent.log
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

### 3. Enable and start

```bash
sudo systemctl daemon-reload
sudo systemctl enable permit-agent
sudo systemctl start permit-agent
sudo systemctl status permit-agent
```

### 4. View logs

```bash
# Structured JSON log
tail -f /var/log/permit-agent.log | python3 -m json.tool

# systemd journal (includes stdout)
journalctl -u permit-agent -f
```

## Important notes

- **Test with `--dry-run` first.** The dry-run mode exercises the full polling
  and detection path — including the aggressive burst — without ever submitting
  a booking POST.

- **API stability.** Recreation.gov does not publish a versioned public booking
  API. The endpoints in `booker.py` reflect observed browser traffic. If you
  see HTTP 404 or unexpected response shapes, inspect the logs (all request
  bodies and response bodies are logged at DEBUG level) and update the
  `RESERVATION_URL` / payload accordingly.

- **Session refresh.** Tokens are cached for 55 minutes and refreshed
  automatically before expiry. If you see 401 errors mid-run, the agent will
  re-authenticate on the next poll cycle.

- **Pushover is optional.** If `user_key` and `api_token` are both empty,
  notifications are skipped silently. You can add them later without restarting.
