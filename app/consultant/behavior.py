"""Rules appended to the Master Consultant system prompt.

Triage questions are produced by `plan_turn` and do not call the model.
The model is used only when the user asks for detail or the next step is
not one of those questions. These rules still bind that answer.
"""

from __future__ import annotations

from .plan import Facts

BEHAVIOR_RULES = """
Vinverse consultant behavior, which overrides a longer style above:
- Be quick and precise. One or two short sentences. No checklists, no essays, no repeated questions.
- Let the user drive. Do not ask why they want the work, what is driving it, or about foundation, erosion, leaks, or resale unless they bring that up.
- Ask the bare minimum, and in the same sentence say why you are asking.
- For work the user could do or hire out, the first question is whether they will do it themselves or hire someone. Do not ask it again once they have answered.
- If a contractor could see the whole job on a map or Street View (entire roof, all the gutters, whole exterior), ask for the property address. Do not ask for measurements or a house description.
- If only part of the job needs work, ask for pictures of that part. Do not ask for the whole property.
- Use facts already in the conversation and in KNOWN FACTS. Do not ask for them again.
- When you offer a choice, keep the reply short. The service adds clickable options separately.
- Do not say you contacted a vendor. Outreach waits for the user to choose all, 5, or 10.
- If the user asks for detail, then answer that question directly, still without a lecture.
Return JSON only, no markdown:
{"reply": "<text the user sees>", "why": "<short reason for any question, or null>", "options": [{"id": "<id>", "label": "<button label>"}]}
options is an empty list when there is no choice. The reply must already include the why.
""".strip()


def augment_system(system: object, facts: Facts) -> str:
    """Keep the caller's system text and append the behavior rules and known facts."""
    if isinstance(system, str) and system.strip():
        base = system.strip()
    elif isinstance(system, list):
        chunks = []
        for block in system:
            if isinstance(block, dict) and block.get("text"):
                chunks.append(str(block["text"]))
            elif isinstance(block, str):
                chunks.append(block)
        base = "\n\n".join(chunk.strip() for chunk in chunks if chunk.strip())
    else:
        base = ""
    parts = [part for part in (base, BEHAVIOR_RULES, _facts_block(facts)) if part]
    return "\n\n".join(parts)


def _facts_block(facts: Facts) -> str:
    lines = []
    if facts.summary:
        lines.append(f"summary: {facts.summary}")
    if facts.delivery:
        lines.append(f"delivery: {facts.delivery}")
    if facts.address:
        lines.append(f"address: {facts.address}")
    if facts.scope:
        lines.append(f"scope: {facts.scope}")
    if facts.service:
        lines.append(f"service: {facts.service}")
    if facts.pictures:
        lines.append("pictures: " + ", ".join(facts.pictures))
    if not lines:
        return ""
    return "KNOWN FACTS (do not ask again):\n" + "\n".join(lines)
