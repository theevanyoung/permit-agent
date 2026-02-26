"""Recreation.gov API client: authentication, availability checks, and booking."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

import httpx
import structlog

from config import Config, Target
from notifier import Notifier

log = structlog.get_logger()

BASE_URL = "https://www.recreation.gov"

# ---------------------------------------------------------------------------
# Recreation.gov API endpoints
#
# These are derived from public browser traffic analysis. If endpoints change,
# update the constants below. All requests log full URL + status to ease
# debugging when the API shape shifts.
# ---------------------------------------------------------------------------
AUTH_URL          = f"{BASE_URL}/api/account/authenticate"
AVAILABILITY_URL  = f"{BASE_URL}/api/permits/{{permit_id}}/availability/month"
RESERVATION_URL   = f"{BASE_URL}/api/reservations"


class AuthError(Exception):
    pass


class Booker:
    def __init__(
        self,
        config: Config,
        notifier: Notifier,
        dry_run: bool,
        client: httpx.AsyncClient,
    ) -> None:
        self._config   = config
        self._notifier = notifier
        self.dry_run   = dry_run
        self._client   = client

        self._token: Optional[str]          = None
        self._token_expires: Optional[datetime] = None

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def authenticate(self) -> None:
        """POST credentials, cache the bearer token for ~55 minutes."""
        log.info("authenticating", email=self._config.recgov_email)

        payload = {
            "username": self._config.recgov_email,
            "password": self._config.recgov_password,
        }
        log.debug("auth_request", url=AUTH_URL, payload={**payload, "password": "***"})

        resp = await self._client.post(AUTH_URL, json=payload)

        log.debug(
            "auth_response",
            status=resp.status_code,
            body=resp.text[:400],
        )

        if resp.status_code != 200:
            raise AuthError(
                f"Authentication failed — HTTP {resp.status_code}: {resp.text[:300]}"
            )

        data = resp.json()

        # Recreation.gov has returned the token under different keys over time;
        # try each in order of likelihood.
        self._token = (
            data.get("token")
            or data.get("access_token")
            or data.get("jwt")
            or data.get("accessToken")
        )
        if not self._token:
            raise AuthError(
                f"No token field found in auth response. Keys present: {list(data.keys())}"
            )

        # Assume 1-hour session; refresh when < 5 minutes remain
        self._token_expires = datetime.utcnow() + timedelta(minutes=55)
        log.info("authenticated", token_expires_utc=self._token_expires.isoformat())

    async def ensure_authenticated(self) -> None:
        """Re-authenticate when the cached token is absent or about to expire."""
        needs_refresh = (
            self._token is None
            or self._token_expires is None
            or datetime.utcnow() >= self._token_expires - timedelta(minutes=5)
        )
        if needs_refresh:
            await self.authenticate()

    def _auth_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------

    async def check_availability(self, target: Target, date_str: str) -> bool:
        """
        Return True when the target date has remaining inventory.

        The availability endpoint is public — no auth header needed.

        Actual response shape (observed 2025):
          {
            "payload": {
              "permit_id": "...",
              "availability": {
                "<division_id>": {
                  "division_id": "...",
                  "date_availability": {
                    "2026-07-15T00:00:00Z": {
                      "total": 14, "remaining": 3, ...
                    }
                  }
                }
              }
            }
          }
        A slot is available if *any* division has remaining > 0 on the date.
        """
        year, month, _ = date_str.split("-")
        start_date = f"{year}-{month}-01T00:00:00.000Z"
        url = AVAILABILITY_URL.format(permit_id=target.permit_id)
        date_key = f"{date_str}T00:00:00Z"

        log.debug(
            "availability_request",
            permit=target.name,
            permit_id=target.permit_id,
            date=date_str,
            url=url,
        )

        resp = await self._client.get(
            url,
            params={"start_date": start_date, "commercial_acces": "false"},
        )

        log.debug(
            "availability_response",
            permit=target.name,
            date=date_str,
            status=resp.status_code,
        )

        if resp.status_code != 200:
            log.warning(
                "availability_check_failed",
                permit=target.name,
                date=date_str,
                status=resp.status_code,
                body=resp.text[:300],
            )
            return False

        data = resp.json()

        # Navigate: payload → availability → {division_id} → date_availability → date_key
        divisions = data.get("payload", {}).get("availability", {})

        total_remaining = 0
        for div_id, div_data in divisions.items():
            day = div_data.get("date_availability", {}).get(date_key, {})
            total_remaining += day.get("remaining", 0)

        log.info(
            "availability_result",
            permit=target.name,
            date=date_str,
            divisions_checked=len(divisions),
            total_remaining=total_remaining,
        )

        return total_remaining > 0

    # ------------------------------------------------------------------
    # Booking
    # ------------------------------------------------------------------

    async def book(self, target: Target, date_str: str) -> Optional[str]:
        """
        POST a reservation and return the confirmation number on success.

        In dry-run mode logs intent and returns None without sending the POST.
        On any failure: logs the full response, notifies via Pushover, returns None.

        NOTE: The Recreation.gov booking payload below reflects the observed
        API shape as of early 2025. If the schema changes, update `payload`
        and `RESERVATION_URL` accordingly and re-test with --dry-run first.
        """
        if self.dry_run:
            log.info(
                "dry_run_would_book",
                permit=target.name,
                permit_id=target.permit_id,
                date=date_str,
                party_size=target.party_size,
                url=RESERVATION_URL,
            )
            return None

        await self.ensure_authenticated()

        payload = {
            "permit_id":      target.permit_id,
            "start_date":     date_str,
            "end_date":       date_str,
            "number_of_people": target.party_size,
            "lottery":        False,
        }

        log.info(
            "booking_request",
            permit=target.name,
            date=date_str,
            party_size=target.party_size,
            url=RESERVATION_URL,
            payload=payload,
        )

        resp = await self._client.post(
            RESERVATION_URL,
            json=payload,
            headers=self._auth_headers(),
        )

        log.info(
            "booking_response",
            permit=target.name,
            date=date_str,
            status=resp.status_code,
            body=resp.text[:600],
        )

        if resp.status_code in (200, 201):
            data = resp.json()
            confirmation = (
                data.get("order_number")
                or data.get("reservation_id")
                or data.get("confirmation_number")
                or str(data.get("id", "UNKNOWN"))
            )
            log.info(
                "booking_success",
                permit=target.name,
                date=date_str,
                confirmation=confirmation,
            )
            await self._notifier.success(target.name, date_str, confirmation)
            return confirmation

        error_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
        log.error("booking_failed", permit=target.name, date=date_str, error=error_msg)
        await self._notifier.failure(target.name, date_str, error_msg)
        return None
