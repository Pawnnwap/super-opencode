"""The batch card's inline scheduled-cancel editor.

Three regressions this pins:

- the Apply handler received its widgets in the wrong order, so reading the
  typed time hit the button and the click died before anything was saved;
- any existing schedule record made the handler take the "move" path, so a
  batch whose previous schedule ended done/failed could never be scheduled
  again (the update refused with "no longer scheduled");
- a failed action must surface as a notification, never as a dead button.
"""

from __future__ import annotations

import asyncio
import time

from nicegui import ui

from services.jobs.batch_schedule import (
    _patch_schedule,
    load_batch_schedules,
    schedule_batch_cancel,
)
from services.jobs.state_store import JobStateStore
from services.webui.components.board import JobBoard


class _Store:
    def __init__(self, store_dir) -> None:
        self.store_dir = store_dir
        self._state = JobStateStore(str(store_dir))

    def get_job_state(self, job_id: str):
        return self._state.get_job_state(job_id)


class _Manager:
    def __init__(self, store_dir) -> None:
        self.store = _Store(store_dir)


class _Input:
    """Only a value: a button has none, so a swapped argument fails loudly."""

    def __init__(self, value: str) -> None:
        self.value = value


class _Button:
    def __init__(self) -> None:
        self.disabled = False

    def disable(self) -> None:
        self.disabled = True

    def enable(self) -> None:
        self.disabled = False


def _board(store_dir, schedules: dict) -> JobBoard:
    board = JobBoard.__new__(JobBoard)
    board.job_manager = _Manager(store_dir)
    board._batch_schedules = dict(schedules)
    board._open_editors = set(schedules)
    board._editor_draft = {}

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


def test_apply_moves_a_scheduled_batch_and_reads_the_input(tmp_path, monkeypatch):
    store = JobStateStore(str(tmp_path / "store"))
    now = time.time()
    schedule_batch_cancel(store.store_dir, "study_x", now + 600, {})
    board = _board(store.store_dir, load_batch_schedules(store.store_dir))
    notes = _noted(monkeypatch)
    apply_button = _Button()

    asyncio.run(
        board._apply_inline(
            _Input("2099/01/01 00:00"), apply_button, "study_x",
        ),
    )

    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["cancel_at"] > now + 600
    assert notes and notes[0][1].get("type") is None
    assert apply_button.disabled is False, "busy_buttons must release the button"
    assert "study_x" not in board._open_editors


def test_apply_reschedules_a_batch_whose_record_finished(tmp_path, monkeypatch):
    """A done/failed record is replaced, not treated as an editable schedule."""
    store = JobStateStore(str(tmp_path / "store"))
    schedule_batch_cancel(store.store_dir, "study_x", time.time() + 600, {})
    _patch_schedule(store.store_dir, "study_x", status="failed")
    board = _board(store.store_dir, load_batch_schedules(store.store_dir))
    notes = _noted(monkeypatch)

    import services.webui.pages.harvest as harvest_page

    monkeypatch.setattr(
        harvest_page, "harvest_config_template", lambda *a, **k: {},
    )

    asyncio.run(
        board._apply_inline(
            _Input("2099/01/01 00:00"), _Button(), "study_x",
        ),
    )

    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "scheduled"
    assert record["cancel_at"] > time.time() + 600
    assert notes and notes[0][1].get("type") is None


def test_apply_schedules_a_standalone_run_by_job_id(tmp_path, monkeypatch):
    """A running single run gets the same inline scheduled cancel as a batch."""
    store = JobStateStore(str(tmp_path / "store"))
    store.save_job_state(
        "run_single",
        {
            "type": "run",
            "state": "RUNNING",
            "config": {"workspace": str(tmp_path / "ws")},
        },
    )
    board = _board(store.store_dir, {})
    notes = _noted(monkeypatch)

    import services.webui.pages.harvest as harvest_page

    monkeypatch.setattr(
        harvest_page, "harvest_config_template", lambda *a, **k: {},
    )

    asyncio.run(
        board._apply_inline(
            _Input("2099/01/01 00:00"), _Button(), "run_single",
        ),
    )

    record = load_batch_schedules(store.store_dir)["run_single"]
    assert record["job_id"] == "run_single"
    assert "batch_id" not in record
    assert record["status"] == "scheduled"
    assert record["cancel_at"] > time.time() + 600
    assert notes and notes[0][1].get("type") is None


def test_apply_reports_a_refused_move_instead_of_dying(tmp_path, monkeypatch):
    """The worker can begin cancelling between render and click."""
    store = JobStateStore(str(tmp_path / "store"))
    schedule_batch_cancel(store.store_dir, "study_x", time.time() + 600, {})
    _patch_schedule(store.store_dir, "study_x", status="cancelling")
    board = _board(store.store_dir, load_batch_schedules(store.store_dir))
    notes = _noted(monkeypatch)

    asyncio.run(
        board._apply_inline(
            _Input("2099/01/01 00:00"), _Button(), "study_x",
        ),
    )

    assert notes and notes[0][1].get("type") == "negative"
    assert "cancelling" in notes[0][0]
    assert "study_x" in board._open_editors