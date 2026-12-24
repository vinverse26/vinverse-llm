"""Background sync and the object the HTTP routes call.

When no key is configured, `build_mail_service` returns a service whose
client is missing. `start` logs that and returns. The process keeps serving
`/health` and the gateway.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone

from .config import MailSettings, load_settings
from .ingest import ingest
from .models import EmailRecord, MailStatus, SyncStats
from .store import JsonEmailStore

logger = logging.getLogger(__name__)


class MailDisabled(RuntimeError):
    """A sync was requested and the reader has no usable key."""


class MailService:
    def __init__(self, settings: MailSettings, store: JsonEmailStore, client):
        self._settings = settings
        self._store = store
        self._client = client
        self._lock = threading.Lock()
        self._stop: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self.last_sync_at: str | None = None
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    @property
    def store(self) -> JsonEmailStore:
        return self._store

    def sync_once(self) -> SyncStats:
        if self._client is None:
            raise MailDisabled(self._settings.reason or "Projects mailbox reader is disabled.")
        with self._lock:
            fetched = self._client.fetch(self._store.get_history_id(), self._settings.lookback_days)
            stats = ingest(fetched.messages, self._store)
            if fetched.history_id:
                self._store.set_history_id(fetched.history_id)
            self.last_sync_at = _now()
            self.last_error = None
            return stats

    def list_for_project(self, project_id: str) -> list[EmailRecord]:
        return self._store.list_for_project(project_id)

    def list_unmatched(self) -> list[EmailRecord]:
        return self._store.list_unmatched()

    def assign_message(self, message_id: str, project_id: str) -> EmailRecord:
        with self._lock:
            return self._store.assign(message_id, project_id)

    def status(self) -> MailStatus:
        stored, unmatched = self._store.counts()
        return MailStatus(
            enabled=self.enabled,
            user=self._settings.user,
            poll_seconds=self._settings.poll_seconds,
            polling=self.enabled and self._settings.poll,
            lookback_days=self._settings.lookback_days,
            reason=None if self.enabled else self._settings.reason,
            last_sync_at=self.last_sync_at,
            last_error=self.last_error,
            stored=stored,
            unmatched=unmatched,
        )

    async def start(self) -> None:
        if self._client is None:
            logger.info("projects mailbox reader disabled: %s", self._settings.reason)
            return
        if not self._settings.poll:
            logger.info("projects mailbox background poll is off; POST /v1/emails/sync still runs")
            return
        if self._task is not None:
            return
        logger.info(
            "projects mailbox reader enabled for %s; polling every %s seconds",
            self._settings.user,
            self._settings.poll_seconds,
        )
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="projects-mail-poller")

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        close = getattr(self._client, "close", None)
        if close is not None:
            close()

    async def _loop(self) -> None:
        assert self._stop is not None
        while not self._stop.is_set():
            try:
                stats = await asyncio.to_thread(self.sync_once)
                logger.info(
                    "projects mailbox sync added=%s skipped=%s unmatched=%s",
                    stats.added,
                    stats.skipped,
                    stats.unmatched,
                )
            except Exception as exc:
                self.last_error = _public_error(exc)
                logger.exception("projects mailbox sync failed")
            if self._stop.is_set():
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._settings.poll_seconds)
            except asyncio.TimeoutError:
                pass


def build_mail_service() -> MailService:
    settings = load_settings()
    store = JsonEmailStore(settings.store_path)
    client = None
    if settings.enabled and settings.credentials is not None:
        from .gmail import GoogleGmailClient

        client = GoogleGmailClient(settings.credentials, user=settings.user)
    return MailService(settings, store, client)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _public_error(exc: Exception) -> str:
    text = str(exc).replace("\n", " ").strip()
    if len(text) > 240:
        text = text[:240] + "..."
    if text:
        return f"{type(exc).__name__}: {text}"
    return type(exc).__name__
