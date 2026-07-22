"""Model pricing for cost accounting. USD per million tokens (input, output).

Longest-prefix match against MODEL_ID; unknown models yield None (logged as a
warning upstream) rather than a silently wrong number.
"""

from __future__ import annotations

MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-4": (5.00, 25.00),  # covers 4-6 / 4-7 / 4-8
    "claude-sonnet-5": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}


def compute_cost(model_id: str, input_tokens: int, output_tokens: int) -> float | None:
    match = max(
        (prefix for prefix in MODEL_PRICING if model_id.startswith(prefix)),
        key=len,
        default=None,
    )
    if match is None:
        return None
    in_rate, out_rate = MODEL_PRICING[match]
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000
