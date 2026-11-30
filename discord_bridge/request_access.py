"""Saved-request housekeeping when members lose or regain paid Pro.

Personal-alert delivery re-verifies Pro before every DM, so this sweep (one
member GET per request owner) is housekeeping: it pauses the saved watches of
members without Pro and restores paused watches once Pro comes back by any
route (checkout also restores them at once).
"""

from __future__ import annotations

import re
import threading
import time

from .api import DiscordError, retry_local_contention
from .monitoring import emit_event, error_fields

_CLEANUP_SECONDS = 300
_RESUME_SECONDS = 60  # paused watches of members back on Pro (purchases resume at once)
_OWNER_PAGE = 50
_UNKNOWN_MEMBER = 10007


def _id(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9]{17,20}", value)
        or not 0 < int(value) < 1 << 64
    ):
        raise ValueError("Invalid Discord identifier.")
    return value


def _roles(value, expected):
    user = value.get("user") if isinstance(value, dict) else None
    try:
        if not isinstance(user, dict) or user.get("id") != expected:
            raise ValueError
        roles = value["roles"]
        if not isinstance(roles, list) or type(user.get("bot", False)) is not bool:
            raise ValueError
        for role in roles:
            _id(role)
    except (KeyError, TypeError, ValueError):
        raise DiscordError("Invalid Discord member response") from None
    return roles


def _absent(exc):
    return exc.status == 404 and exc.provider_code == _UNKNOWN_MEMBER


class RequestAccessSweep:
    """Pause saved watches of request owners without Pro; resume them on return."""

    def __init__(self, client, state, request_store, *, event_sink=None, clock=time.time):
        self.client, self.requests, self.event_sink, self.clock = (
            client, request_store, event_sink, clock)
        self.guild = _id(state.get("guild_id"))
        self.pro = _id(state.get("roles", {}).get("pro"))
        if self.guild == self.pro:
            raise ValueError("Request access needs a distinct server and Pro role.")
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread = None
        self._request_after = None
        self._next_cleanup = self._next_resume = 0
        self._last_error = self._last_poll = None

    def _error(self, exc, phase):
        self._last_error = "request_access"
        emit_event(self.event_sink, "worker_error", component="request-access", phase=phase,
                   **error_fields(exc))

    def _has_pro(self, user_id):
        """True/False from a valid member read; None when the member left the server."""
        try:
            row = retry_local_contention(
                self.client.request, "GET", f"/guilds/{self.guild}/members/{user_id}",
                stop_event=self._stop,
            )
        except DiscordError as exc:
            if _absent(exc):
                return None
            raise
        return self.pro in _roles(row, user_id)

    def _cleanup_requests(self, now):
        if now < self._next_cleanup:
            return 0
        owners = self.requests.owners(limit=_OWNER_PAGE, after=self._request_after)
        cleaned, failed = 0, False
        for user_id in owners:
            if self._stop.is_set():
                failed = True
                break
            try:
                if not self._has_pro(_id(user_id)):  # no Pro, or left the server
                    self.requests.revoke_user(user_id)
                    cleaned += 1
            except Exception as exc:
                failed = True
                self._error(exc, "member")
        self._request_after = owners[-1] if len(owners) == _OWNER_PAGE else None
        # Continue a long owner list next step and retry provider failures next
        # step; otherwise rest until the next sweep.
        if self._request_after is None and not failed:
            self._next_cleanup = now + _CLEANUP_SECONDS
        return cleaned

    def _resume_requests(self, now):
        """Restore paused watches of members who have Pro again (left members stay paused)."""
        if now < self._next_resume:
            return 0
        ok, resumed = True, 0
        for user_id in self.requests.paused_owners(now=now)[:_OWNER_PAGE]:
            if self._stop.is_set():
                break
            try:
                if not self._has_pro(_id(user_id)):
                    continue  # still no Pro, or not in the server: keep the pause
            except Exception as exc:
                ok = False
                self._error(exc, "member")
                continue
            restored = self.requests.resume_user(user_id, now=now)
            resumed += 1
            emit_event(self.event_sink, "requests_resumed", component="request-access",
                       restored=len(restored))
        if ok:  # provider failures retry on the next step
            self._next_resume = now + _RESUME_SECONDS
        return resumed

    def step(self, now=None):
        with self._lock:
            now = self.clock() if now is None else now
            self._last_error = None
            result = {"cleaned": 0, "resumed": 0}
            for key, operation in (("cleaned", self._cleanup_requests),
                                   ("resumed", self._resume_requests)):
                try:
                    result[key] = operation(now)
                except Exception as exc:
                    self._error(exc, "member")
            self._last_poll = self.clock()
            return result

    def start(self):
        if self._stop.is_set() or self.is_alive():
            return

        def run():
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception as exc:
                    self._error(exc, "worker")
                self._stop.wait(15)

        self._thread = threading.Thread(target=run, name="discord-request-access", daemon=True)
        self._thread.start()
        emit_event(self.event_sink, "worker_lifecycle", component="request-access",
                   transition="started")

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        emit_event(self.event_sink, "worker_lifecycle", component="request-access",
                   transition="stopped")

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def health(self):
        return {
            "running": self.is_alive(),
            "last_error": self._last_error,
            "last_poll_at": self._last_poll,
        }
