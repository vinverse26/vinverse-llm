"""JSON store for saved providers and held outreach drafts.

Draft bodies are kept here. They are not sent. `data/` is gitignored.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path


class OutreachStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._projects: dict[str, dict] = {}
        self._load()

    def providers(self, project_id: str) -> list[dict]:
        with self._lock:
            return list(self._projects.get(project_id, {}).get("providers") or [])

    def save_providers(self, project_id: str, providers: list[dict]) -> None:
        with self._lock:
            project = self._projects.setdefault(project_id, {"providers": [], "drafts": []})
            project["providers"] = providers
            self._flush()

    def drafts(self, project_id: str) -> list[dict]:
        with self._lock:
            return list(self._projects.get(project_id, {}).get("drafts") or [])

    def save_drafts(self, project_id: str, drafts: list[dict]) -> None:
        with self._lock:
            project = self._projects.setdefault(project_id, {"providers": [], "drafts": []})
            project["drafts"] = drafts
            self._flush()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text())
        except json.JSONDecodeError:
            return
        projects = raw.get("projects") if isinstance(raw, dict) else None
        if isinstance(projects, dict):
            self._projects = projects

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "projects": self._projects}
        temporary = self._path.with_suffix(self._path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n")
        temporary.replace(self._path)
