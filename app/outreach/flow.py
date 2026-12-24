"""Connect a consultant turn to search and held email.

Search runs only when the turn says the project is ready. Email is held, never
sent. A missing project id skips the write and says so in the reply.
"""

from __future__ import annotations

import os
from pathlib import Path

from app.consultant.plan import Choice, Turn, plan_turn
from app.consultant.reply import facts_from_request, user_texts
from app.mail.attribution import canonical_project_id
from app.outreach.mail import build_drafts, hold_reason, select_providers
from app.outreach.search import ConfiguredProviderSearch
from app.outreach.store import OutreachStore


def resolve_turn(turn: Turn, project_id: str | None, payload) -> Turn:
    store = _store()
    key = _project_key(project_id)
    if turn.next_step == "search_bidders" and turn.service and turn.address:
        result = ConfiguredProviderSearch().search(service=turn.service, address=turn.address, limit=10)
        if result.providers and key:
            store.save_providers(key, [item.as_dict() for item in result.providers])
            texts = user_texts(payload)
            latest = texts[-1] if texts else ""
            prior = texts[:-1] if texts else []
            offered = plan_turn(latest, prior, facts_from_request(payload), providers_known=True)
            return offered or turn
        if not result.available:
            turn.reply = "I can't look up companies yet, because search isn't configured. Nothing was contacted."
            turn.why = result.reason or turn.why
        return turn

    if turn.next_step == "confirm_outreach":
        if not key:
            turn.reply = (
                "Send vinverse.project_id so the subject can carry it. "
                "Asking because replies are filed by that id."
            )
            turn.options = []
            turn.next_step = None
            return turn
        providers = store.providers(key)
        if not providers:
            turn.reply = (
                "I don't have companies saved yet. Find local companies first. "
                "Asking so I don't email anyone without a list."
            )
            turn.why = "Outreach needs a saved provider list."
            turn.options = [Choice("search_bidders", "Find local companies")]
            turn.next_step = "search_bidders"
            return turn
        chosen = select_providers(providers, turn.outreach_count or "all")
        facts = facts_from_request(payload)
        drafts = build_drafts(
            project_id=key,
            service=turn.service or facts.service or "the work",
            address=turn.address or facts.address,
            details=facts.summary or "",
            providers=chosen,
            pictures=[],
        )
        store.save_drafts(key, drafts)
        turn.reply = f"Held {len(drafts)} emails. Nothing was sent. Sending isn't authorized yet."
        turn.why = hold_reason()
        turn.options = []
        return turn
    return turn


def _store() -> OutreachStore:
    path = Path(os.getenv("OUTREACH_STORE_PATH", "").strip() or "data/outreach.json")
    return OutreachStore(path)


def _project_key(project_id: str | None) -> str | None:
    if not project_id:
        return None
    try:
        return canonical_project_id(project_id)
    except ValueError:
        return project_id.strip() or None
