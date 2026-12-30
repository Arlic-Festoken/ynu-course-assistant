from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import math
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from ynu_course_assistant.config import AppConfig
from ynu_course_assistant.engine.notifier import EventBus
from ynu_course_assistant.protocol import (
    AuthContext,
    AuthExpiredSignal,
    BatchInfo,
    RateLimitSignal,
    UpstreamHttpError,
    YnuApiClient,
    YnuProtocolError,
)
from ynu_course_assistant.storage.db import StateDB, WatchStatus
from ynu_course_assistant.storage.session_store import SessionStore, StoredSession

logger = logging.getLogger(__name__)

_PREF_LAST_CAMPUS = "last_campus"
_PREF_LAST_CAMPUS_NAME = "last_campus_name"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _resolve_active_batch(
    *,
    preferred_code: str,
    preferred_name: str,
    available_batches: list[BatchInfo],
    allow_unlisted_preferred: bool,
) -> tuple[str, str]:
    """Select the active batch from preferred metadata and upstream batch list."""
    if preferred_code:
        matched = next((b for b in available_batches if b.code == preferred_code), None)
        if matched is not None:
            return (matched.code, matched.name or preferred_name)
        if allow_unlisted_preferred:
            return (preferred_code, preferred_name)

    open_batch = next((b for b in available_batches if b.is_open), None)
    if open_batch is not None:
        return (open_batch.code, open_batch.name)

    if available_batches:
        first = available_batches[0]
        return (first.code, first.name)

    return (preferred_code, preferred_name)


class SessionState(StrEnum):
    """Lifecycle state of the upstream YNU authenticated session."""

    LOGGED_OUT = "LOGGED_OUT"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"


class SessionNotActiveError(Exception):
    """Raised when an operation requires an ACTIVE authenticated session."""


class ChallengeInvalidError(Exception):
    """Raised when a CAPTCHA challenge ID is missing, expired, evicted, or already used."""


class BatchNotFoundError(Exception):
    """Raised when a requested course selection batch code does not exist upstream."""


class SessionSnapshot(BaseModel):
    """Secret-free public snapshot of session state for API responses and SSE events."""

    model_config = ConfigDict(extra="forbid")

    state: SessionState
    generation: int
    student_code: str
    campus: str
    campus_name: str
    batch_code: str
    batch_name: str
    available_batches: list[BatchInfo]
    last_activity_at: str | None
    stale_batch_count: int


@dataclass(frozen=True)
class _PendingChallenge:
    vtoken: str
    cookies: dict[str, str]
    expires_at: float


