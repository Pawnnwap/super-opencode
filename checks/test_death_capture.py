"""Silent-death forensics must stay wired in.

Every UI/worker death (2026-11-01..11-03) left zero evidence - empty stderr,
no event log, no dump - so "crash" vs "hard kill" vs "serving death" could
not be told apart and each fix went in blind. These tests pin the capture
layer end to end:

- ``death_capture`` records process identity and unhandled exceptions;
- the launchers append an exit-code sentinel ONLY on clean exits
  (hard kills leave the file absent = the kill fingerprint);
- the UI watchdog touches ``.job_store/ui.lock`` (death clock) and logs
  client connect/disconnect/delete;
- the browser beacon forwards socket/tab events into the server log;
- self-heal lives in Task-Scheduler-owned tasks (guardian + backstop) and
  session invocations of the launcher delegate to them (a session-owned
  watcher died in the same 2026-11-08 harvest that killed the stack).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from services.runtime import death_capture

_REPO = Path(__file__).resolve().parents[1]


def _read(*parts: str) -> str:
    return _REPO.joinpath(*parts).read_text(encoding="utf-8")


def test_death_capture_records_identity_and_exceptions(tmp_path):
    log = tmp_path / "proc.fatal.log"
    death_capture.install(str(log))

    lines = log.read_text(encoding="utf-8").strip().splitlines()
    identity = json.loads(lines[-1])
    assert identity["chain"][0]["pid"] == os.getpid()
    assert identity["chain"][0]["name"]  # our own process identified

    # Unhandled-exception hooks write a traceback into the same file.
    try:
        raise RuntimeError("boom-for-death-capture")
    except RuntimeError:
        info = sys.exc_info()
    threading.excepthook(
        SimpleNamespace(
            exc_type=info[0],
            exc_value=info[1],
            exc_traceback=info[2],
            thread=threading.current_thread(),
        )
    )
    text = log.read_text(encoding="utf-8")
    assert "boom-for-death-capture" in text
    assert "unhandled exception in thread" in text


def test_launcher_sentinels_use_exit_time_values():
    src = _read("start_suprun.ps1")
    # Delayed expansion: %VAR% expands at parse (launch) time and would
    # record the wrong errorlevel/date for the sentinel.
    assert "!ERRORLEVEL!" in src and "%ERRORLEVEL%" not in src
    assert src.count("exitcode=!ERRORLEVEL!") == 2  # app, worker
    for name in (
        "supervisor_app.exitcode",
        "job_worker.exitcode",
    ):
        assert name in src


def test_self_heal_is_task_owned_not_session_owned():
    # The self-heal watcher used to be a long-lived process started alongside
    # the stack - so it shared the stack's fate: the 2026-11-08 19:18:45
    # session harvest killed watcher and stack in one sweep and the UI stayed
    # down for 15+ hours. Self-heal must live in scheduled tasks instead:
    # soprun_detached_launch (on-demand start), soprun_guardian (one long-lived
    # pythonw guardian) and soprun_guardian_backstop (sparse heartbeat check).
    # A session invocation of start_suprun.ps1 must DELEGATE to the task-owned
    # action and never spawn service processes itself.
    src = _read("start_suprun.ps1")
    assert "[switch]$Detached" in src
    assert "if (-not $Detached)" in src
    assert "schtasks /Run /TN soprun_detached_launch" in src
    assert "soprun_guardian_backstop" in src
    assert "soprun_guardian" in src
    assert "pythonw.exe" in src
    # the 2-minute PM poller is retired (its task is unregistered on start)
    assert "Unregister-ScheduledTask -TaskName soprun_watchdog" in src
    assert "watch_suprun.ps1" not in src
    guardian = _read("services", "runtime", "guardian.py")
    assert "def run_guardian" in guardian and "def backstop" in guardian
    assert "start_suprun.ps1" in guardian and "-Detached" in guardian


def test_scheduled_task_actions_never_open_a_console_window():
    # An interactive-logon scheduled task without -WindowStyle Hidden opens a
    # console window on EVERY fire. The launch action keeps the flag; the
    # guardian actions are pythonw, which owns no console at all.
    src = _read("start_suprun.ps1")
    assert "-WindowStyle Hidden -File" in src
    assert "venv\\Scripts\\pythonw.exe" in src
    assert "watch_suprun.ps1" not in src


def test_ui_arms_death_capture_and_lifecycle_logs():
    src = _read("app.py")
    assert 'log_path("app.fatal.log")' in src
    assert "from services.runtime.log_paths import log_path" in src
    assert "app.on_connect" in src
    assert "app.on_disconnect" in src
    assert "app.on_delete" in src


def test_ui_watchdog_ticks_the_liveness_clock():
    src = _read("app.py")
    assert 'Path(JOB_STORE_DIR) / "ui.lock"' in src
    assert "_touch_ui_lock()" in src
    watchdog = src.split("def _ui_watchdog")[1]
    assert "_touch_ui_lock()" in watchdog.split("def ")[0]


def test_worker_arms_death_capture():
    src = _read("services", "jobs", "worker_service.py")
    assert 'log_path("job_worker.fatal.log")' in src


def test_service_logs_live_in_the_dedicated_logs_directory():
    src = _read("start_suprun.ps1")
    assert "$logs = Join-Path $root 'logs'" in src
    for legacy in (
        "Join-Path $root 'supervisor_app.out.log'",
        "Join-Path $root 'supervisor_app.err.log'",
        "Join-Path $root 'job_worker.out.log'",
        "Join-Path $root 'job_worker.err.log'",
        "Join-Path $root 'codex_compat_proxy.out.log'",
        "Join-Path $root 'codex_compat_proxy.err.log'",
    ):
        assert legacy not in src
    # Neither launcher may redirect or name a .log in the repo root; the
    # smoke probe used to scatter proxy<port>.out/err.log there.
    for launcher in ("start_suprun.ps1", "smoke_suprun.ps1"):
        assert not re.search(r'"\$root\\[^"]*\.log"', _read(launcher)), launcher
    smoke = _read("smoke_suprun.ps1")
    assert 'Join-Path $logs "proxy$Port.out.log"' in smoke
    assert 'Join-Path $logs "proxy$Port.err.log"' in smoke
    guardian = _read("services", "runtime", "guardian.py")
    assert 'LOG_DIR = ROOT / "logs"' in guardian
    # The proxy module still ships as an optional manual tool.
    proxy = _read("codex_compat_proxy.py")
    assert 'ROOT / "logs" / "codex_compat_proxy.log"' in proxy


def test_browser_beacon_reports_socket_and_tab_events():
    src = _read("services", "webui", "layout.py")
    assert "[beacon]" in src
    for needle in (
        "socket disconnect",
        "connect_error",
        "reconnect_attempt",
        "freeze",
        "visibilitychange",
        "window.onerror",
    ):
        assert needle in src
    assert "BEACON_JS" in src.split("def apply_theme")[1]
