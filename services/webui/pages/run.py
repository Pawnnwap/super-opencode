"""Live Run page: protocol readiness, launch form, board, live job screen."""

from __future__ import annotations

import time
from pathlib import Path

from nicegui import run as nicegui_run
from nicegui import ui

from services.webui import i18n, icons, theme
from services.webui.batch_launch import batch_launch_failure_message
from services.webui.components.board import JobBoard
from services.webui.components.busy import busy_buttons
from services.webui.components.hownow import HowNowPanel
from services.webui.jobs import get_job_manager, sync_max_parallel_jobs
from services.webui.launch import (
    launch_job,
    render_live_screen,
    require_workspace,
    save_and_apply_settings,
)
from services.webui.layout import active_jobs
from services.webui.preflight import hard_blockers
from services.webui.state import app_state


def _has_protocol(workspace: Path) -> bool:
    """True when a protocol file actually resolves in this workspace."""
    from supervisor.protocols.protocol import resolve_protocol_path

    return resolve_protocol_path(workspace).is_file()


def _render_readiness(workspace: Path, *, ready: bool | None = None) -> bool:
    """Protocol readiness strip; returns True when a protocol file exists.

    ``ready`` is passed in when the caller already resolved it, so the page
    and the launch gate can never disagree about the same filesystem fact.

    The strip says nothing when the protocol is there: the launch panel's own
    subtitle already names it, and a permanent green banner on a healthy page
    is noise. It exists to explain a blocker.
    """
    from supervisor.protocols.protocol import resolve_protocol_path

    if ready is None:
        ready = _has_protocol(workspace)
    if ready:
        return True

    proto_path = resolve_protocol_path(workspace)

    def _go() -> None:
        theme.outline_button(
            "Open Protocol Wizard",
            on_click=lambda: ui.navigate.to("/wizard"),
        )

    theme.notice(
        "bad",
        i18n.tr(
            "No {name} in {workspace} — Live Run would have nothing to execute.",
            name=proto_path.name,
            workspace=workspace.name,
        ),
        action=_go,
    )
    return False


def _launch_run(
    workspace: Path, plan_rounds: int, occam: bool, skills: bool,
) -> str:
    from supervisor.protocols.protocol import resolve_protocol_path

    return launch_job(
        "run",
        workspace,
        protocol_name=resolve_protocol_path(workspace).name,
        plan_mode_rounds=plan_rounds,
        enable_occam_razor=occam,
        enable_supervisor_skills=skills,
    )


def _harvest_template(workspace: Path) -> dict:
    """Snapshot the Harvester page settings for an automatic harvest."""
    from services.webui.pages.harvest import harvest_config_template

    return harvest_config_template(workspace)


def _schedule_single_cancel(
    job_id: str, cancel_at: float, workspace: Path,
) -> None:
    """Attach a scheduled cancel + auto-harvest to a just-enqueued run job."""
    from services.jobs.batch_schedule import schedule_job_cancel

    schedule_job_cancel(
        get_job_manager().store.store_dir,
        job_id,
        cancel_at,
        _harvest_template(workspace),
        harvest_parallel=int(app_state.get("harvest_parallel") or 1),
    )


def _launch_single(
    workspace: Path,
    plan_rounds: int,
    occam: bool,
    skills: bool,
    cancel_at: float | None = None,
) -> str:
    job_id = _launch_run(workspace, plan_rounds, occam, skills)
    if cancel_at is not None:
        _schedule_single_cancel(job_id, cancel_at, workspace)
    return job_id


