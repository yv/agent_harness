"""The classes of what a command does, from the least to the most that has to be asked for."""

from __future__ import annotations

from enum import StrEnum


class Effect(StrEnum):
    READ = "read"
    WRITE = "write"
    UNKNOWN = "unknown"
    DESTRUCTIVE = "destructive"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Effect.READ: 0, Effect.WRITE: 1, Effect.UNKNOWN: 2, Effect.DESTRUCTIVE: 3}


def strictest(*effects: Effect) -> Effect:
    return max(effects, key=lambda e: e.rank, default=Effect.READ)
