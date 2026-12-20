"""One liveness definition for every reader of a job record.

``heartbeat_at`` is written by the worker whenever it observes activity: a
loop event, or any line arriving on the engine's stdout stream (see
:mod:`supervisor.runners.stream_driver`). A heartbeat that stops advancing
therefore means "the supervisor sees no engine output at all", not "no
displayable event was logged" — the distinction that made a healthy run look
dead while its engine kept working.

Every surface that judges liveness (the Live Run progress line, the how-now
record-keeper) reads it through this module so the threshold has exactly one
source.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

# A live job whose heartbeat is older than this reads as stalled. Matches the
# how-now sweep's "no new activity for over 15 minutes" WATCH rule.
STALE_SECONDS = 900.0


def heartbeat_age(state: Mapping[str, Any] | None, now: float | None = None) -> float:
    """Seconds since the record's last heartbeat; ``inf`` when it carries none."""
    now = time.time() if now is None else now
    try:
        beat = float((state or {}).get("heartbeat_at") or 0.0)
    except (TypeError, ValueError):
        return float("inf")
    if beat <= 0.0:
        return float("inf")
    return max(0.0, now - beat)


def is_stale(
    state: Mapping[str, Any] | None,
    now: float | None = None,
    threshold: float = STALE_SECONDS,
) -> bool:
    """True when the record's heartbeat is older than *threshold* seconds."""
    return heartbeat_age(state, now) > threshold


def describe(
    state: Mapping[str, Any] | None,
    now: float | None = None,
    threshold: float = STALE_SECONDS,
) -> dict[str, Any]:
    """``{"age": seconds since heartbeat, "stale": bool}`` — the read model."""
    age = heartbeat_age(state, now)
    return {"age": age, "stale": age > threshold}