def _render_launch_form(
    workspace: Path,
    *,
    locked: bool = False,
    missing: list[str] | None = None,
    board_ref: dict | None = None,
) -> None:
    """Launch controls: parameters left, the single action right."""
    missing = list(missing or [])
    with theme.panel(
        "Start a task",
        icon=icons.SECTION_START,
        subtitle=i18n.tr(
            "Protocol: {name} · one job per launch", name=workspace.name,
        ),
    ):
        if locked:
            # The lock covers LAUNCHING only. The rest of the page (board,
            # history, live screens) stays usable: a locked user still needs
            # to reopen yesterday's run and read what happened.
            #
            # No CTA here on purpose: the readiness strip above already owns
            # the one "Open Protocol Wizard" button. Two identical CTAs for two
            # different causes was the thing that made this screen unreadable.
            theme.notice(
                "warn",
                i18n.tr(
                    "Launch is locked: {missing}. Browsing and opening "
                    "finished tasks below is unaffected.",
                    missing=" and ".join(
                        missing or [i18n.t("requirements are not met")],
                    ),
                ),
            )
        # Laid out flat on purpose: these are the settings a launch depends on,
        # and hiding them behind a disclosure made the effective options easy
        # to miss. Each one writes straight to the settings store, so the
        # wizard's copies of the same values and these can never disagree.
        def _persist() -> None:
            app_state["plan_mode_rounds"] = int(plan_rounds.value or 0)
            app_state["enable_occam_razor"] = bool(occam.value)
            app_state["enable_supervisor_skills"] = bool(skills.value)
            app_state["workspace_template"] = str(template_select.value or "")
            app_state.schedule_save()

        with ui.row().classes("sop-row"):
            plan_rounds = ui.number(
                i18n.t("Plan mode rounds"),
                value=int(app_state.get("plan_mode_rounds", 2)),
                min=0,
                max=10,
                on_change=lambda _e: _persist(),
            ).classes("w-44")
            occam = ui.switch(
                i18n.t("Occam Razor"),
                value=bool(app_state.get("enable_occam_razor")),
                on_change=lambda _e: _persist(),
            )
            skills = ui.switch(
                i18n.t("Supervisor skills"),
                value=bool(app_state.get("enable_supervisor_skills")),
                on_change=lambda _e: _persist(),
            ).tooltip(
                "Show the supervisor a skill catalog it may load on demand "
                "(LOAD_SKILL); judge-context only.",
            )
            # Custom template store: named directories under <cwd>/templates/.
            # The list is scanned per render; a template created later shows
            # up after a page reload. A saved name that no longer exists
            # falls back to "no template" instead of a dangling selection.
            from supervisor.workspace.template_store import list_templates

            templates = list_templates()
            saved_template = str(app_state.get("workspace_template", "") or "")
            if saved_template not in templates:
                saved_template = ""
            template_select = ui.select(
                {"": i18n.t("(no template)"),
                 **{name: name for name in templates}},
                value=saved_template,
                label=i18n.t("Workspace template"),
                on_change=lambda _e: _persist(),
            ).classes("w-56").tooltip(
                i18n.t(
                    "At run start, files missing from the workspace are copied "
                    "in from <cwd>/templates/<name>/; existing files are never "
                    "overwritten."
                ),
            )
            # Template = complete bundle: workspace files (protocol, notes,
            # ...) plus the loaded settings snapshot (all parameters, harvest
            # included). Save snapshots the current cache + workspace files;
            # Load applies the template's settings into the cache.
            template_name_input = ui.input(
                i18n.t("New template name"),
                value="",
                placeholder=i18n.t("template name"),
            ).classes("w-44")

            async def _save_template() -> None:
                from services.config.settings import template_settings
                from supervisor.workspace.template_store import (
                    list_templates,
                    save_template,
                )

                name = str(template_name_input.value or "").strip()
                if not name:
                    ui.notify(
                        i18n.t("Enter a template name first."), type="warning",
                    )
                    return
                ws = str(app_state.get("workspace") or "").strip()
                if not ws or not Path(ws).is_dir():
                    ui.notify(
                        i18n.t("No usable workspace to save from."),
                        type="warning",
                    )
                    return
                try:
                    await nicegui_run.io_bound(
                        save_template,
                        name,
                        Path(ws),
                        template_settings(dict(app_state.as_mapping())),
                    )
                except Exception as exc:  # noqa: BLE001 - must never be silent
                    ui.notify(
                        i18n.tr(
                            "Save template failed: {detail}",
                            detail=f"{type(exc).__name__}: {str(exc)[:300]}",
                        ),
                        type="negative",
                    )
                    return
                names = list_templates()
                template_select.options = {
                    "": i18n.t("(no template)"),
                    **{item: item for item in names},
                }
                template_select.value = name
                template_select.update()
                _persist()
                template_name_input.value = ""
                ui.notify(i18n.tr("Template saved: {name}", name=name))

            def _load_template() -> None:
                from services.config.settings import DEFAULTS
                from supervisor.workspace.template_store import (
                    load_template_settings,
                )

                name = str(template_select.value or "").strip()
                if not name:
                    ui.notify(i18n.t("Pick a template first."), type="warning")
                    return
                settings = load_template_settings(name)
                if not settings:
                    ui.notify(
                        i18n.tr(
                            "Template {name} has no saved settings.", name=name,
                        ),
                        type="warning",
                    )
                    return
                for key, value in settings.items():
                    if key in DEFAULTS:
                        app_state[key] = value
                app_state.flush()
                ui.notify(
                    i18n.tr("Loaded template settings: {name}", name=name),
                )
                ui.run_javascript("location.reload()")

            theme.outline_button("Save template", on_click=_save_template)
            theme.outline_button("Load template settings", on_click=_load_template)
        with ui.row().classes("sop-row"):
            replicas = ui.number(
                i18n.t("Parallel instances"),
                value=1,
                min=1,
                max=16,
            ).classes("w-44").tooltip(
                ">1 clones this workspace N times (one isolated study per "
                "copy) and launches them as one batch.",
            )
            init_mode = ui.select(
                {"copy": i18n.t("Copy workspace (artifacts excluded)"),
                 "protocol": i18n.t("protocol.md only")},
                value="copy",
                label=i18n.t("Replica init"),
            ).tooltip(
                i18n.t("How each parallel instance's workspace is seeded."),
            ).classes("w-72")
            # Plain text inputs, not type=datetime-local: the native control's
            # empty-state placeholder ("yyyy/mm/日" under a Chinese browser)
            # follows the browser locale and cannot be overridden from web
            # code. The explicit placeholder pins the displayed format.
            scheduled_start = ui.input(
                i18n.t("Scheduled start (optional)"),
                value="",
                placeholder="yyyy/mm/dd hh:mm",
            ).classes("w-56").tooltip(
                i18n.t(
                    "Local date/time to launch this task later. Leave empty "
                    "to launch now."
                ),
            )
            scheduled_cancel = ui.input(
                i18n.t("Scheduled cancel (optional)"),
                value="",
                placeholder="yyyy/mm/dd hh:mm",
            ).classes("w-56").tooltip(
                i18n.t(
                    "Local date/time to cancel this task; when reached, it is "
                    "cancelled and then harvested automatically."
                ),
            )

        def _launch_batch(
            count: int,
            *,
            init_mode: str,
            plan_rounds: int,
            occam: bool,
            skills: bool,
            cancel_at: float | None = None,
        ) -> list[str]:
            from services.webui.batch_launch import launch_study_batch

            save_and_apply_settings()
            sync_max_parallel_jobs()
            harvest_config = (
                _harvest_template(workspace) if cancel_at is not None else None
            )
            _batch_id, job_ids, _cfgs = launch_study_batch(
                app_state.as_mapping(),
                get_job_manager(),
                workspace,
                count,
                init_mode=init_mode,
                plan_mode_rounds=plan_rounds,
                enable_occam_razor=occam,
                enable_supervisor_skills=skills,
                cancel_at=cancel_at,
                harvest_config=harvest_config,
                harvest_parallel=int(app_state.get("harvest_parallel") or 1),
            )
            return job_ids

        def _schedule_launch(
            count: int,
            *,
            init_mode: str,
            plan_rounds: int,
            occam: bool,
            skills: bool,
            launch_at: float,
            cancel_at: float | None,
        ) -> dict:
            from services.jobs.launch_schedule import schedule_batch_launch

            save_and_apply_settings()
            sync_max_parallel_jobs()
            harvest_config = (
                _harvest_template(workspace) if cancel_at is not None else None
            )
            store = getattr(get_job_manager(), "store", None)
            if store is None:
                raise ValueError("job manager has no store for the scheduled start")
            return schedule_batch_launch(
                store.store_dir,
                launch_at,
                workspace=workspace,
                replicas=count,
                init_mode=init_mode,
                session_state=dict(app_state.as_mapping()),
                plan_mode_rounds=plan_rounds,
                enable_occam_razor=occam,
                enable_supervisor_skills=skills,
                harvest_config=harvest_config,
                harvest_parallel=int(app_state.get("harvest_parallel") or 1),
                cancel_at=cancel_at,
            )

        async def _launch() -> None:
            count = int(replicas.value or 1)
            start_at: float | None = None
            raw_start = str(scheduled_start.value or "").strip()
            if raw_start:
                from services.jobs.launch_schedule import validate_launch_at

                try:
                    start_at = validate_launch_at(raw_start)
                except ValueError:
                    ui.notify(
                        i18n.tr(
                            "Invalid scheduled start time: {value}",
                            value=raw_start,
                        ),
                        type="negative",
                    )
                    return
            cancel_at: float | None = None
            raw_cancel = str(scheduled_cancel.value or "").strip()
            if raw_cancel:
                from services.jobs.batch_schedule import validate_cancel_at

                try:
                    cancel_at = validate_cancel_at(raw_cancel)
                except ValueError:
                    ui.notify(
                        i18n.tr(
                            "Invalid scheduled cancel time: {value}",
                            value=raw_cancel,
                        ),
                        type="negative",
                    )
                    return
            if start_at is not None and cancel_at is not None and cancel_at <= start_at:
                ui.notify(
                    i18n.t(
                        "Scheduled cancel time must be after the scheduled start time."
                    ),
                    type="negative",
                )
                return
            # The enqueue walks the whole job store and builds configs; it
            # runs off the event loop (io_bound) so serving keeps going while
            # it works. The button stays disabled until it settles - a rapid
            # double click cannot launch the same task twice.
            async with busy_buttons(launch_button):
                try:
                    if start_at is not None:
                        await nicegui_run.io_bound(
                            _schedule_launch,
                            count,
                            init_mode=str(init_mode.value or "copy"),
                            plan_rounds=int(plan_rounds.value or 0),
                            occam=bool(occam.value),
                            skills=bool(skills.value),
                            launch_at=start_at,
                            cancel_at=cancel_at,
                        )
                        ui.notify(
                            i18n.tr(
                                "Scheduled start: {time}",
                                time=time.strftime(
                                    "%Y-%m-%d %H:%M",
                                    time.localtime(start_at),
                                ),
                            ),
                        )
                        scheduled_start.value = ""
                        board = (board_ref or {}).get("board")
                        if board is not None:
                            await board.refresh()
                            board.timer.active = True
                        return
                    if count > 1:
                        job_ids = await nicegui_run.io_bound(
                            _launch_batch,
                            count,
                            init_mode=str(init_mode.value or "copy"),
                            plan_rounds=int(plan_rounds.value or 0),
                            occam=bool(occam.value),
                            skills=bool(skills.value),
                            cancel_at=cancel_at,
                        )
                        if job_ids is None:
                            return
                        if cancel_at is not None:
                            ui.notify(
                                i18n.tr(
                                    "Batch launched: {n} instance(s) · cancel "
                                    "scheduled at {time}",
                                    n=len(job_ids),
                                    time=time.strftime(
                                        "%Y-%m-%d %H:%M",
                                        time.localtime(cancel_at),
                                    ),
                                ),
                            )
                        else:
                            ui.notify(
                                i18n.tr(
                                    "Batch launched: {n} instance(s)",
                                    n=len(job_ids),
                                ),
                            )
                        target = f"/run/{job_ids[0]}"
                    else:
                        job_id = await nicegui_run.io_bound(
                            _launch_single,
                            workspace,
                            int(plan_rounds.value or 0),
                            bool(occam.value),
                            bool(skills.value),
                            cancel_at,
                        )
                        if job_id is None:
                            return
                        if cancel_at is not None:
                            ui.notify(
                                i18n.tr(
                                    "Scheduled cancel set for {time}",
                                    time=time.strftime(
                                        "%Y-%m-%d %H:%M",
                                        time.localtime(cancel_at),
                                    ),
                                ),
                            )
                        target = f"/run/{job_id}"
                # BOTH branches need this, not just the batch one. Every way a
                # launch fails is a filesystem/settings failure (``shutil.Error``
                # on a file a running tool holds open, ``OSError`` writing the
                # job store, ``KeyError`` on a missing setting), never a
                # ValueError. Uncaught, they vanish into NiceGUI's async task
                # (its default handler only writes stderr, which the browser
                # never sees) while busy_buttons' finally re-enables the button -
                # the operator sees a Launch click that "does nothing".
                except Exception as exc:  # noqa: BLE001 - must never be silent
                    ui.notify(
                        batch_launch_failure_message(exc),
                        type="negative",
                    )
                    return
                ui.navigate.to(target)

        with ui.row().classes("w-full items-end gap-4 flex-wrap"):
            ui.space()
            launch_button = ui.button(
                i18n.t("Launch"), on_click=_launch,
            ).props(
                "color=primary",
            ).classes("px-6")
            if locked:
                launch_button.set_enabled(False)
        # No caption under the button: the lock notice above already names
        # every blocker, and printing the same list twice made the panel read
        # like two different problems.


