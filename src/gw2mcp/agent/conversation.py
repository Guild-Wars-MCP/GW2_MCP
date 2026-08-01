"""In-memory per-user conversation sessions for /gw2 follow-up questions.

Stores only (question, answer_text) string pairs — never provider-native
history objects — so sessions are provider-neutral, tiny, and survive an
LLM_PROVIDER switch (spec: 2026-07-29-discord-session-memory-design).
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, NamedTuple

SWEEP_THRESHOLD = 1000


class QAPair(NamedTuple):
    question: str
    answer: str


class _Session:
    __slots__ = ("turns", "last_active")

    def __init__(self, max_turns: int, now: float) -> None:
        self.turns: deque[QAPair] = deque(maxlen=max_turns)
        self.last_active = now


class ConversationStore:
    def __init__(
        self,
        *,
        ttl_s: float,
        max_turns: int,
        answer_max_chars: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_turns = max_turns
        self._answer_max_chars = answer_max_chars
        self._clock = clock
        self._sessions: dict[str, _Session] = {}

    def get(self, key: str) -> list[QAPair]:
        session = self._sessions.get(key)
        if session is None:
            return []
        if self._clock() - session.last_active > self._ttl_s:
            del self._sessions[key]
            return []
        return list(session.turns)

    def append(self, key: str, question: str, answer: str) -> None:
        now = self._clock()
        session = self._sessions.get(key)
        if session is None or now - session.last_active > self._ttl_s:
            session = _Session(self._max_turns, now)
            self._sessions[key] = session
        session.turns.append(QAPair(question, answer[: self._answer_max_chars]))
        session.last_active = now
        if len(self._sessions) > SWEEP_THRESHOLD:
            self._sweep(now)

    def reset(self, key: str) -> None:
        self._sessions.pop(key, None)

    def _sweep(self, now: float) -> None:
        expired = [k for k, s in self._sessions.items() if now - s.last_active > self._ttl_s]
        for k in expired:
            del self._sessions[k]
