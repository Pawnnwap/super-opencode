"""Interactive state must survive a UI rebuild.

Two incidents, one root cause: NiceGUI re-creates elements when their parent
is rebuilt (a board tick, a ``@ui.refreshable`` section refresh, a page
reload), and a freshly constructed element starts at the caller's ``value``.

- The board's History panel was re-created on every changed signature - a
  streaming job changed it every 1.5 s - so opening History during a live run
  folded it shut again almost immediately.
- The wizard's sections are rebuilt when the workspace changes, folding
  panels the operator had opened.

Contract: a panel's open state is owned by the operator once toggled, and no
refresh may write it back.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from services.webui import ui_state
from services.webui.components.board import JobBoard

SUCCESS = "SUCCESS"


class StubExpansion:
    """Stands in for ui.expansion; records every write to its open state."""

    def __init__(self, text="", value=False, on_value_change=None):
        self._value = bool(value)
        self.writes: list[bool] = []
        self.text = text
        self.visible = True
        self.callbacks = [on_value_change] if on_value_change else []

    @property
    def value(self) -> bool:
        return self._value

    @value.setter
    def value(self, new_value: bool) -> None:
        self._value = bool(new_value)
        self.writes.append(bool(new_value))
        for callback in self.callbacks:
            callback(type("E", (), {"value": self._value})())

    def set_text(self, text):
        self.text = text

    def set_visibility(self, visible):
        self.visible = visible

    def on_value_change(self, callback):
        self.callbacks.append(callback)

    # Operator interaction: the browser writes the value, not the server.
    def user_toggle(self, is_open: bool = True) -> None:
        self.value = is_open


class StubContainer:
    def __init__(self):
        self.clears = 0
        self.visible = True

    def clear(self):
        self.clears += 1

    def set_visibility(self, visible):
        self.visible = visible

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class StubText:
    def __init__(self):
        self.text = ""
        self.visible = True

    def set_text(self, text):
        self.text = text

    def set_visibility(self, visible):
        self.visible = visible


@pytest.fixture()
def clean_expansion_state(monkeypatch, tmp_path):
    # A temp file, not the real .job_store/ui_panels.json: each test starts
    # with no stored state and leaves none behind.
    monkeypatch.setattr(ui_state, "_PATH", tmp_path / "ui_panels.json")
    monkeypatch.setattr(ui_state, "_EXPANSIONS", None)
    monkeypatch.setattr(
        ui_state.ui, "expansion",
        lambda text="", *, value=False, on_value_change=None, **kw: StubExpansion(
            text, value, on_value_change,
        ),
    )
    yield


def test_panel_state_survives_a_process_restart(clean_expansion_state):
    """A restart (guardian repair, page reload) rebuilds every panel: the
    operator's open panels must come back open, not at their defaults."""
    opened = ui_state.state_expansion("page.panel", "Panel")
    opened.user_toggle(True)

    # Simulate the restart: in-memory state gone, file intact.
    ui_state._EXPANSIONS = None

    assert ui_state.state_expansion("page.panel", "Panel").value is True


def test_state_expansion_reopens_at_the_remembered_state(clean_expansion_state):
    first = ui_state.state_expansion("page.panel", "Panel")
    first.user_toggle(True)
    # A rebuild constructs a NEW element: it must come back open.
    second = ui_state.state_expansion("page.panel", "Panel")
    assert second.value is True
    assert second.writes == [], "construction must not write the state"


def test_state_expansion_uses_default_until_the_operator_toggles(
    clean_expansion_state,
):
    assert ui_state.state_expansion("a.panel", "Panel").value is False
    assert ui_state.state_expansion("b.panel", "Panel", default=True).value is True


def test_operator_close_is_also_remembered(clean_expansion_state):
    first = ui_state.state_expansion("page.panel", "Panel", default=True)
    first.user_toggle(False)
    assert ui_state.state_expansion("page.panel", "Panel", default=True).value is False


def _make_board(monkeypatch) -> JobBoard:
    board = JobBoard.__new__(JobBoard)
    board._history_signature = None
    board._history_title = ""
    board._history_auto_opened = False
    board._history_key = "board.run.history"
    board._history_limit = 20
    board._history_total = 0
    board.history_exp = StubExpansion("History")
    board.history_grid = StubContainer()
    board.history_footer = StubContainer()
    board.history_count_label = StubText()
    board.history_more_button = StubText()
    board._render_card = lambda job: None
    from services.webui.components import board as board_mod

    # The board binds the helper at import time; patch the binding it uses.
    monkeypatch.setattr(board_mod, "stored_expansion", lambda key: None)
    return board


def _job(job_id: str, state: str = SUCCESS) -> dict:
    return {"id": job_id, "status": {"type": "run", "state": state}}


def test_history_default_opens_once_on_an_idle_board(monkeypatch):
    board = _make_board(monkeypatch)
    board._render_history([_job("run_a")], auto_open=True)
    assert board.history_exp.value is True
    assert board.history_exp.writes == [True]


def test_operator_toggle_survives_later_refreshes(monkeypatch):
    board = _make_board(monkeypatch)
    board._render_history([_job("run_a")], auto_open=False)
    assert board.history_exp.writes == [], "an active board must not auto-open"

    board.history_exp.user_toggle(True)  # the operator opens History
    # A streaming job keeps changing the cards; every refresh rebuilds them.
    for index in range(5):
        board._render_history(
            [_job(f"run_{index}"), _job("run_a")], auto_open=False,
        )
    assert board.history_exp.value is True, (
        "a refresh collapsed History the operator had opened"
    )
    assert board.history_exp.writes == [True], (
        "refreshes must never write the open state"
    )


