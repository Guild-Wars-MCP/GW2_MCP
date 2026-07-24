from gw2mcp.agent.costs import compute_cost


def test_sonnet_pricing():
    # 1M in + 1M out at $3/$15
    assert compute_cost("anthropic", "claude-sonnet-5", 1_000_000, 1_000_000) == 18.0


def test_prefix_match_covers_dated_ids():
    assert compute_cost("anthropic", "claude-haiku-4-5-20251001", 1_000_000, 0) == 1.0


def test_longest_prefix_wins():
    # claude-sonnet-5 must not fall through to a shorter unrelated prefix
    assert compute_cost("anthropic", "claude-sonnet-5", 2_000_000, 0) == 6.0


def test_openai_pricing():
    # 1M in + 1M out at $2.50/$15
    assert compute_cost("openai", "gpt-5.6-terra", 1_000_000, 1_000_000) == 17.5


def test_openrouter_vendor_prefixed_id():
    assert compute_cost("openrouter", "anthropic/claude-sonnet-5", 1_000_000, 0) == 3.0


def test_unknown_model_returns_none():
    assert compute_cost("anthropic", "some-future-model", 1000, 1000) is None


def test_same_model_id_unknown_under_other_provider():
    # Pricing is keyed by (provider, model): a bare Anthropic id is NOT a
    # valid OpenRouter id (those are vendor-prefixed) and must not match.
    assert compute_cost("openrouter", "claude-sonnet-5", 1000, 1000) is None


def test_unknown_provider_returns_none():
    assert compute_cost("bogus", "claude-sonnet-5", 1000, 1000) is None
