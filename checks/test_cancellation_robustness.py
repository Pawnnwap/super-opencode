"""Robust cancellation across plan/build/occam phases and manager locking."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.jobs import worker_service
from services.jobs.job_manager import JobManager
from supervisor.core import loop as loop_module
from supervisor.core.loop import SupervisorLoop
from supervisor.core.loop_base import LoopState
from supervisor.runners import factory as runner_factory
from supervisor.runners import process_common
from supervisor.runners.base_runner import BaseRunner
from supervisor.runners.factory import create_runner
from supervisor.runtime import process_control
from supervisor.utils.config import SupervisorConfig


class _Runner:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.job_cancel_event = None
        self.stopped = False

    def stop(self):
        self.stopped = True
        self.cancel_event.set()

    def reset_step_detector(self):
        pass


def _bare_loop(tmp_path: Path) -> SupervisorLoop:
    loop = SupervisorLoop.__new__(SupervisorLoop)
    loop.config = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=tmp_path,
        plan_mode_rounds=0,
    )
    loop._cancel_event = threading.Event()
    loop.runner = _Runner()
    loop.runner.job_cancel_event = loop._cancel_event
    loop._state = LoopState.RUNNING
    loop.guard = SimpleNamespace(get_all_protected_files_description=lambda: "")
    loop._feasibility_section = lambda: ""
    return loop


def test_request_stop_signals_shared_token_and_build_runner(tmp_path):
    loop = _bare_loop(tmp_path)
    auxiliary = _Runner()
    auxiliary.cancel_event = loop._cancel_event

    loop.request_stop()

    assert loop._cancel_event.is_set()
    assert loop.runner.job_cancel_event is loop._cancel_event
    assert loop.runner.stopped
    assert auxiliary.cancel_event.is_set()


def test_plan_runner_receives_loop_cancel_token(tmp_path, monkeypatch):
    loop = _bare_loop(tmp_path)
    captured = {}

    def fake_create(_config, agent="", cancel_event=None):
        runner = _Runner()
        runner.cancel_event = cancel_event or threading.Event()
        runner.job_cancel_event = cancel_event
        captured[agent] = runner
        return runner

    monkeypatch.setattr(runner_factory, "create_runner", fake_create)
    monkeypatch.setattr(loop_module, "read_protocol_text", lambda _path: "protocol")
    monkeypatch.setattr(loop_module, "load_judge_checkpoint", lambda _ws: None)

    list(loop._run_plan_mode())

    assert captured["plan"].job_cancel_event is loop._cancel_event
    assert captured["plan"].stopped


def test_silent_plan_runner_is_cancelled_promptly(tmp_path, monkeypatch):
    loop = _bare_loop(tmp_path)
    loop.config = replace(loop.config, plan_mode_rounds=1)
    started = threading.Event()
    captured = {}

    class SilentRunner(_Runner):
        def start(self, _prompt):
            started.set()
            self.job_cancel_event.wait(timeout=2)
            if False:  # pragma: no cover - keeps this a generator
                yield

        def read_output(self):
            return "", False

    def fake_create(_config, agent="", cancel_event=None):
        runner = SilentRunner()
        runner.cancel_event = cancel_event or threading.Event()
        runner.job_cancel_event = cancel_event
        captured[agent] = runner
        return runner

    monkeypatch.setattr(runner_factory, "create_runner", fake_create)
    monkeypatch.setattr(loop_module, "read_protocol_text", lambda _path: "protocol")
    monkeypatch.setattr(loop_module, "load_judge_checkpoint", lambda _ws: None)
    errors = []

    def run_plan():
        try:
            list(loop._run_plan_mode())
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion
            errors.append(exc)

    thread = threading.Thread(target=run_plan, daemon=True)
    thread.start()
    assert started.wait(timeout=1)
    began = time.monotonic()
    loop.request_stop()
    thread.join(timeout=1)

    assert not thread.is_alive(), "silent plan runner ignored cancellation"
    assert time.monotonic() - began < 1
    assert not errors
    assert captured["plan"].job_cancel_event.is_set()


@pytest.mark.parametrize("engine", ["opencode", "codex", "pi"])
def test_factory_forwards_shared_cancel_token(tmp_path, engine):
    """Every engine, not only the default, must receive the job token."""
    config = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=tmp_path,
        engine=engine,
    )
    token = threading.Event()

    runner = create_runner(config, agent="build", cancel_event=token)

    assert runner.job_cancel_event is token
    assert not process_common._cancel_requested(runner)
    token.set()
    assert process_common._cancel_requested(runner)


def test_engine_from_config_signatures_stay_aligned():
    """An engine override may not narrow the base ``from_config`` signature.

    CodexRunner once dropped ``cancel_event``, and the job died at construction
    with a TypeError; a runner that accepts the argument but ignores it would
    have run silently with a dead STOP instead.
    """
    import inspect

    from supervisor.runners.codex_runner import CodexRunner
    from supervisor.runners.opencode_runner import OpencodeRunner
    from supervisor.runners.pi_runner import PiRunner

    base = inspect.signature(BaseRunner.from_config).parameters
    for engine_cls in (CodexRunner, OpencodeRunner, PiRunner):
        params = inspect.signature(engine_cls.from_config).parameters
        takes_var_kw = any(p.kind is p.VAR_KEYWORD for p in params.values())
        for name, param in base.items():
            if name == "cls" or param.kind is param.VAR_KEYWORD:
                continue
            assert name in params or takes_var_kw, (
                f"{engine_cls.__name__}.from_config() cannot accept {name!r}"
            )


def test_reset_session_does_not_clear_shared_job_cancel(tmp_path):
    config = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=tmp_path,
    )
    token = threading.Event()
    token.set()
    runner = create_runner(config, cancel_event=token)
    runner.stop()

    runner.reset_session()

    assert token.is_set(), "session reset erased the job cancellation"
    assert not runner.cancel_event.is_set()
    assert process_common._cancel_requested(runner)


def test_cancel_does_not_hold_manager_lock_during_runner_stop(tmp_path):
    manager = JobManager(str(tmp_path / "store"))
    job_id = "run_lockcheck"
    manager.store.save_job_state(job_id, {"state": "RUNNING"})
    stop_event = threading.Event()
    observations = []

    class Loop:
        def request_stop(self):
            observations.append(manager._lock.locked())
            time.sleep(0.02)

    manager._active_jobs[job_id] = {"stop_event": stop_event, "loop": Loop()}

    assert manager.cancel_job(job_id)
    assert observations == [False]
    state = manager.store.get_job_state(job_id)
    assert state["state"] == "STOPPING"
    assert state["cancel_requested_at"] > 0


def test_overdue_cancel_escalates_to_owned_process_cleanup(tmp_path, monkeypatch):
    manager = JobManager(str(tmp_path / "store"))
    job_id = "run_overdue"
    manager.store.save_job_state(
        job_id,
        {
            "state": "STOPPING",
            "cancel_requested_at": time.time() - 60,
            "cancel_phase": "signalled",
        },
    )
    manager._active_jobs[job_id] = {
        "stop_event": threading.Event(),
        "loop": None,
    }
    manager._active_jobs[job_id]["stop_event"].set()
    terminated = []
    monkeypatch.setattr(
        process_control,
        "terminate_run",
        lambda run_id, reason="": terminated.append((run_id, reason)) or 1,
    )

    worker_service.escalate_overdue_cancel(manager, job_id)

    assert terminated and terminated[0][0] == job_id
    assert manager.store.get_job_state(job_id)["cancel_phase"] == "terminating"


def test_recent_cancel_waits_for_cooperative_drain(tmp_path, monkeypatch):
    manager = JobManager(str(tmp_path / "store"))
    job_id = "run_recent"
    manager.store.save_job_state(
        job_id,
        {"state": "STOPPING", "cancel_requested_at": time.time()},
    )
    manager._active_jobs[job_id] = {
        "stop_event": threading.Event(),
        "loop": None,
    }
    manager._active_jobs[job_id]["stop_event"].set()
    monkeypatch.setattr(
        process_control,
        "terminate_run",
        lambda *_a, **_k: pytest.fail("recent cancellation was escalated"),
    )

    worker_service.escalate_overdue_cancel(manager, job_id)
