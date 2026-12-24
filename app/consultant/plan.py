"""Choose the next consultant question without a model call.

The platform UI stores the project and sends it back on each request as
`vinverse.project_context`, and as text in `system`. This module also reads
the conversation so a fact the user already said is not asked again.

When this returns a turn, the gateway uses it as the reply. When it returns
None, the model answers under the terse rules in `behavior.py`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

HIRE_RE = re.compile(r"\b(hire|hiring|contractor|professional)\b|\bhire someone\b", re.I)
DIY_RE = re.compile(r"\b(diy|myself|do it myself|i(?:'|’)ll do it|i will do it)\b", re.I)
PARTIAL_RE = re.compile(r"\b(part of|only part|only the|section|one side|a portion|some of the)\b", re.I)
ENTIRE_RE = re.compile(r"\b(entire|whole|all of|full)\b", re.I)
DETAIL_RE = re.compile(
    r"\b(explain|in detail|checklist|tell me more|what should i ask|walk me through|more detail)\b",
    re.I,
)
JOB_RE = re.compile(
    r"\b(install|replace|repair|fix|build|paint|gutter|roof|siding|fence|window|door|floor|plumb|electric|hvac|landscap)\w*",
    re.I,
)
STREET_RE = re.compile(r"\b(gutter|roof|siding|fence|exterior|driveway|window)\w*", re.I)
ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+[A-Za-z0-9][A-Za-z0-9 .'-]{0,40}\s(?:street|st|avenue|ave|road|rd|drive|dr|lane|ln|way|boulevard|blvd)\b",
    re.I,
)
OUTREACH_RE = re.compile(
    r"\boutreach_(all|5|10)\b|\breach out to (all|5|10|five|ten)\b",
    re.I,
)
PICTURE_RE = re.compile(r"\b(uploaded|attached|here (?:is|are) (?:a |the )?(?:picture|photo)|pictures attached)\b", re.I)


@dataclass
class Choice:
    id: str
    label: str


@dataclass
class Facts:
    delivery: str | None = None
    address: str | None = None
    scope: str | None = None
    service: str | None = None
    pictures: list[str] = field(default_factory=list)
    summary: str | None = None


@dataclass
class Turn:
    reply: str
    why: str
    options: list[Choice] = field(default_factory=list)
    next_step: str | None = None
    outreach_count: str | None = None
    service: str | None = None
    address: str | None = None


def plan_turn(
    latest: str,
    prior_user_texts: list[str],
    facts: Facts | None = None,
    *,
    providers_known: bool = False,
) -> Turn | None:
    """Return the next terse question, or None when the model should answer."""
    known = facts or Facts()
    latest = (latest or "").strip()
    prior = [text.strip() for text in prior_user_texts if text and text.strip()]
    blob = "\n".join([*prior, latest])

    if DETAIL_RE.search(latest):
        return None
    if not JOB_RE.search(blob) and not known.service and not known.summary:
        return None

    delivery = known.delivery or _delivery(blob)
    scope = known.scope or _scope(blob)
    address = known.address or _address(blob)
    pictures = list(known.pictures)
    if PICTURE_RE.search(blob):
        pictures.append("mentioned")
    service = known.service or _service(blob)
    outreach = _outreach_count(latest)

    if outreach and delivery == "hire":
        label = "all of them" if outreach == "all" else outreach
        return Turn(
            reply=(
                f"I'll prepare emails to {label} and hold them. Nothing is sent. "
                "Asking nothing further until you want them sent for real."
            ),
            why="You chose how many companies to contact.",
            next_step="confirm_outreach",
            outreach_count=outreach,
            service=service,
            address=address,
        )

    if delivery is None:
        if prior:
            reply = "Do you want to do this yourself, or hire someone? Asking because I still need that choice."
            why = "The last message did not say whether you will do the work or hire it out."
        else:
            reply = "Do you want to do this yourself, or hire someone? Asking so I follow the path you want."
            why = "DIY and hiring need different next steps."
        return Turn(
            reply=reply,
            why=why,
            options=[
                Choice("diy", "I'll do it myself"),
                Choice("hire", "Hire someone"),
            ],
            next_step="ask_delivery",
            service=service,
        )

    if scope == "partial" and not pictures:
        return Turn(
            reply=(
                "Please upload pictures of the part that needs work. "
                "Asking because only that part matters, not the whole property."
            ),
            why="A partial scope cannot be judged from a street view of the whole property.",
            next_step="ask_pictures",
            service=service,
            address=address,
        )

    street_visible = bool(STREET_RE.search(blob) or service)
    if delivery == "hire" and street_visible and scope != "partial" and not address:
        return Turn(
            reply=(
                "What's the property address? "
                "Asking so a contractor can see it on Street View instead of you measuring."
            ),
            why="The whole exterior is visible from the street, so measurements are not needed yet.",
            next_step="ask_address",
            service=service,
        )

    if delivery == "diy" and _just_choice(latest):
        return Turn(
            reply="What do you want to handle first? Asking so I don't walk through the whole job.",
            why="You are doing the work, so the next step is the part you choose.",
            service=service,
        )

    if delivery == "hire" and address and scope != "partial":
        if providers_known:
            return Turn(
                reply=(
                    "Companies for that address are ready. Reach out to all, to 5, or to 10? "
                    "Asking before any email is sent."
                ),
                why="You asked to hire, and the address is enough to choose who to contact.",
                options=[
                    Choice("outreach_all", "Reach out to all"),
                    Choice("outreach_5", "Reach out to 5"),
                    Choice("outreach_10", "Reach out to 10"),
                ],
                next_step="offer_outreach",
                service=service,
                address=address,
            )
        return Turn(
            reply=(
                "I can look up companies that serve that address and keep their links ready. "
                "I will not contact anyone yet."
            ),
            why="The job, the decision to hire, and the address are enough to search.",
            options=[Choice("search_bidders", "Find local companies")],
            next_step="search_bidders",
            service=service,
            address=address,
        )

    return None


def _delivery(text: str) -> str | None:
    # Hire wins when both appear, so "don't DIY, hire someone" is hire.
    if HIRE_RE.search(text):
        return "hire"
    if DIY_RE.search(text):
        return "diy"
    return None


def _scope(text: str) -> str | None:
    if PARTIAL_RE.search(text):
        return "partial"
    if ENTIRE_RE.search(text):
        return "entire"
    return None


def _address(text: str) -> str | None:
    match = ADDRESS_RE.search(text)
    if not match:
        return None
    return match.group(0).strip()


def _service(text: str) -> str | None:
    if re.search(r"gutter", text, re.I):
        return "gutter installation"
    if re.search(r"roof", text, re.I):
        return "roof work"
    if re.search(r"siding", text, re.I):
        return "siding"
    if re.search(r"fence", text, re.I):
        return "fencing"
    if JOB_RE.search(text):
        return "home repair"
    return None


def _outreach_count(text: str) -> str | None:
    match = OUTREACH_RE.search(text or "")
    if not match:
        return None
    raw = (match.group(1) or match.group(2) or "").lower()
    if raw in {"5", "five"}:
        return "5"
    if raw in {"10", "ten"}:
        return "10"
    if raw == "all":
        return "all"
    return None


def _just_choice(text: str) -> bool:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return len(words) <= 4 and (_delivery(text) is not None)