def test_operator_close_survives_later_refreshes(monkeypatch):
    board = _make_board(monkeypatch)
    board._render_history([_job("run_a")], auto_open=True)
    board.history_exp.user_toggle(False)
    for index in range(3):
        board._render_history([_job(f"run_{index}")], auto_open=True)
    assert board.history_exp.value is False


def test_unchanged_history_cards_are_not_rebuilt(monkeypatch):
    board = _make_board(monkeypatch)
    jobs = [_job("run_a"), _job("run_b")]
    board._render_history(jobs, auto_open=False)
    clears = board.history_grid.clears
    board._render_history(jobs, auto_open=False)
    assert board.history_grid.clears == clears


def test_history_is_hidden_when_no_terminal_jobs_remain(monkeypatch):
    board = _make_board(monkeypatch)
    board._render_history([_job("run_a")], auto_open=False)
    assert board.history_exp.visible is True
    board._render_history([], auto_open=False)
    assert board.history_exp.visible is False


def test_history_renders_one_page_and_offers_the_next(monkeypatch):
    """A 300-job store must not build 300 cards in one message."""
    board = _make_board(monkeypatch)
    built = []
    board._render_card = lambda job: built.append(job["id"])
    jobs = [_job(f"run_{i:03d}") for i in range(300)]

    board._render_history(jobs, auto_open=False)
    assert len(built) == 20, f"first render built {len(built)} cards"
    assert "Showing 20 of 300" in board.history_count_label.text
    assert board.history_more_button.visible is True
    assert board.history_more_button.text == "Show 20 more"


def test_show_more_appends_one_page_without_rebuilding(monkeypatch):
    board = _make_board(monkeypatch)
    built = []
    board._render_card = lambda job: built.append(job["id"])
    jobs = [_job(f"run_{i:03d}") for i in range(50)]
    board._render_history(jobs, auto_open=False)
    clears = board.history_grid.clears

    async def refresh():
        board._render_history(jobs, auto_open=False)

    board.refresh = refresh
    asyncio.run(board._show_more_history())
    # Exactly the new page is appended: the existing cards are untouched, so
    # the operator's scroll position inside the panel survives.
    assert len(built) == 40, built[20:]
    assert board.history_grid.clears == clears
    assert "Showing 40 of 50" in board.history_count_label.text

    asyncio.run(board._show_more_history())
    assert len(built) == 50
    assert board.history_grid.clears == clears
    assert board.history_more_button.visible is False
    assert "all shown" in board.history_count_label.text


def test_open_history_keeps_its_expanded_page_count(monkeypatch):
    """A live tick must not shrink History back to one page."""
    board = _make_board(monkeypatch)
    board._render_card = lambda job: None
    jobs = [_job(f"run_{i:03d}") for i in range(60)]
    board._render_history(jobs, auto_open=True)
    async def refresh():
        return None

    board.refresh = refresh
    asyncio.run(board._show_more_history())
    asyncio.run(board._show_more_history())
    assert board._history_limit == 60
    # The 1.5 s tick re-renders with the same signature: limit unchanged.
    board._render_history(jobs, auto_open=True)
    assert board._history_limit == 60
    assert board.history_more_button.visible is False


def test_card_signature_ignores_log_churn():
    """A streaming run must not force a rebuild: cards never show logs."""
    board = JobBoard.__new__(JobBoard)
    quiet = _job("run_a", "RUNNING")
    streaming = _job("run_a", "RUNNING")
    streaming["status"]["updated_at"] = 99
    assert board._card_signature(quiet) == board._card_signature(streaming)


def test_board_never_rebuilds_the_whole_queue_column():
    text = Path(
        __import__("services.webui.components.board", fromlist=["x"]).__file__,
    ).read_text(encoding="utf-8")
    render_body = text.split("def _render(self")[1].split("\n    def ")[0]
    assert "queue_col.clear()" not in render_body, (
        "clearing the queue column destroys the History expansion"
    )


def test_log_panel_uses_one_native_scroll_surface():
    """Live arrivals must not rebuild the log or drive its scroll position."""
    from services.webui.components import log_panel

    text = Path(log_panel.__file__).read_text(encoding="utf-8")
    panel_body = text.split("class LogPanel")[1]
    update_body = panel_body.split("    def update(self, logs")[1].split("\n    def ")[0]
    assert "self.log = ui.column()" in panel_body
    assert "ui.log(" not in panel_body
    assert "label.move(self.log, 0)" in update_body
    assert "run_javascript" not in update_body
    assert "scrollTop" not in update_body


def test_event_detail_renders_the_full_body_as_markdown():
    from services.webui.components import log_panel

    text = Path(log_panel.__file__).read_text(encoding="utf-8")
    show_ref = text.split("    def _show_ref(self)")[1].split("\n    @staticmethod")[0]
    assert 'ui.column().classes("sop-markdown w-full")' in show_ref
    assert "ui.markdown(body)" in show_ref
    assert "```" not in show_ref


def test_live_screen_offers_the_workspace_folder_button():
    """Every run detail page must reveal its workspace in one click.

    The button itself is shared (components/kit.py) so the board card and the
    detail header cannot drift apart; what matters here is that the detail
    page still calls it, and that the helper still posts to the server route
    that resolves the folder from the job record.
    """
    from services.webui.components import kit, live_screen

    screen = Path(live_screen.__file__).read_text(encoding="utf-8")
    assert "open_folder_button(" in screen

    helper = Path(kit.__file__).read_text(encoding="utf-8")
    assert "open-folder" in helper
    assert "icons.OPEN_FOLDER" in helper
