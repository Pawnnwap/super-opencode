from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

SESSION_CAPTURE_LOCK = threading.Lock()


def list_all_session_ids(
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
) -> set[str]:
    """Enumerate every session ID opencode currently reports."""
    try:
        exe = find_opencode_fn(opencode_executable)
        use_shell = sys.platform == "win32" and exe.lower().endswith(
            (".cmd", ".bat", ".ps1"),
        )
        result = subprocess.run(
            [exe, "session", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(workspace),
            timeout=10,
            check=False,
            shell=use_shell,
        )
        ids: set[str] = set()
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("ses_"):
                ids.add(stripped.split()[0])
        return ids
    except Exception as exc:  # noqa: BLE001 - session listing is advisory
        logger.warning("Failed to list sessions: %s", exc)
        return set()


def capture_new_session_id(
    before: set[str],
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
    attempts: int = 10,
    delay_seconds: float = 0.5,
) -> str | None:
    """Return session ID that appeared since `before` snapshot.

    opencode registers sessions asynchronously; the polling window (~5s)
    must outlast that lag or capture spuriously fails and the run degrades
    to session-less turns.
    """
    for attempt in range(1, attempts + 1):
        after = list_all_session_ids(
            workspace=workspace,
            opencode_executable=opencode_executable,
            find_opencode_fn=find_opencode_fn,
        )
        new_ids = after - before
        if len(new_ids) == 1:
            session_id = next(iter(new_ids))
            logger.info("Captured session ID: %s", session_id)
            return session_id
        if len(new_ids) > 1:
            logger.warning(
                "Ambiguous session capture after attempt %d/%d: %d new sessions appeared (%s); refusing to pick one.",
                attempt,
                attempts,
                len(new_ids),
                sorted(new_ids),
            )
            return None
        if attempt < attempts:
            time.sleep(delay_seconds)
    logger.warning(
        "No new session appeared after BREVITY_COMMAND (%d attempts).",
        attempts,
    )
    return None


def _run_api_command(
    api_args: list[str],
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
    timeout: float,
) -> subprocess.CompletedProcess[str] | None:
    """Run one ``opencode api <operation …>`` request; None when it cannot run."""
    try:
        exe = find_opencode_fn(opencode_executable)
        use_shell = sys.platform == "win32" and exe.lower().endswith(
            (".cmd", ".bat", ".ps1"),
        )
        return subprocess.run(
            [exe, "api", *api_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(workspace),
            timeout=timeout,
            check=False,
            shell=use_shell,
        )
    except Exception as exc:  # noqa: BLE001 - session control is best-effort
        logger.warning("opencode api %s failed: %s", " ".join(api_args), exc)
        return None


def interrupt_session(
    session_id: str,
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
    timeout: float = 15.0,
) -> bool:
    """Interrupt *session_id*'s server-side execution (opencode 2.x).

    ``opencode run --session <id>`` is a client of the background service: it
    queues the prompt and waits on ``POST /api/experimental/session/<id>/wait``.
    Killing the CLI process only drops that wait (HTTP 499) — the server keeps
    the turn running and its tools keep writing the workspace. A loop kill
    that left the session running meant the worker restarted a fresh session
    and judged THAT trace while the old session went on executing the
    pipeline (2026-12-21 study batch).

    ``session.interrupt`` stops the agent in the server process, so the
    session under review is the only one running the pipeline. Returns True
    when the server acknowledged the request (an already-idle session answers
    ``interrupted: false`` and is still a success).
    """
    sid = (session_id or "").strip()
    if not sid:
        return False
    result = _run_api_command(
        ["session.interrupt", "--param", f"sessionID={sid}"],
        workspace=workspace,
        opencode_executable=opencode_executable,
        find_opencode_fn=find_opencode_fn,
        timeout=timeout,
    )
    if result is None:
        return False
    if result.returncode != 0:
        logger.warning(
            "Could not interrupt opencode session %s (exit %d): %s",
            sid,
            result.returncode,
            (result.stderr or result.stdout or "").strip()[:200],
        )
        return False
    logger.info(
        "Interrupted opencode session %s: %s",
        sid,
        (result.stdout or "").strip()[:200],
    )
    return True


def list_active_session_ids(
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
    timeout: float = 10.0,
) -> set[str] | None:
    """Ids whose agent is running in the opencode server right now, or None."""
    result = _run_api_command(
        ["session.active"],
        workspace=workspace,
        opencode_executable=opencode_executable,
        find_opencode_fn=find_opencode_fn,
        timeout=timeout,
    )
    if result is None or result.returncode != 0:
        return None
    try:
        payload = json.loads((result.stdout or "").strip() or "{}")
    except (TypeError, ValueError):
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    return set(data)


def wait_until_session_idle(
    session_id: str,
    *,
    workspace: Path,
    opencode_executable: str,
    find_opencode_fn: Callable[[str], str],
    timeout: float = 15.0,
    poll_interval: float = 0.5,
) -> bool:
    """Wait (bounded) until the server stops listing *session_id* as active.

    Runs right after :func:`interrupt_session` so the restart that follows a
    loop kill cannot race the old session for the workspace.
    """
    sid = (session_id or "").strip()
    if not sid:
        return True
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        active = list_active_session_ids(
            workspace=workspace,
            opencode_executable=opencode_executable,
            find_opencode_fn=find_opencode_fn,
        )
        if active is None:
            logger.warning(
                "Cannot confirm opencode session %s is idle (session.active unavailable).",
                sid,
            )
            return False
        if sid not in active:
            return True
        if time.monotonic() >= deadline:
            logger.warning(
                "opencode session %s is still active %.0fs after interrupt; "
                "restarting anyway.",
                sid,
                timeout,
            )
            return False
        time.sleep(poll_interval)

