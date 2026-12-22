"""The scheduled-launch card's inline editor (Run board)."""

from __future__ import annotations

import asyncio
import time

from nicegui import ui

from services.jobs.launch_schedule import (
    _patch_launch_schedule,
    load_launch_schedules,
    schedule_batch_launch,
)
from services.jobs.state_store import JobStateStore
from services.webui.components.board import JobBoard


class _Store:
    def __init__(self, store_dir) -> None:
        self.store_dir = store_dir


class _Manager:
    def __init__(self, store_dir) -> None:
        self.store = _Store(store_dir)


class _Input:
    def __init__(self, value: str) -> None:
        self.value = value


class _Button:
    def __init__(self) -> None:
        self.disabled = False

    def disable(self) -> None:
        self.disabled = True

    def enable(self) -> None:
        self.disabled = False


def _session_state() -> dict:
    return {
        "max_retries": 3,
        "context_threshold": 60,
        "engine": "opencode",
        "codex_base_url": "",
        "codex_api_key": "",
        "opencode_model": "m",
        "opencode_model_backup": "",
        "opencode_executable": "opencode",
        "supervisor_model": "gpt-4o",
        "supervisor_model_backup": "",
        "supervisor_reasoning": "",
        "agent_reasoning": "",
        "timeout": 10,
        "protected_files": [],
        "max_tokens": 100000,
        "enable_occam_razor": False,
        "enable_supervisor_skills": True,
        "supervisor_skills_dir": "",
        "openai_key": "",
        "base_url": "",
    }


def _board(store_dir, schedules: dict) -> JobBoard:
    board = JobBoard.__new__(JobBoard)
    board.job_type = "run"
    board.job_manager = _Manager(store_dir)
    board._launch_schedules = dict(schedules)
    board._open_launch_editors = set(schedules)
    board._launch_editor_draft = {}

    async def refresh() -> None:
        return None

    board.refresh = refresh
    return board


def _noted(monkeypatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        ui,
        "notify",
        lambda msg, **kwargs: seen.append((msg, kwargs)),
    )
    return seen


def _make_schedule(store: JobStateStore, launch_at: float) -> str:
    record = schedule_batch_launch(
        store.store_dir,
        launch_at,
        workspace=store.store_dir,
        replicas=1,
        session_state=_session_state(),
    )
    return record["schedule_id"]


def test_apply_moves_a_scheduled_start(tmp_path, monkeypatch):
    store = JobStateStore(str(tmp_path / "store"))
    now = time.time()
    schedule_id = _make_schedule(store, now + 600)
    board = _board(store.store_dir, load_launch_schedules(store.store_dir))
    notes = _noted(monkeypatch)
    apply_button = _Button()

    asyncio.run(
        board._apply_launch_inline(
            _Input("2099/01/01 00:00"), apply_button, schedule_id,
        ),
    )

    record = load_launch_schedules(store.store_dir)[schedule_id]
    assert record["launch_at"] > now + 600
    assert notes and notes[0][1].get("type") is None
    assert apply_button.disabled is False, "busy_buttons must release the button"
    assert schedule_id not in board._open_launch_editors


def test_apply_reports_a_launch_in_progress_instead_of_dying(tmp_path, monkeypatch):
    store = JobStateStore(str(tmp_path / "store"))
    schedule_id = _make_schedule(store, time.time() + 600)
    _patch_launch_schedule(store.store_dir, schedule_id, status="launching")
    board = _board(store.store_dir, load_launch_schedules(store.store_dir))
    notes = _noted(monkeypatch)

    asyncio.run(
        board._apply_launch_inline(
            _Input("2099/01/01 00:00"), _Button(), schedule_id,
        ),
    )

    assert notes and notes[0][1].get("type") == "negative"
    assert "launching" in notes[0][0]
    assert schedule_id in board._open_launch_editors


def test_apply_rejects_past_start(tmp_path, monkeypatch):
    store = JobStateStore(str(tmp_path / "store"))
    now = time.time()
    schedule_id = _make_schedule(store, now + 600)
    original = load_launch_schedules(store.store_dir)[schedule_id]["launch_at"]
    board = _board(store.store_dir, load_launch_schedules(store.store_dir))
    notes = _noted(monkeypatch)

    asyncio.run(
        board._apply_launch_inline(
            _Input("2000/01/01 00:00"), _Button(), schedule_id,
        ),
    )

    assert notes and notes[0][1].get("type") == "negative"
    record = load_launch_schedules(store.store_dir)[schedule_id]
    assert record["launch_at"] == original
    assert schedule_id in board._open_launch_editors


def test_remove_drops_a_pending_launch(tmp_path, monkeypatch):
    store = JobStateStore(str(tmp_path / "store"))
    schedule_id = _make_schedule(store, time.time() + 600)
    board = _board(store.store_dir, load_launch_schedules(store.store_dir))
    notes = _noted(monkeypatch)

    asyncio.run(board._remove_launch_inline(schedule_id))

    assert load_launch_schedules(store.store_dir) == {}
    assert notes and notes[0][1].get("type") is None
    assert schedule_id not in board._open_launch_editors
