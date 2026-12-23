"""Persistence for projects-mailbox records.

`EmailStore` is the whole surface the poller and the HTTP routes use.
`JsonEmailStore` writes one JSON file. A database store can replace it by
implementing the same methods; nothing else should open the file.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Protocol

from .models import EmailRecord

logger = logging.getLogger(__name__)


class EmailStore(Protocol):
    def contains(self, message_id: str) -> bool:
        """True when this Gmail message id was already accepted."""

    def add(self, record: EmailRecord) -> bool:
        """Store `record` once. Return False when the id is already stored."""

    def get(self, message_id: str) -> EmailRecord | None:
        """Return the stored record, or None."""

    def list_for_project(self, project_id: str) -> list[EmailRecord]:
        """Messages attributed to `project_id`, newest first."""

    def list_unmatched(self) -> list[EmailRecord]:
        """Messages with no project id, newest first."""

    def thread_project_id(self, thread_id: str, on_or_before: str | None = None) -> str | None:
        """Project id of the latest stored message in the thread on or before a date.

        `on_or_before` is the date of the message being attributed. A stored
        message with a later date is not an earlier message, so it does not
        count. An empty `on_or_before` does not filter.
        """

    def assign(self, message_id: str, project_id: str) -> EmailRecord:
        """Set the message's project id. Raise KeyError when it is not stored.

        Also attributes still-unmatched messages in the same thread. Messages
        that already have a project id are left as they are.
        """

    def get_history_id(self) -> str | None:
        """Gmail history cursor, or None before the first successful sync."""

    def set_history_id(self, history_id: str) -> None:
        """Record the history cursor from the last successful Gmail read."""

    def counts(self) -> tuple[int, int]:
        """Return `(stored, unmatched)`."""


class JsonEmailStore:
    """EmailStore backed by a single JSON file.

    Writes are atomic (temp file, then replace). The processed-message set
    is the set of ids in `messages`; a Gmail id already in the file is not
    changed by a later sync.
    """

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._messages: dict[str, EmailRecord] = {}
        self._history_id: str | None = None
        self._load()

    def contains(self, message_id: str) -> bool:
        with self._lock:
            return message_id in self._messages

    def add(self, record: EmailRecord) -> bool:
        with self._lock:
            if record.id in self._messages:
                return False
            self._messages[record.id] = record.model_copy()
            self._flush()
            return True

    def get(self, message_id: str) -> EmailRecord | None:
        with self._lock:
            record = self._messages.get(message_id)
            return None if record is None else record.model_copy()

    def list_for_project(self, project_id: str) -> list[EmailRecord]:
        with self._lock:
            matched = [
                record.model_copy()
                for record in self._messages.values()
                if record.project_id == project_id
            ]
        return _newest_first(matched)

    def list_unmatched(self) -> list[EmailRecord]:
        with self._lock:
            matched = [
                record.model_copy() for record in self._messages.values() if record.project_id is None
            ]
        return _newest_first(matched)

    def thread_project_id(self, thread_id: str, on_or_before: str | None = None) -> str | None:
        with self._lock:
            matched = [
                record
                for record in self._messages.values()
                if record.thread_id == thread_id
                and record.project_id
                and (not on_or_before or record.date <= on_or_before)
            ]
        if not matched:
            return None
        matched.sort(key=lambda record: (record.date, record.id))
        return matched[-1].project_id

    def assign(self, message_id: str, project_id: str) -> EmailRecord:
        with self._lock:
            current = self._messages.get(message_id)
            if current is None:
                raise KeyError(message_id)
            self._messages[message_id] = current.model_copy(
                update={"project_id": project_id, "attribution": "manual"}
            )
            for other_id, other in list(self._messages.items()):
                if other.thread_id == current.thread_id and other.project_id is None:
                    self._messages[other_id] = other.model_copy(
                        update={"project_id": project_id, "attribution": "thread"}
                    )
            self._flush()
            return self._messages[message_id].model_copy()

    def get_history_id(self) -> str | None:
        with self._lock:
            return self._history_id

    def set_history_id(self, history_id: str) -> None:
        with self._lock:
            self._history_id = history_id
            self._flush()

    def counts(self) -> tuple[int, int]:
        with self._lock:
            unmatched = sum(1 for record in self._messages.values() if record.project_id is None)
            return len(self._messages), unmatched

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text())
        except json.JSONDecodeError:
            backup = self._path.with_name(self._path.name + ".bad")
            logger.error("mail store %s is not valid JSON; renamed it to %s", self._path, backup)
            self._path.replace(backup)
            return
        if not isinstance(raw, dict):
            return
        history_id = raw.get("history_id")
        self._history_id = str(history_id) if history_id else None
        for item in raw.get("messages") or []:
            try:
                record = EmailRecord.model_validate(item)
            except (TypeError, ValueError):
                logger.error("skipping an unreadable mail record in %s", self._path)
                continue
            if record.id:
                self._messages[record.id] = record

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "history_id": self._history_id,
            "messages": [
                record.model_dump(by_alias=True)
                for record in sorted(self._messages.values(), key=lambda record: (record.date, record.id))
            ],
        }
        temporary = self._path.with_suffix(self._path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n")
        temporary.replace(self._path)


def _newest_first(records: list[EmailRecord]) -> list[EmailRecord]:
    return sorted(records, key=lambda record: (record.date, record.id), reverse=True)
