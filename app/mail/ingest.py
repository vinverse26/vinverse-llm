"""Accept new Gmail messages into the store.

A Gmail message id that is already stored is skipped. The stored record is
not updated, so a later poll cannot change its project or its body.
"""

from __future__ import annotations

import logging

from .attribution import attribute
from .models import EmailRecord, IncomingMail, SyncStats
from .store import EmailStore

logger = logging.getLogger(__name__)


def ingest(messages: list[IncomingMail], store: EmailStore) -> SyncStats:
    added = 0
    skipped = 0
    unmatched = 0
    ordered = sorted(messages, key=lambda message: (message.date, message.id))
    for message in ordered:
        if not message.id:
            logger.error("skipping a Gmail message with no id")
            continue
        if store.contains(message.id):
            skipped += 1
            continue
        project_id, how = attribute(
            message.subject,
            message.body,
            store.thread_project_id(message.thread_id, message.date),
        )
        record = EmailRecord(
            id=message.id,
            thread_id=message.thread_id,
            from_address=message.from_address,
            to=message.to,
            subject=message.subject,
            date=message.date,
            body=message.body,
            project_id=project_id,
            attribution=how,
        )
        if not store.add(record):
            skipped += 1
            continue
        added += 1
        if project_id is None:
            unmatched += 1
    return SyncStats(added=added, skipped=skipped, unmatched=unmatched)
