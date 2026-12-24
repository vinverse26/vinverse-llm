"""Decide which project a message belongs to.

Order, as fixed for the shared projects mailbox:

1. The first project id in the subject.
2. The first project id in the plain-text body.
3. The project id already stored for an earlier message in the same Gmail thread.
4. Otherwise the message stays unmatched.

Ids look like VV-1042. Square brackets are accepted, as in [VV-1042].
The stored id is always uppercase.
"""

from __future__ import annotations

import re

# Word boundaries keep VV-1042 from matching inside a longer token such as AVV-1042.
# "[" and "]" are not word characters, so [VV-1042] matches as well.
PROJECT_ID_RE = re.compile(r"\b(VV-\d+)\b", re.IGNORECASE)
PROJECT_ID_EXACT_RE = re.compile(r"\[?(VV-\d+)\]?", re.IGNORECASE)


def find_project_id(text: str | None) -> str | None:
    """Return the first project id in `text`, or None."""
    if not text:
        return None
    match = PROJECT_ID_RE.search(text)
    if not match:
        return None
    return match.group(1).upper()


def attribute(
    subject: str,
    body: str,
    thread_project_id: str | None,
) -> tuple[str | None, str | None]:
    """Return `(project_id, attribution)` for one message.

    `thread_project_id` is the project already chosen for an earlier message
    in this Gmail thread, or None. Subject wins over body, and either wins
    over the thread.
    """
    subject_id = find_project_id(subject)
    if subject_id:
        return subject_id, "subject"
    body_id = find_project_id(body)
    if body_id:
        return body_id, "body"
    if thread_project_id:
        return thread_project_id, "thread"
    return None, None


def canonical_project_id(value: str) -> str:
    """Accept `VV-1042` or `[VV-1042]` and return `VV-1042`.

    Raises ValueError when `value` is not a project id.
    """
    match = PROJECT_ID_EXACT_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(value)
    return match.group(1).upper()
