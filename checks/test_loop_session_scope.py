"""Loop-kill must stop the opencode SERVER session, not just its CLI client.

Incident (2026-12-21 study batch): the loop detector fired on
chunked reads, killed the ``opencode run`` process, and restarted a fresh
session. The killed CLI was only a client of the opencode background service:
its wait request dropped (HTTP 499) while the server kept the old session
running the pipeline. The supervisor then reviewed the restart session's
reconnaissance trace and reported "no plan / zero artifacts" while the old
session went on submitting factors.

Contracts pinned here:
- ``consume_process_stream`` invokes ``on_kill`` once on every engine tree-kill
  (loop here) and never on a healthy turn;
- ``opencode_support.process`` wires that hook to ``interrupt_session`` +
  ``wait_until_session_idle`` for the runner's own session id;
- ``interrupt_session`` calls the opencode ``session.interrupt`` operation and
  reports failure without raising; ``wait_until_session_idle`` polls
  ``session.active`` until the id is gone and gives up bounded.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from supervisor.analyzers.loop_detector import LoopDetector
from supervisor.runners import stream_driver
from supervisor.runners.opencode_support import process as oc_process
from supervisor.runners.opencode_support import session as oc_session
from supervisor.runners.opencode_support.result import RunResult
from supervisor.runners.opencode_support.stream import classify_line
from supervisor.runners.stream_driver import consume_process_stream

_AB_WORKFLOW = r"D:\studies\llm_research\template_studies\study_example\ab_workflow.py"
_INCIDENT_READS = (
    (1, 125),
    (860, 140),
    (1200, 60),
    (225, 200),
    (660, 145),
    (1107, 95),
    (425, 240),
)


class _FakeProc:
    def __init__(self, lines):
        self.stdout = iter(lines)
        self.stderr = None
        self.returncode = 0
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -1

    terminate = kill

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode


def _read_line(offset: int, limit: int) -> str:
    part = {
        "type": "tool",
        "tool": "read",
        "state": {
            "status": "completed",
            "input": {"path": _AB_WORKFLOW, "offset": offset, "limit": limit},
        },
    }
    return json.dumps({"type": "tool_use", "part": part}) + "\n"


def _consume(lines, *, on_kill=None):
    proc = _FakeProc(lines)
    gen = consume_process_stream(
        proc,
        classify_line=classify_line,
        timeout=10,
        loop_detector=LoopDetector(),
        on_kill=on_kill,
    )
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return proc, stop.value


def _fake_completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------- stream -- #


def test_chunked_read_scan_is_not_killed_and_never_calls_on_kill(monkeypatch):
    kills: list = []
    hooks: list = []
    monkeypatch.setattr(
        stream_driver, "kill_process_tree", lambda proc: kills.append(proc),
    )
    proc, outcome = _consume(
        [_read_line(off, lim) for off, lim in _INCIDENT_READS],
        on_kill=lambda: hooks.append("called"),
    )
    assert outcome.looped is False
    assert kills == []
    assert hooks == []
    assert not proc.killed


def test_identical_read_repeats_kill_and_call_on_kill_once(monkeypatch):
    kills: list = []
    hooks: list = []
    monkeypatch.setattr(
        stream_driver, "kill_process_tree", lambda proc: kills.append(proc),
    )
    lines = [_read_line(1, 125) for _ in range(6)]
    _proc, outcome = _consume(lines, on_kill=lambda: hooks.append("called"))
    assert outcome.looped is True
    assert len(kills) == 1
    assert hooks == ["called"]


def test_failing_on_kill_hook_never_breaks_the_loop_outcome(monkeypatch):
    monkeypatch.setattr(stream_driver, "kill_process_tree", lambda proc: None)

    def _boom():
        raise RuntimeError("interrupt failed")

    _proc, outcome = _consume(
        [_read_line(1, 125) for _ in range(6)], on_kill=_boom,
    )
    assert outcome.looped is True
    assert "repeated the same tool call" in outcome.loop_reason


# --------------------------------------------------------------- session -- #


def test_interrupt_session_calls_the_server_operation(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return _fake_completed(0, '{"data":{"interrupted":true}}')

    monkeypatch.setattr(oc_session.subprocess, "run", fake_run)
    ok = oc_session.interrupt_session(
        "ses_live",
        workspace=tmp_path,
        opencode_executable="opencode",
        find_opencode_fn=lambda exe: exe,
    )
    assert ok is True
    cmd, kwargs = calls[0]
    assert cmd == [
        "opencode",
        "api",
        "session.interrupt",
        "--param",
        "sessionID=ses_live",
    ]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["timeout"] == 15.0


def test_interrupt_session_failure_is_reported_not_raised(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc_session.subprocess,
        "run",
        lambda cmd, **kw: _fake_completed(
            1, "", '{"message":"Session not found"}',
        ),
    )
    assert (
        oc_session.interrupt_session(
            "ses_gone",
            workspace=tmp_path,
            opencode_executable="opencode",
            find_opencode_fn=lambda exe: exe,
        )
        is False
    )


def test_interrupt_session_timeout_is_reported_not_raised(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        raise oc_session.subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1))

    monkeypatch.setattr(oc_session.subprocess, "run", fake_run)
    assert (
        oc_session.interrupt_session(
            "ses_slow",
            workspace=tmp_path,
            opencode_executable="opencode",
            find_opencode_fn=lambda exe: exe,
        )
        is False
    )


def test_interrupt_session_skips_empty_id(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc_session.subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    assert (
        oc_session.interrupt_session(
            "",
            workspace=tmp_path,
            opencode_executable="opencode",
            find_opencode_fn=lambda exe: exe,
        )
        is False
    )


def test_list_active_session_ids_parses_data_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc_session.subprocess,
        "run",
        lambda cmd, **kw: _fake_completed(
            0, json.dumps({"data": {"ses_a": {"type": "running"}}}),
        ),
    )
    assert oc_session.list_active_session_ids(
        workspace=tmp_path,
        opencode_executable="opencode",
        find_opencode_fn=lambda exe: exe,
    ) == {"ses_a"}


def test_list_active_session_ids_returns_none_on_bad_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc_session.subprocess,
        "run",
        lambda cmd, **kw: _fake_completed(0, "not json"),
    )
    assert (
        oc_session.list_active_session_ids(
            workspace=tmp_path,
            opencode_executable="opencode",
            find_opencode_fn=lambda exe: exe,
        )
        is None
    )


def test_wait_until_session_idle_polls_until_gone(monkeypatch, tmp_path):
    answers = iter([{"ses_live"}, {"ses_live"}, {"ses_other"}])
    polls = []

    def fake_active(**kwargs):
        polls.append(1)
        return next(answers)

    monkeypatch.setattr(oc_session, "list_active_session_ids", fake_active)
    ok = oc_session.wait_until_session_idle(
        "ses_live",
        workspace=tmp_path,
        opencode_executable="opencode",
        find_opencode_fn=lambda exe: exe,
        timeout=2.0,
        poll_interval=0.001,
    )
    assert ok is True
    assert len(polls) == 3


def test_wait_until_session_idle_times_out_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc_session, "list_active_session_ids", lambda **kw: {"ses_live"},
    )
    ok = oc_session.wait_until_session_idle(
        "ses_live",
        workspace=tmp_path,
        opencode_executable="opencode",
        find_opencode_fn=lambda exe: exe,
        timeout=0.02,
        poll_interval=0.005,
    )
    assert ok is False


def test_wait_until_session_idle_gives_up_when_active_list_unavailable(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        oc_session, "list_active_session_ids", lambda **kw: None,
    )
    ok = oc_session.wait_until_session_idle(
        "ses_live",
        workspace=tmp_path,
        opencode_executable="opencode",
        find_opencode_fn=lambda exe: exe,
        timeout=5.0,
        poll_interval=0.005,
    )
    assert ok is False


# ---------------------------------------------------------------- wiring -- #


class _HookRunner:
    """Runner surface ``oc_process.run_prompt`` touches."""

    def __init__(self, session_id):
        self._session_id = session_id
        self.opencode_executable = "opencode"
        self.workspace = Path("C:/ws")
        self.opencode_model = None
        self.opencode_model_backup = None
        self.opencode_variant = ""
        self.agent = "build"
        self.opencode_pure = False
        self._use_continue = False
        self._last_result = None


def _drive_hook(monkeypatch, runner):
    seen = {}

    def fake_common(runner_, prompt, **kwargs):
        seen["on_kill"] = kwargs.get("on_kill")
        if kwargs.get("on_kill") is not None:
            kwargs["on_kill"]()
        runner_._last_result = RunResult(stdout="done", returncode=0)
        return iter(())

    monkeypatch.setattr(oc_process, "run_prompt_common", fake_common)
    events = list(
        oc_process.run_prompt(runner, "hi", find_opencode_fn=lambda exe: exe),
    )
    return seen, events


def test_opencode_kill_hook_interrupts_and_waits_for_its_own_session(monkeypatch):
    runner = _HookRunner("ses_live")
    interrupted = []
    waited = []
    monkeypatch.setattr(
        oc_process,
        "interrupt_session",
        lambda sid, **kw: interrupted.append((sid, kw)) or True,
    )
    monkeypatch.setattr(
        oc_process,
        "wait_until_session_idle",
        lambda sid, **kw: waited.append((sid, kw)) or True,
    )
    seen, events = _drive_hook(monkeypatch, runner)

    assert callable(seen["on_kill"])
    assert [sid for sid, _ in interrupted] == ["ses_live"]
    assert [sid for sid, _ in waited] == ["ses_live"]
    assert any(
        e.get("level") == "info"
        and "Interrupted opencode session ses_live" in e.get("msg", "")
        for e in events
    )


def test_failed_interrupt_warns_and_does_not_wait(monkeypatch):
    runner = _HookRunner("ses_live")
    waited = []
    monkeypatch.setattr(oc_process, "interrupt_session", lambda sid, **kw: False)
    monkeypatch.setattr(
        oc_process,
        "wait_until_session_idle",
        lambda sid, **kw: waited.append(sid) or True,
    )
    _seen, events = _drive_hook(monkeypatch, runner)

    assert waited == []
    assert any(
        e.get("level") == "warn" and "Could not interrupt opencode session ses_live" in e.get("msg", "")
        for e in events
    )


def test_still_active_after_interrupt_warns(monkeypatch):
    runner = _HookRunner("ses_live")
    monkeypatch.setattr(oc_process, "interrupt_session", lambda sid, **kw: True)
    monkeypatch.setattr(
        oc_process, "wait_until_session_idle", lambda sid, **kw: False,
    )
    _seen, events = _drive_hook(monkeypatch, runner)
    assert any(
        e.get("level") == "warn" and "still active" in e.get("msg", "")
        for e in events
    )


def test_no_session_id_is_a_noop(monkeypatch):
    # opencode 1.x first turn: the session id is not known until capture.
    runner = _HookRunner(None)
    monkeypatch.setattr(
        oc_process,
        "interrupt_session",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not call")),
    )
    seen, events = _drive_hook(monkeypatch, runner)
    assert callable(seen["on_kill"])
    assert events == []
