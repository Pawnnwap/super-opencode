"""Wizard model fields are editable droplists, not free-text inputs.

Every model control (judge, agent, both backups) must render its source's
candidate ids by default — picking is the normal path — while still accepting
a typed id (Quasar ``use-input`` + ``add-unique``): typing filters the same
list with a plain substring match and Enter confirms.
"""

from __future__ import annotations

import asyncio

from nicegui import ui
from nicegui.testing.user_simulation import user_simulation

from services.webui import i18n, layout
from services.webui.pages import wizard
from services.webui.state import app_state

_ENDPOINT = "http://judge.test/v1"


def test_model_fields_render_as_comboboxes_with_source_lists(monkeypatch):
    i18n.set_lang("en")
    monkeypatch.setattr(
        app_state, "opencode_models", ["alpha/model-1", "beta/model-2"],
    )
    monkeypatch.setattr(app_state, "model_list_engine", "opencode")
    monkeypatch.setattr(
        app_state, "supervisor_models", ["judge/model-x", "judge/model-y"],
    )
    monkeypatch.setattr(app_state, "supervisor_models_url", _ENDPOINT)
    # No background fetch during the render test.
    monkeypatch.setattr(
        app_state,
        "model_fetch_attempts",
        {"agent::opencode::", f"supervisor::{_ENDPOINT}"},
    )
    for key, value in {
        "engine": "opencode",
        "workspace": "",
        "base_url": _ENDPOINT,
        "openai_key": "sk-test",
        "opencode_model": "alpha/model-1",
        "opencode_model_backup": "beta/model-2",
        "supervisor_model": "judge/model-x",
        "supervisor_model_backup": "judge/model-y",
    }.items():
        monkeypatch.setitem(app_state.values, key, value)

    async def page() -> None:
        layout.apply_theme()
        wizard.render()

    async def scenario() -> None:
        async with user_simulation(page) as user:
            await user.open("/")
            model_selects = {
                select.props.get("label"): select
                for select in user.find(kind=ui.select).elements
                if select.props.get("new-value-mode") == "add-unique"
            }
            assert set(model_selects) == {
                "Supervisor (judge) model",
                "Agent model (opencode)",
                "Agent backup model",
                "Supervisor backup model",
            }
            assert model_selects["Agent model (opencode)"].options == [
                "alpha/model-1",
                "beta/model-2",
            ]
            assert model_selects["Agent backup model"].options == [
                "alpha/model-1",
                "beta/model-2",
            ]
            assert model_selects["Supervisor (judge) model"].options == [
                "judge/model-x",
                "judge/model-y",
            ]
            assert model_selects["Supervisor backup model"].options == [
                "judge/model-x",
                "judge/model-y",
            ]
            for select in model_selects.values():
                # Typing filters the droplist and Enter accepts a typed id.
                assert select.props.get("use-input") is True
                assert select.props.get("input-debounce") == 0
                assert select.value in select.options

    asyncio.run(scenario())


def test_current_value_stays_an_option_when_the_source_list_is_stale(monkeypatch):
    """A configured model must never render as an empty field."""
    i18n.set_lang("en")
    monkeypatch.setattr(app_state, "opencode_models", [])
    monkeypatch.setattr(app_state, "model_list_engine", "opencode")
    monkeypatch.setattr(app_state, "supervisor_models", [])
    monkeypatch.setattr(app_state, "supervisor_models_url", "")
    monkeypatch.setattr(
        app_state,
        "model_fetch_attempts",
        {"agent::opencode::", "supervisor::"},
    )
    for key, value in {
        "engine": "opencode",
        "workspace": "",
        "base_url": "",
        "opencode_model": "custom/agent-id",
        "opencode_model_backup": "",
        "supervisor_model": "custom/judge-id",
        "supervisor_model_backup": "custom/judge-backup",
    }.items():
        monkeypatch.setitem(app_state.values, key, value)

    async def page() -> None:
        layout.apply_theme()
        wizard.render()

    async def scenario() -> None:
        async with user_simulation(page) as user:
            await user.open("/")
            model_selects = {
                select.props.get("label"): select
                for select in user.find(kind=ui.select).elements
                if select.props.get("new-value-mode") == "add-unique"
            }
            assert model_selects["Agent model (opencode)"].options == [
                "custom/agent-id",
            ]
            assert model_selects["Supervisor (judge) model"].options == [
                "custom/judge-id",
            ]
            # An unset model renders an empty, still typable combobox.
            assert model_selects["Agent backup model"].options == []
            assert model_selects["Agent backup model"].value is None

    asyncio.run(scenario())
