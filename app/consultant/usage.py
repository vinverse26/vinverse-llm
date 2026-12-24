"""Token counts and optional cost.

Cost is computed only from ANTHROPIC_MODEL_PRICES. That value is a JSON object
keyed by model id, each entry `{"input_per_million": <number>, "output_per_million": <number>}`
in USD. Unknown models and a missing table produce a null cost. This module
does not ship a price list.
"""

from __future__ import annotations

import json
import os
from typing import Any

PRICES_ENV = "ANTHROPIC_MODEL_PRICES"


def usage_report(
    *,
    input_tokens: int,
    output_tokens: int,
    model: str | None,
    source: str,
) -> dict[str, Any]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "model": model,
        "cost_usd": estimate_cost_usd(model, input_tokens, output_tokens),
        "source": source,
    }


def estimate_cost_usd(model: str | None, input_tokens: int, output_tokens: int) -> float | None:
    prices = _prices().get(model or "")
    if not prices:
        return None
    try:
        input_rate = float(prices["input_per_million"])
        output_rate = float(prices["output_per_million"])
    except (KeyError, TypeError, ValueError):
        return None
    cost = (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000
    return round(cost, 6)


def usage_from_message(usage: dict | None, model: str | None) -> dict[str, Any]:
    data = usage or {}
    return usage_report(
        input_tokens=int(data.get("input_tokens") or 0),
        output_tokens=int(data.get("output_tokens") or 0),
        model=model,
        source="model",
    )


def _prices() -> dict[str, Any]:
    raw = os.getenv(PRICES_ENV, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
