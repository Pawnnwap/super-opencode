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