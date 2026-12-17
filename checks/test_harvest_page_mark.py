"""Harvester page: the selection list marks runs it already collected.

A real page render, because the mark is an element, not a record lookup: the
run board has carried this glyph on its history cards for a while, and the
operator needs the same "this one is done already" answer while picking runs
to collect — otherwise the only way to learn it was to launch a duplicate
harvest and read INDEX.md afterwards.

The contract:
- a run with a per-run folder in any harvest batch renders the mark;
- a never-collected run does not, but keeps the fixed slot so every row's
  state pill starts at the same x;
- the tooltip names the folder the run went into.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from nicegui import ui
from nicegui.testing.user_simulation import user_simulation

from services.webui import i18n, layout, ui_state
from services.webui.jobs import get_job_manager
from services.webui.pages import harvest
from services.webui.state import app_state


@pytest.fixture(autouse=True)
def isolated_page(monkeypatch, tmp_path):
    """One collected run, one fresh run, and the harvest that collected it."""
    from services.config import settings
    from services.jobs.store_client import StoreJobClient
    from services.webui import jobs

    manager = StoreJobClient(str(tmp_path / "jobs"))
    batch = tmp_path / "harvest_20261112_090000"
    batch.mkdir()
    (batch / "study_a__run_done").mkdir()
    for job_id in ("run_done", "run_fresh"):
        manager.store.save_job_state(
            job_id,
            {
                "type": "run",
                "state": "SUCCESS",
                "config": {"workspace": str(tmp_path)},
                "updated_at": time.time(),
            },
        )
    manager.store.save_job_state(
        "harvest_x",
        {
            "type": "harvest",
            "state": "SUCCESS",
            "config": {"harvest_dir": str(batch)},
            "updated_at": time.time(),
        },
    )
    monkeypatch.setattr(jobs, "_manager", manager)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(ui_state, "_EXPANSIONS", {})
    # Skip the page's model-list autofetch (a subprocess probe) in tests.
    monkeypatch.setattr(app_state, "model_fetch_attempts", {"harvest::opencode::"})
    i18n.set_lang("en")
    yield batch
    i18n.set_lang("en")


async def _page() -> None:
    layout.apply_theme()
    await layout.render_shell("harvest", get_job_manager())
    await harvest.render()


def _with_class(user, cls: str, kind=ui.element) -> list:
    return [
        element
        for element in user.find(kind=kind).elements
        if cls in element._classes
    ]


def test_only_collected_runs_get_the_mark():
    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see("Select finished runs")
            await user.should_see("run_done")
            await user.should_see("run_fresh")
            marks = _with_class(user, "sop-listrow__harvest", ui.icon)
            slots = _with_class(user, "sop-listrow__mark")
            assert len(marks) == 1, "exactly the collected run is marked"
            assert len(slots) == 2, "every row keeps the same fixed slot"

    asyncio.run(scenario())


def test_the_mark_names_the_folder_it_went_to(isolated_page):
    batch = isolated_page

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            texts = [tip.text for tip in user.find(kind=ui.tooltip).elements]
            marks = [
                text for text in texts
                if text.startswith("Harvested into")
            ]
            assert len(marks) == 1
            assert str(batch) in marks[0]

    asyncio.run(scenario())


def test_selection_list_pages_its_rows(monkeypatch, tmp_path):
    """Hundreds of matching runs must not build a row widget tree in one go."""
    from services.config import settings
    from services.jobs.store_client import StoreJobClient
    from services.webui import jobs

    manager = StoreJobClient(str(tmp_path / "paging_jobs"))
    now = time.time()
    total = harvest._LIST_PAGE + 5
    for index in range(total):
        manager.store.save_job_state(
            f"run_{index:03d}",
            {
                "type": "run",
                "state": "SUCCESS",
                "config": {"workspace": str(tmp_path)},
                "updated_at": now - index,
            },
        )
    monkeypatch.setattr(jobs, "_manager", manager)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(ui_state, "_EXPANSIONS", {})
    monkeypatch.setattr(app_state, "model_fetch_attempts", {"harvest::opencode::"})
    i18n.set_lang("en")

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see("Select finished runs")
            rows = lambda: _with_class(user, "sop-listrow", ui.row)
            assert len(rows()) == harvest._LIST_PAGE
            await user.should_see("Show 5 more")
            user.find("Show 5 more").click()
            assert len(rows()) == total
            await user.should_not_see("Show 5 more")

    asyncio.run(scenario())
    i18n.set_lang("en")


# ── Selection list paging ────────────────────────────────────────────────────
#
# The list is paged at ``_LIST_PAGE`` rows: one build used to construct a row
# widget tree per finished run in the store, which blocked the event loop and
# tripped NiceGUI's 3 s response_timeout. These tests pin the paging contract
# on top of the row-count test above: append (never rebuild), select/count
# over ALL matches, and a paging control that exists only beyond one page.


def _seed_runs(manager, count: int, tmp_path) -> None:
    """*count* finished runs, newest first, all inside the default filter."""
    now = time.time()
    for index in range(count):
        manager.store.save_job_state(
            f"run_{index:03d}",
            {
                "type": "run",
                "state": "SUCCESS",
                "config": {"workspace": str(tmp_path)},
                "updated_at": now - index,
            },
        )


@pytest.fixture()
def paged_env(monkeypatch, tmp_path):
    """An empty store the test seeds itself; English UI, no panel memory."""
    from services.config import settings
    from services.jobs.store_client import StoreJobClient
    from services.webui import jobs

    manager = StoreJobClient(str(tmp_path / "paging_jobs"))
    monkeypatch.setattr(jobs, "_manager", manager)
    monkeypatch.setattr(settings, "_SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(ui_state, "_EXPANSIONS", {})
    monkeypatch.setattr(app_state, "model_fetch_attempts", {"harvest::opencode::"})
    i18n.set_lang("en")
    yield manager, tmp_path
    i18n.set_lang("en")


def _rows(user) -> list:
    return _with_class(user, "sop-listrow", ui.row)


def test_show_more_appends_rows_and_keeps_the_first_page(paged_env):
    """Paging must append: rebuilding would throw the scroll position away.

    ``user.find`` yields a SET, so rows are compared by id + object identity:
    a rebuild would replace every original row with fresh elements.
    """
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 5
    _seed_runs(manager, total, tmp_path)

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see("Select finished runs")
            before = {row.id: row for row in _rows(user)}
            assert len(before) == harvest._LIST_PAGE
            user.find("Show 5 more").click()
            after = {row.id: row for row in _rows(user)}
            assert len(after) == total
            assert before.keys() < after.keys(), "the first page must survive"
            assert all(after[job_id] is row for job_id, row in before.items())

    asyncio.run(scenario())


def test_select_matching_covers_runs_beyond_the_first_page(paged_env):
    """The button selects and counts every match, not only the rendered rows."""
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 5
    _seed_runs(manager, total, tmp_path)

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see("Select finished runs")
            user.find("Select matching").click()
            await user.should_see(f"Harvest selected ({total})")
            await user.should_see(
                f"{total} matching · {total} selected · {total} finished run(s)"
            )

    asyncio.run(scenario())


def test_paging_control_only_beyond_one_page(paged_env):
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 1
    _seed_runs(manager, total, tmp_path)

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see("Show 1 more")
            await user.should_see(
                f"Showing {harvest._LIST_PAGE} of {total} matching run(s)"
            )

    asyncio.run(scenario())


def test_exactly_one_page_has_no_paging_control(paged_env):
    manager, tmp_path = paged_env
    _seed_runs(manager, harvest._LIST_PAGE, tmp_path)

    async def scenario() -> None:
        async with user_simulation(_page) as user:
            await user.open("/")
            await user.should_see(
                f"{harvest._LIST_PAGE} matching · 0 selected · "
                f"{harvest._LIST_PAGE} finished run(s)"
            )
            # The "Showing x of y" footer stays empty: one page is everything.
            await user.should_not_see("matching run(s)")
            assert len(_rows(user)) == harvest._LIST_PAGE

    asyncio.run(scenario())


def _panel_root(panels: list):
    """A page that builds the HarvesterPanel and hands it back to the test."""
    async def root() -> None:
        layout.apply_theme()
        manager = get_job_manager()
        runs, problems = harvest._load_runs_and_problems(manager)
        panels.append(harvest.HarvesterPanel(manager, runs, problems))

    return root


def test_query_change_repages_and_selects_every_match(paged_env):
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 5
    _seed_runs(manager, total, tmp_path)
    panels: list = []

    async def scenario() -> None:
        async with user_simulation(_panel_root(panels)) as user:
            await user.open("/")
            (panel,) = panels
            assert len(panel._rows) == harvest._LIST_PAGE
            with user.client:
                panel._show_more()
            assert len(panel._rows) == total
            with user.client:
                panel.match_input.value = "run_0"
                panel._on_query(None)
            # Every match is selected and counted, but only one page is built.
            assert panel.selected == {run["id"] for run in panel.runs}
            assert len(panel._rows) == harvest._LIST_PAGE
            assert panel.launch_button.text == f"Harvest selected ({total})"

    asyncio.run(scenario())


def test_filter_change_resets_paging(paged_env):
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 10
    _seed_runs(manager, total, tmp_path)
    panels: list = []

    async def scenario() -> None:
        async with user_simulation(_panel_root(panels)) as user:
            await user.open("/")
            (panel,) = panels
            with user.client:
                panel._show_more()
            assert len(panel._rows) == total
            with user.client:
                panel.state_filter.value = "terminal"
                panel._on_filter(None)
            assert panel._render_limit == harvest._LIST_PAGE
            assert len(panel._rows) == harvest._LIST_PAGE

    asyncio.run(scenario())


def test_show_more_is_a_noop_once_everything_is_rendered(paged_env):
    manager, tmp_path = paged_env
    total = harvest._LIST_PAGE + 5
    _seed_runs(manager, total, tmp_path)
    panels: list = []

    async def scenario() -> None:
        async with user_simulation(_panel_root(panels)) as user:
            await user.open("/")
            (panel,) = panels
            with user.client:
                panel._show_more()
                panel._show_more()  # nothing left: must not rebuild or crash
            assert len(panel._rows) == total

    asyncio.run(scenario())