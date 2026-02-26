"""
Recreation.gov FCFS permit monitoring agent.

Usage:
    python agent.py [--dry-run] [--config config.json] [--log-file permit-agent.log]
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Set

import click
import httpx
import pytz
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from booker import Booker
from config import Config, Target
from notifier import Notifier


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(log_file: str) -> None:
    """Configure structlog to pretty-print to console and write JSON to file."""
    shared_processors = [
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    json_fmt = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )
    console_fmt = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.dev.ConsoleRenderer(),
        ],
    )

    fh = logging.FileHandler(log_file)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(json_fmt)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(console_fmt)

    root = logging.getLogger()
    root.addHandler(fh)
    root.addHandler(ch)
    root.setLevel(logging.DEBUG)


log = structlog.get_logger()


# ---------------------------------------------------------------------------
# Shared mutable state (single-process, no locking needed)
# ---------------------------------------------------------------------------

_aggressive: Set[str] = set()    # permit_ids currently in aggressive polling mode
_booked: Dict[str, str] = {}     # "permit_id:date" -> confirmation number


def _is_aggressive(permit_id: str) -> bool:
    return permit_id in _aggressive


def _enable_aggressive(permit_id: str, name: str) -> None:
    _aggressive.add(permit_id)
    log.info("mode_switch", permit=name, mode="aggressive", interval_ms=500)


def _disable_aggressive(permit_id: str, name: str) -> None:
    _aggressive.discard(permit_id)
    log.info("mode_switch", permit=name, mode="relaxed", interval_s=300)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

async def _poll_target(booker: Booker, target: Target) -> None:
    """Check every unbooked date for a target and book on first available slot."""
    for date in target.dates:
        key = f"{target.permit_id}:{date}"
        if key in _booked:
            continue

        try:
            available = await booker.check_availability(target, date)
        except Exception as exc:
            log.error("check_error", permit=target.name, date=date, error=str(exc))
            continue

        if not available:
            continue

        log.info(
            "slot_detected",
            permit=target.name,
            date=date,
            dry_run=booker.dry_run,
        )

        if booker.dry_run:
            log.info(
                "dry_run_skip",
                permit=target.name,
                date=date,
                msg="would POST to reservation endpoint here",
            )
            continue

        confirmation = await booker.book(target, date)
        if confirmation:
            _booked[key] = confirmation


async def _monitor_target(booker: Booker, target: Target, config: Config) -> None:
    """
    Per-permit coroutine. Polls at the relaxed rate normally, and at the
    aggressive rate when the APScheduler job has flipped the mode flag.
    """
    log.info("monitor_started", permit=target.name, dates=target.dates)

    while True:
        pending = [d for d in target.dates if f"{target.permit_id}:{d}" not in _booked]
        if not pending:
            log.info("all_dates_secured", permit=target.name)
            return

        await _poll_target(booker, target)

        if _is_aggressive(target.permit_id):
            await asyncio.sleep(config.aggressive_interval_ms / 1000.0)
        else:
            await asyncio.sleep(config.relaxed_interval_seconds)


# ---------------------------------------------------------------------------
# APScheduler — mode-transition scheduling
# ---------------------------------------------------------------------------

def _schedule_transitions(
    scheduler: AsyncIOScheduler,
    target: Target,
    config: Config,
) -> None:
    """
    Schedule aggressive-mode ON/OFF jobs around the permit's known release time.

    Timeline:
        T - window_minutes  →  enable aggressive polling  (500 ms)
        T + 5 min           →  revert to relaxed polling  (5 min)

    If the agent starts inside the aggressive window, enables it immediately.
    If today's window has already passed, schedules for tomorrow.
    """
    tz = pytz.timezone(target.release_timezone)
    now = datetime.now(tz)
    h, m = map(int, target.release_time.split(":"))
    release = now.replace(hour=h, minute=m, second=0, microsecond=0)

    if release < now:
        release += timedelta(days=1)

    win_start = release - timedelta(minutes=config.aggressive_window_minutes)
    win_end   = release + timedelta(minutes=5)

    if now < win_start:
        # Normal case: schedule both transitions in the future
        scheduler.add_job(
            _enable_aggressive, "date", run_date=win_start,
            args=[target.permit_id, target.name],
            id=f"agg_on_{target.permit_id}", replace_existing=True,
        )
        scheduler.add_job(
            _disable_aggressive, "date", run_date=win_end,
            args=[target.permit_id, target.name],
            id=f"agg_off_{target.permit_id}", replace_existing=True,
        )
        log.info(
            "transitions_scheduled",
            permit=target.name,
            aggressive_at=win_start.isoformat(),
            relax_at=win_end.isoformat(),
        )

    elif win_start <= now < win_end:
        # Started inside the aggressive window — enable immediately
        _enable_aggressive(target.permit_id, target.name)
        scheduler.add_job(
            _disable_aggressive, "date", run_date=win_end,
            args=[target.permit_id, target.name],
            id=f"agg_off_{target.permit_id}", replace_existing=True,
        )
        log.info(
            "aggressive_mode_immediate",
            permit=target.name,
            relax_at=win_end.isoformat(),
        )

    else:
        # Today's window has passed; schedule for tomorrow
        win_start += timedelta(days=1)
        win_end   += timedelta(days=1)
        scheduler.add_job(
            _enable_aggressive, "date", run_date=win_start,
            args=[target.permit_id, target.name],
            id=f"agg_on_{target.permit_id}", replace_existing=True,
        )
        scheduler.add_job(
            _disable_aggressive, "date", run_date=win_end,
            args=[target.permit_id, target.name],
            id=f"agg_off_{target.permit_id}", replace_existing=True,
        )
        log.info(
            "window_passed_today_scheduled_tomorrow",
            permit=target.name,
            aggressive_at=win_start.isoformat(),
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def _async_main(dry_run: bool, config_path: str, log_file: str) -> None:
    setup_logging(log_file)
    log.info("agent_starting", dry_run=dry_run, config=config_path, log_file=log_file)

    config = Config.load(Path(config_path))
    notifier = Notifier(config.pushover)

    async with httpx.AsyncClient(
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://www.recreation.gov",
            "Referer": "https://www.recreation.gov/",
        },
        timeout=30,
        follow_redirects=True,
    ) as client:
        booker = Booker(config, notifier, dry_run, client)
        try:
            await booker.authenticate()
        except Exception as exc:
            if dry_run:
                log.warning(
                    "auth_failed_continuing_in_dry_run",
                    error=str(exc),
                    note="availability checks are public; booking would fail",
                )
            else:
                raise

        scheduler = AsyncIOScheduler(timezone="UTC")
        for target in config.targets:
            _schedule_transitions(scheduler, target, config)
        scheduler.start()
        log.info("scheduler_started", job_count=len(scheduler.get_jobs()))

        tasks = [
            asyncio.create_task(
                _monitor_target(booker, target, config),
                name=f"monitor_{target.permit_id}",
            )
            for target in config.targets
        ]

        try:
            await asyncio.gather(*tasks)
            log.info("all_permits_secured")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.exception("fatal_error", error=str(exc))
            raise
        finally:
            for task in tasks:
                task.cancel()
            scheduler.shutdown(wait=False)
            log.info("agent_stopped")


@click.command()
@click.option(
    "--dry-run", is_flag=True, default=False,
    help="Run full polling and detection flow but skip the booking POST.",
)
@click.option(
    "--config", "config_path", default="config.json", show_default=True,
    help="Path to config.json.",
)
@click.option(
    "--log-file", default="permit-agent.log", show_default=True,
    help="Path for structured JSON log output.",
)
def cli(dry_run: bool, config_path: str, log_file: str) -> None:
    """Monitor Recreation.gov for FCFS permit availability and auto-book."""
    asyncio.run(_async_main(dry_run, config_path, log_file))


if __name__ == "__main__":
    cli()
