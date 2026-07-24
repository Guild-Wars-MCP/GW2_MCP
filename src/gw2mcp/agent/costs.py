"""Model pricing for cost accounting. USD per million tokens (input, output).

Keyed by provider, then longest-prefix match against MODEL_ID; an unknown
(provider, model) pair yields None. AgentCore treats None as a startup error
(fail-closed, spec §6.6): a model must be deliberately priced here before it
can spend against the monthly budget. Verify rates against the provider's
current published pricing when adding entries — a wrong rate silently skews
the $50 kill-switch.
"""

from __future__ import annotations

MODEL_PRICING: dict[str, dict[str, tuple[float, float]]] = {
    "anthropic": {
        "claude-fable-5": (10.00, 50.00),
        "claude-opus-4": (5.00, 25.00),  # covers 4-6 / 4-7 / 4-8
        "claude-sonnet-5": (3.00, 15.00),
        "claude-sonnet-4": (3.00, 15.00),
        "claude-haiku-4-5": (1.00, 5.00),
    },
    "openai": {
        # Rates as of 2026-07 (openai.com/api/pricing).
        "gpt-5.6-sol": (5.00, 30.00),
        "gpt-5.6-terra": (2.50, 15.00),
        "gpt-5.6-luna": (1.00, 6.00),
        "gpt-5.4-mini": (0.75, 4.50),
        "gpt-5.4-nano": (0.20, 1.25),
        "gpt-5.4": (2.50, 15.00),
    },
    "openrouter": {
        # OpenRouter ids are vendor-prefixed and per-token rates mirror the
        # upstream provider. Add entries (with rates from openrouter.ai/models)
        # as models are approved for use.
        "anthropic/claude-sonnet-5": (3.00, 15.00),
        "anthropic/claude-haiku-4.5": (1.00, 5.00),
        "deepseek/deepseek-v4-pro": (0.435, 0.87),
    },
}


def compute_cost(
    provider: str, model_id: str, input_tokens: int, output_tokens: int
) -> float | None:
    table = MODEL_PRICING.get(provider, {})
    match = max(
        (prefix for prefix in table if model_id.startswith(prefix)),
        key=len,
        default=None,
    )
    if match is None:
        return None
    in_rate, out_rate = table[match]
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000
