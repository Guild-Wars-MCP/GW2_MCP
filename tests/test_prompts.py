from gw2mcp.agent.prompts import CURRENT_SYSTEM_PROMPT


def test_current_prompt_mentions_chat_codes():
    assert "search_waypoints" in CURRENT_SYSTEM_PROMPT
    assert "[&BDoBAAA=]" in CURRENT_SYSTEM_PROMPT  # inline-code example
    assert "chatlink" in CURRENT_SYSTEM_PROMPT  # event timer field
    assert "never construct or guess" in CURRENT_SYSTEM_PROMPT  # anti-hallucination
