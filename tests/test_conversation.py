"""ConversationStore unit tests (spec: 2026-07-29-discord-session-memory-design)."""

from __future__ import annotations

from gw2mcp.agent.conversation import SWEEP_THRESHOLD, ConversationStore, QAPair


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _store(clock, ttl_s=1800.0, max_turns=5, answer_max_chars=4000) -> ConversationStore:
    return ConversationStore(
        ttl_s=ttl_s, max_turns=max_turns, answer_max_chars=answer_max_chars, clock=clock
    )


def test_get_unknown_key_returns_empty():
    assert _store(FakeClock()).get("u1:g1") == []


def test_append_then_get_roundtrips():
    store = _store(FakeClock())
    store.append("u1:g1", "q1", "a1")
    assert store.get("u1:g1") == [QAPair("q1", "a1")]


def test_ttl_measured_from_last_activity():
    clock = FakeClock()
    store = _store(clock)
    store.append("u1:g1", "q1", "a1")
    clock.now += 1700
    store.append("u1:g1", "q2", "a2")  # extends the session
    clock.now += 1700
    assert len(store.get("u1:g1")) == 2  # 1700s since last activity: alive
    clock.now += 1801
    assert store.get("u1:g1") == []  # past TTL: gone


def test_expired_session_starts_fresh_on_append():
    clock = FakeClock()
    store = _store(clock)
    store.append("u1:g1", "q1", "a1")
    clock.now += 1801
    store.append("u1:g1", "q2", "a2")
    assert store.get("u1:g1") == [QAPair("q2", "a2")]


def test_turn_cap_drops_oldest():
    store = _store(FakeClock(), max_turns=2)
    store.append("k", "q1", "a1")
    store.append("k", "q2", "a2")
    store.append("k", "q3", "a3")
    assert store.get("k") == [QAPair("q2", "a2"), QAPair("q3", "a3")]


def test_answer_truncated_to_max_chars():
    store = _store(FakeClock(), answer_max_chars=10)
    store.append("k", "q", "x" * 50)
    assert store.get("k") == [QAPair("q", "x" * 10)]


def test_reset_clears_and_is_idempotent():
    store = _store(FakeClock())
    store.append("k", "q", "a")
    store.reset("k")
    assert store.get("k") == []
    store.reset("k")  # missing key: no error


def test_sweep_evicts_expired_sessions_when_store_grows():
    clock = FakeClock()
    store = _store(clock)
    for i in range(SWEEP_THRESHOLD):
        store.append(f"old{i}", "q", "a")
    clock.now += 1801
    store.append("new", "q", "a")  # crosses threshold -> sweep
    assert len(store._sessions) == 1  # sweep actually evicted; get()'s lazy purge can't mask it
    assert store.get("new") == [QAPair("q", "a")]
    assert store.get("old0") == []


def test_settings_defaults(settings):
    assert settings.conversation_ttl_s == 1800.0
    assert settings.conversation_max_turns == 5
    assert settings.conversation_answer_max_chars == 4000
