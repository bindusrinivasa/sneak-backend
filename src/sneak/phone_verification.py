"""Sending and checking the 6-digit codes for phone sign-in, plus the limits that keep the SMS
endpoint from being abused (every code sent costs money).

`TwilioVerifier` sends real texts through Twilio Verify, which also generates and checks the codes.
`DevelopmentVerifier` is for local work: it logs each code and hands it back to the caller.
Both keep their state in memory, which is fine for the single backend process.
"""

import hmac
import logging
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import httpx

from sneak.config import Settings

logger = logging.getLogger(__name__)

TWILIO_VERIFY_URL = "https://verify.twilio.com/v2/Services/{service}"


class VerificationError(Exception):
    """A problem the player can act on; the message is ready to show."""


class RateLimited(VerificationError):
    def __init__(self, message: str, retry_after_s: int) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class PhoneVerifier(Protocol):
    async def send_code(self, phone: str) -> str | None:
        """Send a code to `phone`. Returns the code only when it's safe to show (development)."""
        ...

    async def check_code(self, phone: str, code: str) -> bool: ...


@dataclass
class _PendingCode:
    code: str
    expires_at: float
    attempts: int = 0


class DevelopmentVerifier:
    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.clock = clock
        self.pending: dict[str, _PendingCode] = {}

    async def send_code(self, phone: str) -> str | None:
        code = f"{secrets.randbelow(1_000_000):06d}"
        self.pending[phone] = _PendingCode(code, self.clock() + self.settings.phone_code_ttl_s)
        logger.warning("Sign-in code for %s: %s (development verifier, no SMS sent)", phone, code)
        return code

    async def check_code(self, phone: str, code: str) -> bool:
        pending = self.pending.get(phone)
        if pending is None or self.clock() > pending.expires_at:
            self.pending.pop(phone, None)
            raise VerificationError("That code has expired. Ask for a new one.")
        pending.attempts += 1
        if pending.attempts > self.settings.phone_code_max_attempts:
            self.pending.pop(phone, None)
            raise VerificationError("Too many wrong codes. Ask for a new one.")
        if not hmac.compare_digest(pending.code, code):
            return False
        del self.pending[phone]
        return True


class TwilioVerifier:
    """Twilio Verify generates the code, texts it, and checks it; we never see the code."""

    def __init__(self, settings: Settings) -> None:
        self.base = TWILIO_VERIFY_URL.format(service=settings.twilio_verify_service_sid)
        self.auth = (settings.twilio_account_sid, settings.twilio_auth_token)

    async def send_code(self, phone: str) -> str | None:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"{self.base}/Verifications", data={"To": phone, "Channel": "sms"}, auth=self.auth
            )
        if response.status_code == 400:
            raise VerificationError("That phone number can't receive texts.")
        if response.status_code == 429:
            raise RateLimited("Too many codes sent. Try again later.", 600)
        response.raise_for_status()
        return None

    async def check_code(self, phone: str, code: str) -> bool:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"{self.base}/VerificationCheck", data={"To": phone, "Code": code}, auth=self.auth
            )
        if response.status_code == 404:  # no pending verification: expired, used, or too many tries
            raise VerificationError("That code has expired. Ask for a new one.")
        if response.status_code == 429:
            raise VerificationError("Too many wrong codes. Ask for a new one.")
        response.raise_for_status()
        return bool(response.json().get("status") == "approved")


def make_verifier(settings: Settings) -> PhoneVerifier:
    return TwilioVerifier(settings) if settings.uses_twilio else DevelopmentVerifier(settings)


class SendLimiter:
    """How often codes may be sent: per phone number (a resend gap and an hourly cap) and per IP."""

    WINDOW_S = 3600

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.clock = clock
        self.by_phone: defaultdict[str, deque[float]] = defaultdict(deque)
        self.by_ip: defaultdict[str, deque[float]] = defaultdict(deque)

    def check(self, phone: str, ip: str) -> None:
        """Raise `RateLimited` if a code may not be sent now; otherwise record the send."""
        now = self.clock()
        sent, from_ip = self._recent(self.by_phone, phone, now), self._recent(self.by_ip, ip, now)
        if sent and now - sent[-1] < self.settings.phone_resend_after_s:
            wait = int(self.settings.phone_resend_after_s - (now - sent[-1])) + 1
            raise RateLimited(f"Wait {wait} s before asking for another code.", wait)
        if len(sent) >= self.settings.phone_codes_per_hour:
            raise RateLimited("Too many codes for this number. Try again in an hour.", 3600)
        if len(from_ip) >= self.settings.phone_codes_per_ip_per_hour:
            raise RateLimited("Too many codes from this network. Try again later.", 3600)
        sent.append(now)
        from_ip.append(now)

    def _recent(
        self, buckets: defaultdict[str, deque[float]], key: str, now: float
    ) -> deque[float]:
        times = buckets[key]
        while times and now - times[0] > self.WINDOW_S:
            times.popleft()
        return times
