"""Keep pytest from reading the real projects mailbox.

`app.main` calls load_dotenv() on import, and dotenv does not override
variables that are already set. Clearing the key variables here, before
test modules import the app, keeps a developer's `.env` or shell from
turning the reader on during tests. Tests that need a key set it themselves
with monkeypatch, and they still must not call Google.
"""

from __future__ import annotations

import os

os.environ["GOOGLE_PROJECTS_MAIL_KEY_JSON"] = ""
os.environ["GOOGLE_PROJECTS_MAIL_KEY_FILE"] = ""
os.environ.setdefault(
    "GOOGLE_PROJECTS_MAIL_STORE_PATH",
    f"/tmp/vinverse-projects-mail-pytest-{os.getpid()}.json",
)
os.environ["GOOGLE_PROJECTS_MAIL_POLL"] = "false"
os.environ.setdefault(
    "OUTREACH_STORE_PATH",
    f"/tmp/vinverse-outreach-pytest-{os.getpid()}.json",
)
os.environ.setdefault("GOOGLE_PROJECTS_MAIL_POLL_SECONDS", "3600")
