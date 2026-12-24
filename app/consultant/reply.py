"""Apply consultant triage to a gateway request."""

from __future__ import annotations

from app.cors import is_ui_origin
from app.prompts import extract_json

from .plan import Facts, Turn, plan_turn
from .usage import usage_report


def consultant_enabled(payload, origin: str | None) -> bool:
    """UI chats use triage. Other callers stay a raw gateway unless they opt in."""
    flag = getattr(payload.vinverse, "consultant", None)
    if flag is False:
        return False
    if flag is True:
        return True
    return is_ui_origin(origin)


def facts_from_request(payload) -> Facts:
    context = getattr(payload.vinverse, "project_context", None)
    if context is None:
        return Facts()
    return Facts(
        delivery=context.delivery,
        address=context.address,
        scope=context.scope,
        service=context.service,
        pictures=list(context.pictures or []),
        summary=context.summary,
    )


def user_texts(payload) -> list[str]:
    texts = []
    for message in payload.messages:
        if message.role != "user":
            continue
        content = message.content
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            chunks = []
            for block in content:
                if isinstance(block, dict) and block.get("type", "text") == "text" and block.get("text"):
                    chunks.append(str(block["text"]))
            if chunks:
                texts.append("\n".join(chunks))
    return texts


def planned_turn(payload, *, providers_known: bool = False) -> Turn | None:
    texts = user_texts(payload)
    if not texts:
        return None
    return plan_turn(texts[-1], texts[:-1], facts_from_request(payload), providers_known=providers_known)


def parse_model_reply(text: str) -> tuple[str, list[dict], str | None]:
    """If the model returned consultant JSON, split out the visible reply."""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return text, [], None
    parsed = extract_json(stripped)
    reply = parsed.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return text, [], None
    options = []
    for item in parsed.get("options") or []:
        if isinstance(item, dict) and item.get("id") and item.get("label"):
            options.append({"id": str(item["id"]), "label": str(item["label"])})
    why = parsed.get("why") if isinstance(parsed.get("why"), str) else None
    return reply, options, why


def triage_message(model: str, turn: Turn, api_version: str) -> dict:
    usage = usage_report(input_tokens=0, output_tokens=0, model=model, source="triage")
    return {
        "id": "msg_triage",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": turn.reply}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "vinverse": {
            "steps": 0,
            "tools_offered": [],
            "tool_calls": [],
            "stopped_reason": None,
            "usage_total": {"input_tokens": 0, "output_tokens": 0},
            "api_version": api_version,
            "options": [{"id": option.id, "label": option.label} for option in turn.options],
            "why": turn.why,
            "next_step": turn.next_step,
            "usage": usage,
        },
    }