def _has_running_job() -> bool:
    """Any live work in the store: running or queued for a slot."""
    return bool(active_jobs(get_job_manager()))


async def render(job_id: str = "") -> None:
    manager = get_job_manager()
    if job_id:
        # Viewing an existing job must never depend on the CURRENT workspace
        # resolving: history is history. (The live screen reads the folder
        # from the job record, not from the settings.)
        await render_live_screen(
            manager,
            job_id,
            job_type="run",
            base_path="/run",
            not_found_label=i18n.tr("Run job {id} not found.", id=job_id),
        )
        return

    workspace = require_workspace()
    if workspace is None:
        # No workspace means no launch — but the board is still the record of
        # what already ran, so it stays on the page instead of a dead end.
        theme.section_head("Task Board", icon=icons.SECTION_BOARD)
        JobBoard(manager, "run")
        return

    # The lock gates LAUNCHING, never VIEWING: the board and every live screen
    # stay reachable so a half-configured machine can still read its own
    # history.
    #
    # One source of truth (preflight) instead of a hand-rolled flag: the old
    # `locked = not tests_ok()` ignored a missing protocol entirely, so the
    # button stayed bright and the job failed on the worker side.
    has_running = await nicegui_run.io_bound(_has_running_job)
    proto_ok = _has_protocol(workspace)
    blocked = hard_blockers(workspace, forgive_probes=has_running)
    locked = bool(blocked)
    missing = [blocker.label for blocker in blocked]

    theme.page_header(
        "Live Run",
        "Launch against the saved protocol, watch the queue, open any task for "
        "its live stream.",
        kicker="Execute",
    )
    _render_readiness(workspace, ready=proto_ok)
    # Launch parameters first, then the on-demand sweep, then the board. The
    # holder lets the form wake the board after a schedule is saved: an idle
    # board pauses its own timer, and the new pending-launch card must show.
    board_ref: dict = {}
    _render_launch_form(
        workspace, locked=locked, missing=missing, board_ref=board_ref,
    )
    HowNowPanel()

    # The board's "Auto-refresh" switch owns the cadence; this states it, and
    # it is the only place on the page that does.
    theme.section_head(
        "Task Board",
        icon=icons.SECTION_BOARD,
        hint="live · 1.5 s refresh",
    )
    board = JobBoard(manager, "run")
    board_ref["board"] = board
