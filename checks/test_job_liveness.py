"""Liveness contract: dropped events still heartbeat, engine output counts.

The 2026-12-15 incident: a healthy run's ``heartbeat_at`` froze for 16 minutes
while its codex engine kept emitting events, because the heartbeat was written
only for events the recorder kept, and the stream driver discarded every
engine line that produced no displayable event.

Contracts under test:

- an event the recorder drops (heartbeat level) still refreshes
  ``heartbeat_at``, and never reaches the log — in either recorder mode;
- engine stdout lines that yield nothing displayable produce a throttled
  heartbeat event;
- every reader shares one staleness rule (:mod:`services.jobs.liveness`).
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from services.jobs import hownow
from services.jobs import job_manager as jm
from services.jobs import liveness
from services.jobs.state_store import JobStateStore
from supervisor.runners import stream_driver
from supervisor.runners.codex_support.stream import classify_line
from supervisor.utils.config import SupervisorConfig


# ------------------------------------------------------------- job worker -- #


def _run_heartbeat_only_job(tmp_path, monkeypatch, log_detail: str):
    """Drive the real worker with a loop that emits heartbeat events only."""
    store_dir = tmp_path / ".job_store"
    store = JobStateStore(str(store_dir))
    manager = jm.JobManager(store_dir=str(store_dir), max_parallel_jobs=1)
    job_id = "run_hb00001"
    advanced: list[float] = []

    class _HeartbeatOnlyLoop:
        def __init__(self, config):
            self.runner = None

        def run_streaming(self):
            deadline = time.time() + 10
            first = None
            while time.time() < deadline:
                state = store.get_job_state(job_id) or {}
                beat = float(state.get("heartbeat_at") or 0.0)
                if first is None:
                    first = beat
                elif beat > first:
                    advanced.append(beat)
                    break
                yield {"level": "heartbeat", "msg": "engine active"}
                time.sleep(0.02)
            yield {"level": "success", "msg": "ok"}

    monkeypatch.setattr(jm, "SupervisorLoop", _HeartbeatOnlyLoop)
    monkeypatch.setattr(jm, "_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    # The worker's final cleanup must never touch the real process ledger.
    monkeypatch.setattr(
        "supervisor.runtime.process_control.terminate_run",
        lambda run_id, reason="": 0,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    config = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=workspace,
        log_detail=log_detail,
    )
    manager._worker(job_id, "run", config, threading.Event(), {}, True)
    return store, job_id, advanced


@pytest.mark.parametrize("log_detail", ["headline", "full"])
def test_dropped_events_still_refresh_the_heartbeat(
    tmp_path, monkeypatch, log_detail
):
    store, job_id, advanced = _run_heartbeat_only_job(
        tmp_path, monkeypatch, log_detail
    )

    assert advanced, (
        "heartbeat_at never advanced while only recorder-dropped events flowed"
    )
    levels = [event.get("level") for event in store.get_logs(job_id)]
    assert "heartbeat" not in levels, (
        "liveness is state-only: heartbeat events must never reach the log"
    )


# ---------------------------------------------------------- stream driver -- #


class _FakeProc:
    def __init__(self, lines):
        self.stdout = iter(lines)
        self.stderr = None
        self.returncode = 0

    def wait(self, timeout=None):  # noqa: ARG002 - the driver reaps by signature
        return 0


def _consume(lines, monkeypatch, heartbeat_seconds: float) -> list[dict]:
    monkeypatch.setattr(
        stream_driver, "_ACTIVITY_HEARTBEAT_SECONDS", heartbeat_seconds
    )
    events: list[dict] = []
    stream = stream_driver.consume_process_stream(
        _FakeProc(lines),
        classify_line=classify_line,
        timeout=30,
    )
    for event in stream:
        events.append(event)
    return events


def _line(event: dict) -> str:
    return json.dumps(event) + "\n"


def test_silent_engine_output_still_proves_life(monkeypatch):
    events = _consume(
        [
            _line({"type": "turn.started"}),
            _line({"type": "item.started", "item": {"type": "command_execution"}}),
        ],
        monkeypatch,
        0.0,
    )

    beats = [e for e in events if e.get("level") == "heartbeat"]
    assert len(beats) == 2, events
    assert all("line(s) seen" in e["msg"] for e in beats)
    assert not [e for e in events if e.get("level") in ("tool", "agent_thought")]


def test_activity_heartbeat_is_throttled(monkeypatch):
    events = _consume(
        [_line({"type": "turn.started"}) for _ in range(5)],
        monkeypatch,
        30.0,
    )

    assert events == [], "a fast burst must not emit activity heartbeats"


def test_displayable_events_do_not_emit_an_activity_heartbeat(monkeypatch):
    events = _consume(
        [
            _line(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "echo hi",
                        "status": "completed",
                        "exit_code": 0,
                    },
                }
            )
        ],
        monkeypatch,
        0.0,
    )

    assert [e.get("level") for e in events] == ["tool"]


# --------------------------------------------------------- one shared rule -- #


def test_describe_reports_one_staleness_rule():
    now = 1_000_000.0

    assert liveness.describe({}, now) == {"age": float("inf"), "stale": True}
    assert liveness.describe({"heartbeat_at": "junk"}, now)["stale"] is True

    fresh = liveness.describe({"heartbeat_at": now - 60}, now)
    assert fresh == {"age": 60.0, "stale": False}

    stale = liveness.describe({"heartbeat_at": now - 901}, now)
    assert stale["stale"] is True

    at_threshold = liveness.describe(
        {"heartbeat_at": now - liveness.STALE_SECONDS}, now
    )
    assert at_threshold["stale"] is False


def test_record_keeper_reads_the_same_rule(tmp_path):
    store = JobStateStore(str(tmp_path / ".job_store"))
    store.save_job_state(
        "run_stale01",
        {
            "type": "run",
            "state": "RUNNING",
            "heartbeat_at": time.time() - (liveness.STALE_SECONDS + 60),
            "config": {"workspace": "D:/ws/study", "engine": "codex"},
        },
    )

    sessions = hownow.collect_live_sessions(store)

    assert sessions[0]["stalled"] is True
    assert "STALLED" in hownow.format_record_block(sessions)
