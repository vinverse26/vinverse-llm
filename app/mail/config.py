"""Environment for the projects mailbox reader.

The reader is disabled, and the rest of the service still starts, when
neither key variable is set or the key cannot be loaded. Key material is
never written to a log line or to `MailSettings.reason`.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KEY_JSON = "GOOGLE_PROJECTS_MAIL_KEY_JSON"
KEY_FILE = "GOOGLE_PROJECTS_MAIL_KEY_FILE"
USER = "GOOGLE_PROJECTS_MAIL_USER"
POLL_SECONDS = "GOOGLE_PROJECTS_MAIL_POLL_SECONDS"
POLL_ENABLED = "GOOGLE_PROJECTS_MAIL_POLL"
LOOKBACK_DAYS = "GOOGLE_PROJECTS_MAIL_LOOKBACK_DAYS"
STORE_PATH = "GOOGLE_PROJECTS_MAIL_STORE_PATH"

DEFAULT_USER = "projects@vinverse.ai"
DEFAULT_POLL_SECONDS = 60
DEFAULT_LOOKBACK_DAYS = 7
DEFAULT_STORE_PATH = Path("data/projects_mail.json")

# Domain-wide delegation is granted for this scope only. Do not add a scope
# that can send, delete, or modify mail.
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SCOPES = (GMAIL_READONLY_SCOPE,)

NOT_CONFIGURED = f"Set {KEY_JSON} or {KEY_FILE}."


@dataclass
class MailSettings:
    enabled: bool
    user: str
    poll_seconds: int
    poll: bool
    lookback_days: int
    store_path: Path
    reason: str | None = None
    credentials: Any = field(default=None, repr=False)


def load_settings() -> MailSettings:
    user = os.getenv(USER, "").strip() or DEFAULT_USER
    poll_seconds = _positive_int(POLL_SECONDS, DEFAULT_POLL_SECONDS)
    poll = _flag(POLL_ENABLED, default=True)
    lookback_days = _positive_int(LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS)
    store_raw = os.getenv(STORE_PATH, "").strip()
    store_path = Path(store_raw) if store_raw else DEFAULT_STORE_PATH
    credentials, reason = _load_credentials(user)
    return MailSettings(
        enabled=credentials is not None,
        user=user,
        poll_seconds=poll_seconds,
        poll=poll,
        lookback_days=lookback_days,
        store_path=store_path,
        reason=reason,
        credentials=credentials,
    )


def _load_credentials(user: str) -> tuple[Any, str | None]:
    raw = os.getenv(KEY_JSON, "").strip()
    file_path = os.getenv(KEY_FILE, "").strip()
    if raw:
        if file_path:
            logger.info("%s is set; ignoring %s", KEY_JSON, KEY_FILE)
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            logger.error("%s is not valid JSON; projects mailbox reader disabled", KEY_JSON)
            return None, f"{KEY_JSON} is not valid JSON."
        return _credentials_from_info(info, user)
    if file_path:
        path = Path(file_path)
        if not path.is_file():
            logger.error("%s %s does not exist; projects mailbox reader disabled", KEY_FILE, path)
            return None, f"{KEY_FILE} does not exist."
        try:
            info = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            logger.error("%s %s could not be read; projects mailbox reader disabled", KEY_FILE, path)
            return None, f"{KEY_FILE} could not be read."
        return _credentials_from_info(info, user)
    return None, NOT_CONFIGURED


def _credentials_from_info(info: object, user: str) -> tuple[Any, str | None]:
    if not isinstance(info, dict):
        logger.error("projects mailbox key is not a JSON object; reader disabled")
        return None, "The service account key could not be loaded."
    try:
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_info(info, scopes=list(SCOPES))
    except ImportError:
        logger.error("google-auth is not installed; projects mailbox reader disabled")
        return None, "google-auth is not installed."
    except Exception:
        # The exception text from a malformed key can quote the key itself.
        logger.error("projects mailbox service account key could not be loaded; reader disabled")
        return None, "The service account key could not be loaded."
    return credentials.with_subject(user), None


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    logger.error("%s=%s is not a boolean; using %s", name, raw, default)
    return default


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.error("%s=%s is not an integer; using %s", name, raw, default)
        return default
    if value <= 0:
        logger.error("%s must be positive; using %s", name, default)
        return default
    return value