class SessionManager:
    """Manages manual-CAPTCHA login, disk persistence, idle heartbeat, and 401 fencing."""

    def __init__(
        self,
        config: AppConfig,
        client: YnuApiClient,
        session_store: SessionStore,
        db: StateDB,
        event_bus: EventBus,
        *,
        clock: Callable[[], float] = time.monotonic,
        captcha_ttl_sec: float = 120.0,
        max_pending_challenges: int = 10,
        heartbeat_idle_threshold_sec: float = 55.0,
    ) -> None:
        if not math.isfinite(captcha_ttl_sec) or captcha_ttl_sec <= 0.0:
            raise ValueError(f"captcha_ttl_sec must be finite and > 0, got {captcha_ttl_sec}")
        if max_pending_challenges < 1:
            raise ValueError(
                f"max_pending_challenges must be >= 1, got {max_pending_challenges}"
            )
        if not math.isfinite(heartbeat_idle_threshold_sec) or heartbeat_idle_threshold_sec < 0.0:
            raise ValueError(
                "heartbeat_idle_threshold_sec must be finite and >= 0, "
                f"got {heartbeat_idle_threshold_sec}"
            )

        self._config = config
        self._client = client
        self._session_store = session_store
        self._db = db
        self._event_bus = event_bus
        self._clock = clock
        self._captcha_ttl_sec = captcha_ttl_sec
        self._max_pending_challenges = max_pending_challenges
        self._heartbeat_idle_threshold_sec = heartbeat_idle_threshold_sec

        self._state: SessionState = SessionState.LOGGED_OUT
        self._generation: int = 0
        self._creds: AuthContext | None = None
        self._student_code: str = ""
        self._campus: str = ""
        self._campus_name: str = ""
        self._batch_code: str = ""
        self._batch_name: str = ""
        self._available_batches: list[BatchInfo] = []
        self._last_activity_monotonic: float | None = None
        self._last_activity_at: str | None = None

        self._pending_challenges: OrderedDict[str, _PendingChallenge] = OrderedDict()
        self._state_lock = asyncio.Lock()
        self._expiry_probe_lock = asyncio.Lock()
        self._probe_seq: int = 0
        self._last_probe_generation: int | None = None
        self._last_probe_expired: bool = False

        self._on_expired_callbacks: list[Callable[[], Awaitable[None]]] = []
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_stop_event: asyncio.Event | None = None

    def _count_stale_batch_items(self) -> int:
        return sum(
            1
            for item in self._db.list_watch_items()
            if item.status == WatchStatus.STALE_BATCH
        )

    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self._event_bus.publish_event(event_type, payload)

    def _emit_session_updated(self, snap: SessionSnapshot) -> None:
        self._emit_event("session_updated", snap.model_dump(mode="json"))

    def _persist_current_session(
        self,
        *,
        saved_at: str | None = None,
        student_name: str = "",
    ) -> None:
        if self._creds is None:
            return
        cookies: dict[str, str] = {}
        if self._creds.cookie_weu:
            cookies["_WEU"] = self._creds.cookie_weu
        if self._creds.cookie_jsessionid:
            cookies["JSESSIONID"] = self._creds.cookie_jsessionid

        stored = StoredSession(
            student_code=self._student_code,
            student_name=student_name,
            token=self._creds.token,
            cookies=cookies,
            batch_code=self._batch_code or None,
            batch_name=self._batch_name or None,
            base_url=self._client.base_url,
            saved_at=saved_at or _utc_now_iso(),
            verified_at=self._last_activity_at,
        )
        self._session_store.save(stored)

    def _prune_expired_challenges(self, now: float) -> None:
        expired_ids = [
            cid for cid, entry in self._pending_challenges.items() if now > entry.expires_at
        ]
        for cid in expired_ids:
            self._pending_challenges.pop(cid, None)

    def _set_expired_from_stored(
        self,
        stored: StoredSession,
        *,
        campus: str,
        campus_name: str,
        clear_store: bool,
        event_type: str,
        message: str,
        reason: str,
    ) -> SessionSnapshot:
        self._state = SessionState.EXPIRED
        self._creds = None
        self._student_code = stored.student_code
        self._campus = campus
        self._campus_name = campus_name
        self._batch_code = stored.batch_code or ""
        self._batch_name = stored.batch_name or ""
        self._available_batches = []
        self._last_activity_monotonic = None
        self._last_activity_at = None

        if clear_store:
            self._session_store.clear()

        self._db.append_log(
            level="WARN",
            event_type=event_type,
            message=message,
            details={
                "student_code": self._student_code,
                "batch_code": self._batch_code,
                "reason": reason,
            },
        )
        snap = self.snapshot()
        self._emit_session_updated(snap)
        return snap

    async def restore_from_disk(self) -> SessionSnapshot:
        """Load persisted session.json on startup and verify it against upstream."""
        async with self._state_lock:
            stored = self._session_store.load()
            if stored is None:
                self._state = SessionState.LOGGED_OUT
                self._creds = None
                self._available_batches = []
                return self.snapshot()

            saved_campus = self._db.get_pref(_PREF_LAST_CAMPUS) or ""
            saved_campus_name = self._db.get_pref(_PREF_LAST_CAMPUS_NAME) or ""

            if (
                stored.base_url
                and stored.base_url.rstrip("/") != self._client.base_url.rstrip("/")
            ):
                logger.warning(
                    "Stored session base_url does not match active client base_url; "
                    "marking session expired without probing"
                )
                return self._set_expired_from_stored(
                    stored,
                    campus=saved_campus,
                    campus_name=saved_campus_name,
                    clear_store=False,
                    event_type="session_restore_mismatch",
                    message="Stored session base_url mismatch; re-login required",
                    reason="base_url_mismatch",
                )

            if not stored.token:
                return self._set_expired_from_stored(
                    stored,
                    campus=saved_campus,
                    campus_name=saved_campus_name,
                    clear_store=True,
                    event_type="session_restore_expired",
                    message="Stored session missing token; cleared",
                    reason="missing_token",
                )

            candidate_gen = self._generation + 1
            creds = AuthContext(
                generation=candidate_gen,
                token=stored.token,
                cookie_weu=stored.cookies.get("_WEU", ""),
                cookie_jsessionid=stored.cookies.get("JSESSIONID", ""),
            )

            try:
                batches = await self._client.list_batches(creds)
            except AuthExpiredSignal as exc:
                return self._set_expired_from_stored(
                    stored,
                    campus=saved_campus,
                    campus_name=saved_campus_name,
                    clear_store=True,
                    event_type="session_restore_expired",
                    message="Persisted session expired; please log in again",
                    reason=exc.detail,
                )
            except (RateLimitSignal, UpstreamHttpError, YnuProtocolError) as exc:
                logger.warning(
                    "Startup session restore probe failed transiently: %s",
                    type(exc).__name__,
                )
                return self._set_expired_from_stored(
                    stored,
                    campus=saved_campus,
                    campus_name=saved_campus_name,
                    clear_store=False,
                    event_type="session_restore_failed",
                    message="Startup session restore encountered a transient upstream error",
                    reason=type(exc).__name__,
                )

            campus = saved_campus or "02"
            campus_name = saved_campus_name or ("东陆校区" if campus == "01" else "呈贡校区")
            profile_batch_code = ""
            profile_batch_name = ""

            if stored.student_code:
                try:
                    profile = await self._client.get_student_profile(creds, stored.student_code)
                except AuthExpiredSignal as exc:
                    return self._set_expired_from_stored(
                        stored,
                        campus=saved_campus,
                        campus_name=saved_campus_name,
                        clear_store=True,
                        event_type="session_restore_expired",
                        message="Persisted session expired while loading profile",
                        reason=exc.detail,
                    )
                except (RateLimitSignal, UpstreamHttpError, YnuProtocolError) as exc:
                    logger.warning(
                        "Startup profile lookup failed transiently; using cached defaults: %s",
                        type(exc).__name__,
                    )
                else:
                    campus = profile.campus
                    campus_name = profile.campus_name
                    profile_batch_code = profile.batch_code
                    profile_batch_name = profile.batch_name

            batch_code, batch_name = "", ""
            if stored.batch_code:
                matched_stored = next(
                    (b for b in batches if b.code == stored.batch_code),
                    None,
                )
                if matched_stored is not None:
                    batch_code = matched_stored.code
                    batch_name = matched_stored.name or (stored.batch_name or "")
            if not batch_code:
                batch_code, batch_name = _resolve_active_batch(
                    preferred_code=profile_batch_code,
                    preferred_name=profile_batch_name,
                    available_batches=batches,
                    allow_unlisted_preferred=not batches and bool(profile_batch_code),
                )
            if not batch_code and stored.batch_code:
                batch_code = stored.batch_code
                batch_name = stored.batch_name or ""

            if batch_code and stored.student_code:
                try:
                    confirmed = await self._client.confirm_batch(
                        creds,
                        stored.student_code,
                        batch_code,
                    )
                    if not confirmed:
                        logger.warning(
                            "Batch confirmation during restore returned false for batch %s",
                            batch_code,
                        )
                except AuthExpiredSignal as exc:
                    return self._set_expired_from_stored(
                        stored,
                        campus=campus,
                        campus_name=campus_name,
                        clear_store=True,
                        event_type="session_restore_expired",
                        message="Persisted session expired while confirming batch",
                        reason=exc.detail,
                    )
                except (RateLimitSignal, UpstreamHttpError, YnuProtocolError) as exc:
                    logger.warning(
                        "Startup batch confirmation failed transiently: %s",
                        type(exc).__name__,
                    )

            self._generation = candidate_gen
            self._state = SessionState.ACTIVE
            self._creds = creds
            self._student_code = stored.student_code
            self._campus = campus
            self._campus_name = campus_name
            self._batch_code = batch_code
            self._batch_name = batch_name
            self._available_batches = list(batches)
            self.mark_activity()

            if self._campus:
                self._db.set_pref(_PREF_LAST_CAMPUS, self._campus)
            if self._campus_name:
                self._db.set_pref(_PREF_LAST_CAMPUS_NAME, self._campus_name)

            stale_marked = (
                self._db.mark_batch_mismatch(self._batch_code) if self._batch_code else 0
            )
            self._persist_current_session(
                saved_at=stored.saved_at,
                student_name=stored.student_name,
            )

            self._db.append_log(
                level="INFO",
                event_type="session_restored",
                message="Restored authenticated session from disk",
                details={
                    "student_code": self._student_code,
                    "generation": self._generation,
                    "campus": self._campus,
                    "batch_code": self._batch_code,
                    "stale_marked": stale_marked,
                },
            )
            snap = self.snapshot()
            self._emit_session_updated(snap)
            return snap

    async def start_captcha(self) -> tuple[str, str]:
        """Fetch a manual-entry CAPTCHA image and register a bounded short-lived challenge."""
        payload = await self._client.fetch_captcha()
        now = self._clock()

        self._prune_expired_challenges(now)
        while len(self._pending_challenges) >= self._max_pending_challenges:
            self._pending_challenges.popitem(last=False)

        challenge_id = secrets.token_urlsafe(24)
        while challenge_id in self._pending_challenges:
            challenge_id = secrets.token_urlsafe(24)

        self._pending_challenges[challenge_id] = _PendingChallenge(
            vtoken=payload.vtoken,
            cookies=dict(payload.cookies),
            expires_at=now + self._captcha_ttl_sec,
        )

        mime = _detect_image_mime(payload.image_bytes)
        b64 = base64.b64encode(payload.image_bytes).decode("ascii")
        return (challenge_id, f"data:{mime};base64,{b64}")

    async def submit_login(
        self,
        challenge_id: str,
        student_code: str,
        password: str,
        verify_code: str,
    ) -> SessionSnapshot:
        """Consume a one-time CAPTCHA challenge and authenticate without ever storing password."""
        challenge = self._pending_challenges.pop(challenge_id, None)
        if challenge is None:
            raise ChallengeInvalidError("CAPTCHA challenge is invalid or already used")
        if self._clock() > challenge.expires_at:
            raise ChallengeInvalidError("CAPTCHA challenge has expired")

        cleaned_student = student_code.strip()
        cleaned_verify = verify_code.strip()

        # Pass password directly to the upstream login call and never retain or log it.
        login_success = await self._client.submit_login(
            vtoken=challenge.vtoken,
            cookies=challenge.cookies,
            student_code=cleaned_student,
            password=password,
            verify_code=cleaned_verify,
        )

        async with self._state_lock:
            candidate_gen = self._generation + 1
            creds = AuthContext(
                generation=candidate_gen,
                token=login_success.token,
                cookie_weu=login_success.cookie_weu,
                cookie_jsessionid=login_success.cookie_jsessionid,
            )

            profile = await self._client.get_student_profile(creds, cleaned_student)
            batches = await self._client.list_batches(creds)
            batch_code, batch_name = _resolve_active_batch(
                preferred_code=profile.batch_code,
                preferred_name=profile.batch_name,
                available_batches=batches,
                allow_unlisted_preferred=True,
            )

            if batch_code:
                confirmed = await self._client.confirm_batch(creds, cleaned_student, batch_code)
                if not confirmed:
                    logger.warning(
                        "Batch confirmation after login returned false for batch %s",
                        batch_code,
                    )

            self._generation = candidate_gen
            self._state = SessionState.ACTIVE
            self._creds = creds
            self._student_code = cleaned_student
            self._campus = profile.campus
            self._campus_name = profile.campus_name
            self._batch_code = batch_code
            self._batch_name = batch_name
            self._available_batches = list(batches)
            self.mark_activity()

            if self._campus:
                self._db.set_pref(_PREF_LAST_CAMPUS, self._campus)
            if self._campus_name:
                self._db.set_pref(_PREF_LAST_CAMPUS_NAME, self._campus_name)

            stale_marked = (
                self._db.mark_batch_mismatch(self._batch_code) if self._batch_code else 0
            )
            self._persist_current_session()

            self._db.append_log(
                level="INFO",
                event_type="session_login",
                message="Logged in via manual CAPTCHA",
                details={
                    "student_code": self._student_code,
                    "generation": self._generation,
                    "campus": self._campus,
                    "batch_code": self._batch_code,
                    "stale_marked": stale_marked,
                },
            )
            snap = self.snapshot()
            self._emit_session_updated(snap)
            return snap

    async def select_batch(self, batch_code: str) -> SessionSnapshot:
        """Confirm and switch the active selection batch for an ACTIVE session."""
        cleaned_code = batch_code.strip()
        async with self._state_lock:
            if self._state != SessionState.ACTIVE or self._creds is None:
                raise SessionNotActiveError("Cannot select batch without an active session")
            if not cleaned_code:
                raise BatchNotFoundError("Batch code must be non-empty")

            creds = self._creds
            target = next((b for b in self._available_batches if b.code == cleaned_code), None)
            if target is None:
                refreshed = await self._client.list_batches(creds)
                self._available_batches = list(refreshed)
                self.mark_activity()
                target = next(
                    (b for b in self._available_batches if b.code == cleaned_code),
                    None,
                )
            if target is None:
                raise BatchNotFoundError(f"Unknown batch code: {cleaned_code}")

            confirmed = await self._client.confirm_batch(creds, self._student_code, target.code)
            if not confirmed:
                raise YnuProtocolError(f"Upstream rejected batch confirmation for {target.code}")

            self._batch_code = target.code
            self._batch_name = target.name
            self.mark_activity()

            stale_marked = self._db.mark_batch_mismatch(self._batch_code)
            existing_stored = self._session_store.load()
            self._persist_current_session(
                saved_at=existing_stored.saved_at if existing_stored is not None else None,
                student_name=existing_stored.student_name if existing_stored is not None else "",
            )

            self._db.append_log(
                level="INFO",
                event_type="batch_selected",
                message=f"Switched active selection batch to {target.code}",
                details={
                    "student_code": self._student_code,
                    "batch_code": target.code,
                    "batch_name": target.name,
                    "stale_marked": stale_marked,
                },
            )
            snap = self.snapshot()
            self._emit_session_updated(snap)
            return snap

    async def logout(self) -> SessionSnapshot:
        """Clear credentials locally and on disk, fencing any in-flight prior generation."""
        async with self._state_lock:
            self._generation += 1
            self._state = SessionState.LOGGED_OUT
            self._creds = None
            self._student_code = ""
            self._campus = ""
            self._campus_name = ""
            self._batch_code = ""
            self._batch_name = ""
            self._available_batches = []
            self._last_activity_monotonic = None
            self._last_activity_at = None
            self._session_store.clear()

            self._db.append_log(
                level="INFO",
                event_type="session_logout",
                message="Session logged out and credentials cleared",
                details={"generation": self._generation},
            )
            snap = self.snapshot()
            self._emit_session_updated(snap)
            return snap

    def get_auth_context(self) -> AuthContext:
        """Return active AuthContext credentials or raise SessionNotActiveError."""
        if self._state != SessionState.ACTIVE or self._creds is None:
            raise SessionNotActiveError(f"Session is not active (state={self._state.value})")
        return self._creds

    def snapshot(self) -> SessionSnapshot:
        """Return a safe, secret-free public snapshot of the current session state."""
        return SessionSnapshot(
            state=self._state,
            generation=self._generation,
            student_code=self._student_code,
            campus=self._campus,
            campus_name=self._campus_name,
            batch_code=self._batch_code,
            batch_name=self._batch_name,
            available_batches=list(self._available_batches),
            last_activity_at=self._last_activity_at,
            stale_batch_count=self._count_stale_batch_items(),
        )

    def mark_activity(self) -> None:
        """Record successful upstream activity to defer unnecessary idle heartbeats."""
        self._last_activity_monotonic = self._clock()
        self._last_activity_at = _utc_now_iso()

    def register_on_expired(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Register an async listener invoked whenever an active session expires."""
        if callback not in self._on_expired_callbacks:
            self._on_expired_callbacks.append(callback)

    async def _invoke_on_expired_callbacks(
        self,
        callbacks: list[Callable[[], Awaitable[None]]],
    ) -> None:
        for callback in callbacks:
            try:
                await callback()
            except Exception:
                logger.exception("Unhandled error in SessionManager on_expired callback")

    async def handle_possible_expiry(self, request_generation: int) -> bool:
        """Fence stale 401/302 signals and run a singleflight confirmation probe."""
        if request_generation != self._generation or self._state != SessionState.ACTIVE:
            return False

        observed_seq = self._probe_seq

        async with self._expiry_probe_lock:
            if request_generation != self._generation:
                return False

            if (
                self._probe_seq != observed_seq
                and self._last_probe_generation == request_generation
            ):
                return self._last_probe_expired

            if self._state != SessionState.ACTIVE or self._creds is None:
                return False

            # Yield one loop turn while holding the singleflight lock so concurrent
            # callers scheduled in the same turn (including in-process ASGI tests)
            # coalesce onto this probe instead of issuing duplicate requests.
            await asyncio.sleep(0)

            if (
                request_generation != self._generation
                or self._state != SessionState.ACTIVE
                or self._creds is None
            ):
                return False

            creds = self._creds
            try:
                batches = await self._client.list_batches(creds)
            except AuthExpiredSignal as exc:
                callbacks: list[Callable[[], Awaitable[None]]] = []
                async with self._state_lock:
                    if (
                        request_generation != self._generation
                        or self._state != SessionState.ACTIVE
                    ):
                        self._probe_seq += 1
                        self._last_probe_generation = request_generation
                        self._last_probe_expired = False
                        return False

                    self._state = SessionState.EXPIRED
                    self._creds = None
                    self._session_store.clear()
                    self._probe_seq += 1
                    self._last_probe_generation = request_generation
                    self._last_probe_expired = True

                    self._db.append_log(
                        level="WARN",
                        event_type="auth_expired",
                        message="Session expiration confirmed by upstream probe",
                        details={
                            "generation": request_generation,
                            "student_code": self._student_code,
                            "reason": exc.detail,
                        },
                    )
                    snap = self.snapshot()
                    self._emit_event(
                        "auth_expired",
                        {
                            "generation": request_generation,
                            "student_code": self._student_code,
                            "reason": exc.detail,
                        },
                    )
                    self._emit_session_updated(snap)
                    callbacks = list(self._on_expired_callbacks)

                await self._invoke_on_expired_callbacks(callbacks)
                return True
            except (RateLimitSignal, UpstreamHttpError, YnuProtocolError) as exc:
                logger.warning(
                    "Expiry confirmation probe hit transient error (gen=%d): %s",
                    request_generation,
                    type(exc).__name__,
                )
                self._probe_seq += 1
                self._last_probe_generation = request_generation
                self._last_probe_expired = False
                return False
            else:
                async with self._state_lock:
                    if (
                        request_generation == self._generation
                        and self._state == SessionState.ACTIVE
                    ):
                        self._available_batches = list(batches)
                        self.mark_activity()
                self._probe_seq += 1
                self._last_probe_generation = request_generation
                self._last_probe_expired = False
                return False

    def start_heartbeat(self) -> None:
        """Start the background idle-only session keepalive task (idempotent)."""
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_stop_event = asyncio.Event()
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(self._heartbeat_stop_event),
            name="ynu-session-heartbeat",
        )

    async def stop_heartbeat(self) -> None:
        """Stop the background idle-only session keepalive task cleanly."""
        if self._heartbeat_stop_event is not None:
            self._heartbeat_stop_event.set()
        task = self._heartbeat_task
        self._heartbeat_task = None
        self._heartbeat_stop_event = None
        if task is not None:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._config.heartbeat_interval_sec,
                )
                return
            except TimeoutError:
                pass
            await self._heartbeat_tick()

    async def _heartbeat_tick(self) -> None:
        if (
            self._state != SessionState.ACTIVE
            or self._creds is None
            or self._expiry_probe_lock.locked()
        ):
            return
        if self._last_activity_monotonic is not None:
            idle_sec = self._clock() - self._last_activity_monotonic
            if idle_sec < self._heartbeat_idle_threshold_sec:
                return

        creds = self._creds
        generation = creds.generation
        try:
            batches = await self._client.list_batches(creds)
        except AuthExpiredSignal:
            await self.handle_possible_expiry(generation)
        except (RateLimitSignal, UpstreamHttpError, YnuProtocolError) as exc:
            logger.warning(
                "Idle heartbeat probe hit transient error (gen=%d): %s",
                generation,
                type(exc).__name__,
            )
        except Exception:
            logger.exception("Unexpected error during idle heartbeat probe")
        else:
            async with self._state_lock:
                if self._state == SessionState.ACTIVE and self._generation == generation:
                    self._available_batches = list(batches)
                    self.mark_activity()


__all__ = [
    "BatchNotFoundError",
    "ChallengeInvalidError",
    "SessionManager",
    "SessionNotActiveError",
    "SessionSnapshot",
    "SessionState",
]
