from gw2mcp.agent.costs import compute_cost


def test_sonnet_pricing():
    # 1M in + 1M out at $3/$15
    assert compute_cost("claude-sonnet-5", 1_000_000, 1_000_000) == 18.0


def test_prefix_match_covers_dated_ids():
    assert compute_cost("claude-haiku-4-5-20251001", 1_000_000, 0) == 1.0


def test_longest_prefix_wins():
    # claude-sonnet-5 must not fall through to a shorter unrelated prefix
    assert compute_cost("claude-sonnet-5", 2_000_000, 0) == 6.0


def test_unknown_model_returns_none():
    assert compute_cost("some-future-model", 1000, 1000) is None
