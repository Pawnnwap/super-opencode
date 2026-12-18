"""Harvester page: pick finished runs, distil them into one clean folder."""

from __future__ import annotations

import time
from pathlib import Path

from nicegui import run as nicegui_run
from nicegui import ui

from services.config.supervisor_config_builder import build_supervisor_config
from services.jobs.harvest import (
    COMPLETED_STATES,
    DEFAULT_HARVEST_PROMPT,
    HARVEST_JOB_TYPE,
    HARVESTABLE_STATES,
    harvest_batch_dir,
    make_batch_dir,
    match_query,
    scan_harvest_dirs,
    search_text,
)
from services.webui import i18n, icons, theme
from services.webui.components.board import JobBoard
from services.webui.components.busy import busy_buttons
from services.webui.components.kit import harvested_mark
from services.webui.jobs import get_job_manager, sync_max_parallel_jobs
from services.webui.launch import render_live_screen, save_and_apply_settings
from services.webui.layout import _store_snapshot, format_status_pill
from services.webui.state import app_state

_FILTERS = {
    "completed": "Completed (SUCCESS + BLOCKED)",
    "terminal": "All finished (incl. failed)",
    "SUCCESS": "SUCCESS",
    "BLOCKED": "BLOCKED",
    "FAILED": "FAILED",
    "CANCELLED": "CANCELLED",
    "ABANDONED": "ABANDONED",
}

# Rows rendered per page of the selection list. A live store holds hundreds
# of finished runs; building a widget tree for every matching run in one go
# blocked the event loop for seconds (2026-12-17: a 4.6 s watchdog scheduling
# delay, 2700+ elements for the default filter). History pages its cards for
# the same reason; "Show more" appends the next page.
_LIST_PAGE = 50

_HARVEST_ENGINES = ("opencode", "codex", "pi")


def _filter_states(key: str) -> frozenset[str]:
    if key == "completed":
        return COMPLETED_STATES
    if key == "terminal":
        return HARVESTABLE_STATES
    return frozenset({key})


def _split_for_parallel(
    job_ids: tuple[str, ...], workers: int,
) -> list[tuple[str, ...]]:
    """Deal the selected runs round-robin over *workers* harvesters.

    Each group becomes its own harvest job, so the groups must be disjoint
    and cover the whole selection; round-robin keeps the harvesters evenly
    loaded whatever the selection size, and the page's newest-first order
    survives inside each group. Asking for more harvesters than runs is
    capped: a harvester with nothing to do would only fail with "no selected
    runs".
    """
    count = max(1, min(int(workers or 1), len(job_ids)))
    groups: list[list[str]] = [[] for _ in range(count)]
    for index, job_id in enumerate(job_ids):
        groups[index % count].append(job_id)
    return [tuple(group) for group in groups]


def _load_runs_and_problems(manager) -> tuple[list[dict], list[str]]:
    """Finished run records, their harvest mark, and what broke the mark.

    ``harvest_dir`` comes from the same reverse link the run board uses:
    :func:`scan_harvest_dirs` reads the per-run folders under every harvest
    batch, so a run that was already harvested (even by a harvest that later
    failed) is marked here too. One store walk answers both questions — the
    harvest records are in the same listing. The second element names every
    harvest folder the mark could not be built from, so a moved or deleted
    location is visible instead of silently reading as "never collected".
    """
    runs: list[dict] = []
    harvest_dirs: list[str] = []
    # The shared cached snapshot, not a raw list_jobs walk: with 800+ job
    # files the uncached parse took seconds, the browser dropped the page
    # mid-render, and the cancelled io_bound returned None into the panel.
    # Same source the shell and run page read (TTL + per-file parse cache).
    for job_id, state in _store_snapshot(manager).items():
        record_type = state.get("type")
        if record_type == HARVEST_JOB_TYPE:
            harvest_dirs.append(harvest_batch_dir(state))
            continue
        if record_type != "run":
            continue
        if state.get("state") not in HARVESTABLE_STATES:
            continue
        workspace = str((state.get("config") or {}).get("workspace") or "")
        runs.append({
            "id": job_id,
            "state": state,
            "search": search_text(job_id, state),
            "workspace_exists": bool(workspace) and Path(workspace).is_dir(),
        })
    collected, problems = scan_harvest_dirs(harvest_dirs)
    for run in runs:
        harvest_dir = collected.get(run["id"], "")
        run["harvest_dir"] = harvest_dir
        if harvest_dir:
            # The batch folder a run was collected into is searchable, so
            # "type to select" also answers "which runs went into that batch".
            run["search"] += "\n" + harvest_dir.lower()
    runs.sort(key=lambda run: -float(run["state"].get("updated_at") or 0))
    return runs, problems


def _load_runs(manager) -> list[dict]:
    """The selection rows alone; the mark's problems are dropped."""
    return _load_runs_and_problems(manager)[0]


def _run_meta(run: dict) -> str:
    state = run["state"]
    config = state.get("config") or {}
    workspace = Path(str(config.get("workspace") or "")).name or "?"
    updated = float(state.get("updated_at") or 0)
    stamp = time.strftime("%m-%d %H:%M", time.localtime(updated)) if updated else "?"
    bits = [workspace, stamp]
    if run.get("workspace_exists") is False:
        bits.append(i18n.t("no workspace"))
    if state.get("batch_id"):
        bits.append(i18n.tr("batch {id}", id=state["batch_id"]))
    report_chars = len(str(state.get("report") or ""))
    if report_chars:
        bits.append(i18n.tr("report {n}c", n=f"{report_chars:,}"))
    return " · ".join(bits)


def _default_prompt() -> str:
    return str(app_state.get("harvest_prompt") or "").strip() or DEFAULT_HARVEST_PROMPT


def _default_location() -> str:
    saved = str(app_state.get("harvest_dir") or "").strip()
    if saved:
        return saved
    workspace = str(app_state.get("workspace") or "").strip()
    return str(Path(workspace) / "harvest") if workspace else ""


def _harvest_engine() -> str:
    engine = str(app_state.get("harvest_engine") or "opencode").strip().lower()
    return engine if engine in _HARVEST_ENGINES else "opencode"


def _harvest_model() -> str:
    return str(app_state.get("harvest_model") or "").strip()


def _harvest_model_candidates() -> list[str]:
    engine = _harvest_engine()
    if app_state.harvest_model_list_engine == engine:
        return list(app_state.harvest_models)
    if app_state.model_list_engine == engine:
        return list(app_state.opencode_models)
    return []


def _model_options(candidates: list[str], current: str) -> list[str]:
    ordered: dict[str, None] = {}
    for raw in [*candidates, current]:
        name = str(raw or "").strip()
        if name:
            ordered.setdefault(name, None)
    return list(ordered)


def _harvest_model_overrides() -> dict:
    """Harvest jobs use this page's engine/model, not the wizard's.

    A harvest is a single agent pass per run with no supervisor/judge loop,
    so judge fields are cleared instead of inherited from the Protocol Wizard.
    """
    return {
        "engine": _harvest_engine(),
        "opencode_model": _harvest_model() or None,
        "opencode_model_backup": None,
        "supervisor_model": "",
        "supervisor_model_backup": None,
        "supervisor_reasoning": "",
        "agent_reasoning": "",
    }


def harvest_config_template(workspace: Path | None = None) -> dict:
    """Snapshot the Harvester page's settings for an automatic batch harvest.

    The worker daemon builds the real harvest job after a scheduled cancel
    completes; this template carries the same location, prompt and
    harvester engine/model a manual launch would use, with secrets encrypted
    by ``SupervisorConfig.to_state_dict``.
    """
    location = _default_location()
    if not location and workspace is not None:
        location = str(Path(workspace) / "harvest")
    prompt = _default_prompt()
    template = build_supervisor_config(
        app_state.as_mapping(),
        protocol_path=Path(location) / "protocol.md",
        workspace=Path(location),
        harvest_job_ids=(),
        harvest_prompt=prompt,
        harvest_dir=location,
        **_harvest_model_overrides(),
    )
    return template.to_state_dict()


class HarvesterPanel:
    """Selection list + prompt/location form for one harvest launch."""

    def __init__(self, manager, runs: list[dict], problems=()):
        self.manager = manager
        self.runs = runs
        self.problems = list(problems)
        self.selected: set[str] = set()
        self._render_limit = _LIST_PAGE
        self._build()

    # -------------------------------------------------------------- build --

    def _build(self) -> None:
        with theme.panel(
            "Select finished runs", icon=icons.SECTION_SELECT_RUNS,
            subtitle=(
                "Type to auto-select matching runs (id, workspace, batch or "
                "final report), or tick them by hand."
            ),
        ):
            with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                self.match_input = ui.input(
                    i18n.t("Match"), value="", on_change=self._on_query,
                ).classes("mono w-80").props("clearable debounce=250")
                self.state_filter = ui.select(
                    {key: i18n.t(label) for key, label in _FILTERS.items()},
                    value="terminal", label=i18n.t("State"),
                    on_change=self._on_filter,
                ).classes("w-64")
                theme.outline_button("Select matching", on_click=self._select_shown)
                ui.button(
                    i18n.t("Clear"), on_click=self._clear,
                ).props("dense flat")
            self.count_label = ui.label("").classes("sop-hint")
            if self.problems:
                # A mark that silently vanished reads as "never collected" and
                # buys a duplicate harvest; name the folders instead.
                ui.label(
                    i18n.tr(
                        "{n} harvest folder(s) could not be used for the "
                        "collected mark:",
                        n=len(self.problems),
                    ),
                ).classes("sop-hint")
                for problem in self.problems[:5]:
                    ui.label(problem).classes("sop-hint mono text-xs")
                if len(self.problems) > 5:
                    ui.label(
                        i18n.tr("… and {n} more", n=len(self.problems) - 5),
                    ).classes("sop-hint")
            if self.runs:
                # The list is rebuilt whenever the query/filter changes; the
                # scroll position is remembered so a rebuild does not throw
                # the operator back to the top mid-selection.
                self._scroll_pos = 0.0
                self._scroll_guard_until = 0.0
                self.scroll = ui.scroll_area(
                    on_scroll=self._remember_scroll,
                ).classes("w-full sop-scroll").props("scrollbar-x=false").style(
                    "height: 21rem",
                )
                with self.scroll:
                    self.list_col = ui.column().classes("sop-list")
                # Outside the scroll area: the paging controls stay reachable
                # while the rows above them grow.
                with ui.row().classes(
                    "w-full items-center gap-3",
                ) as self.more_row:
                    self.more_label = ui.label("").classes("sop-hint")
                    self.more_button = theme.outline_button(
                        "", on_click=self._show_more,
                    )
            else:
                ui.label(
                    i18n.t(
                        "No finished runs in the store yet — run something "
                        "first.",
                    ),
                ).classes("sop-hint")
                self.list_col = None
                self.scroll = None
                self._scroll_pos = 0.0
                self._scroll_guard_until = 0.0

        with theme.panel(
            "Harvest output", icon=icons.SECTION_HARVEST_OUTPUT,
            subtitle=i18n.t(
                "Engine and model used by the harvester — independent of the "
                "Protocol Wizard.",
            ),
        ):
            with ui.row().classes("sop-row"):
                self.engine_select = ui.select(
                    list(_HARVEST_ENGINES),
                    value=_harvest_engine(),
                    label=i18n.t("Harvester engine"),
                    on_change=self._on_engine_change,
                ).classes("w-48")
                self.model_select = ui.select(
                    _model_options(
                        _harvest_model_candidates(), _harvest_model(),
                    ),
                    value=_harvest_model() or None,
                    label=i18n.t("Harvester model"),
                    with_input=True,
                    new_value_mode="add-unique",
                    on_change=self._on_model_change,
                ).classes("w-96 mono").tooltip(
                    i18n.t(
                        "Pick from the engine's model list, or type to filter "
                        "it; Enter keeps a typed id that is not listed.",
                    ),
                )
                self.refresh_models_button = theme.icon_button(
                    icons.REFRESH,
                    "Re-read the harvester engine's model list.",
                    on_click=lambda: self._refresh_models(
                        self.refresh_models_button,
                    ),
                )
            # Codex's model list is read from codex_base_url's /models, so the
            # endpoint must be configurable here (copied from the wizard's
            # Advanced section); without it codex never returns a model.
            self.codex_config = ui.column().classes("w-full gap-1")
            self._update_codex_config()
            # Where the files land is a decision-time fact: stays visible.
            self.location_input = ui.input(
                i18n.t("Harvest location"), value=_default_location(),
            ).classes("w-full mono").tooltip(
                i18n.t(
                    "A fresh harvest_<timestamp>/ folder is created inside "
                    "this location. Each run gets its own subfolder with "
                    "report.md, run.json and harvest.md; the root gets "
                    "INDEX.md and a batch HARVEST.md.",
                ),
            )
            def _prompt_caption() -> str:
                current = str(self.prompt_input.value or "").strip()
                custom = current and current != DEFAULT_HARVEST_PROMPT
                return i18n.t(
                    "Harvest prompt · custom" if custom
                    else "Harvest prompt · default",
                )

            self.prompt_caption = ui.label("").classes("sop-group")
            self.prompt_input = ui.textarea(
                i18n.t("Applied to each run"), value=_default_prompt(),
                on_change=lambda _e: self.prompt_caption.set_text(_prompt_caption()),
            ).classes("w-full mono").props("autogrow").style("min-height: 5rem")
            self.prompt_caption.set_text(_prompt_caption())
            with ui.row().classes("items-center gap-3"):
                self.parallel_input = ui.number(
                    i18n.t("Parallel harvesters"), value=1, min=1, max=16,
                ).classes("w-40").tooltip(
                    i18n.t(
                        "n > 1 deals the selected runs evenly over n harvesters, "
                        "each running as its own job in its own fresh "
                        "harvest_<timestamp>/ folder. Harvesters beyond Max "
                        "parallel jobs wait in the queue.",
                    ),
                )
                self.launch_button = ui.button(
                    i18n.t("Harvest selected"), on_click=self._launch,
                ).props("color=primary")
                self.launch_status = ui.label("").classes("sop-hint")
        self._schedule_model_autofetch()
        self._rebuild()

    # --------------------------------------------------------- engine/model --

    def _on_engine_change(self, event) -> None:
        engine = str(event.value or "opencode").strip().lower()
        if engine not in _HARVEST_ENGINES:
            engine = "opencode"
        app_state["harvest_engine"] = engine
        app_state.schedule_save()
        self._update_codex_config()
        self._update_model_options()

    def _on_model_change(self, event) -> None:
        value = str(event.value or "").strip()
        if not value:
            return
        app_state["harvest_model"] = value
        app_state.schedule_save()

    def _update_model_options(self) -> None:
        current = _harvest_model()
        self.model_select.options = _model_options(
            _harvest_model_candidates(), current,
        )
        self.model_select.value = current or None
        self.model_select.update()

    async def _refresh_models(self, button=None) -> None:
        from services.config.agent_models import fetch_agent_models

        engine = _harvest_engine()
        ui.notify(i18n.tr("Fetching {engine} model list…", engine=engine))
        async with busy_buttons(*([button] if button is not None else [])):
            models = await nicegui_run.io_bound(
                fetch_agent_models,
                engine,
                app_state.get("opencode_executable") or "",
                app_state.get("codex_base_url") or "",
                app_state.get("codex_api_key") or "",
            )
        if models:
            app_state.harvest_models = models
            app_state.harvest_model_list_engine = engine
            self._update_model_options()
            ui.notify(
                i18n.tr(
                    "Fetched {n} {engine} models.",
                    n=len(models), engine=engine,
                ),
            )
            return
        ui.notify(
            i18n.tr(
                "No models returned for {engine} (codex needs a base URL with "
                "a /models endpoint; pi needs a working `pi --list-models`).",
                engine=engine,
            ),
        )

    def _codex_input(self, key: str, label: str, *, password: bool = False):
        """One wizard-style bound input; edits write the shared setting."""
        def _change(e) -> None:
            app_state[key] = e.value
            app_state.schedule_save()

        return ui.input(
            i18n.t(label),
            value=app_state.get(key) or "",
            password=password,
            on_change=_change,
        ).classes("w-72 mono")

    def _update_codex_config(self) -> None:
        """The wizard's codex endpoint fields, shown only when codex is set."""
        self.codex_config.clear()
        if _harvest_engine() != "codex":
            return
        with self.codex_config:
            with ui.row().classes("sop-row"):
                self._codex_input(
                    "codex_base_url", "Codex base URL (responses API)",
                )
                self._codex_input(
                    "codex_api_key", "Codex API key", password=True,
                )

    def _schedule_model_autofetch(self) -> None:
        """Warm the model droplist once per page view, like the wizard."""
        ui.timer(0.25, self._autofetch_models, once=True)

    async def _autofetch_models(self) -> None:
        from services.config.agent_models import fetch_agent_models

        engine = _harvest_engine()
        # A cache that already holds this engine's list needs no probe; the
        # wizard's cache is reused when it matches, and a probe that already
        # ran for this engine+endpoint is not repeated.
        if app_state.harvest_model_list_engine == engine:
            return
        if app_state.model_list_engine == engine:
            return
        key = f"harvest::{engine}::{app_state.get('codex_base_url') or ''}"
        if key in app_state.model_fetch_attempts:
            return
        app_state.model_fetch_attempts.add(key)
        models = await nicegui_run.io_bound(
            fetch_agent_models,
            engine,
            app_state.get("opencode_executable") or "",
            app_state.get("codex_base_url") or "",
            app_state.get("codex_api_key") or "",
        )
        if models:
            app_state.harvest_models = models
            app_state.harvest_model_list_engine = engine
            self._update_model_options()

    # ------------------------------------------------------------ filters --

    def _visible(self) -> list[dict]:
        states = _filter_states(str(self.state_filter.value or "terminal"))
        query = str(self.match_input.value or "")
        return [
            run
            for run in self.runs
            if run["state"].get("state") in states
            and match_query(query, run["search"])
        ]

    def _on_query(self, _event) -> None:
        query = str(self.match_input.value or "").strip()
        if query:
            self.selected = {run["id"] for run in self._visible()}
        self._render_limit = _LIST_PAGE
        self._rebuild()

    def _on_filter(self, _event) -> None:
        if str(self.match_input.value or "").strip():
            self.selected = {run["id"] for run in self._visible()}
        self._render_limit = _LIST_PAGE
        self._rebuild()

    def _select_shown(self) -> None:
        self.selected.update(run["id"] for run in self._visible())
        self._rebuild()

    def _clear(self) -> None:
        self.selected.clear()
        self._rebuild()

    def _toggle(self, job_id: str, event) -> None:
        if event.value:
            self.selected.add(job_id)
        else:
            self.selected.discard(job_id)
        row = getattr(self, "_rows", {}).get(job_id)
        if row is not None:
            if event.value:
                row.classes(add="sop-listrow--on")
            else:
                row.classes(remove="sop-listrow--on")
        self._update_counts()

    # ------------------------------------------------------------- render --

    def _update_counts(self, visible: list[dict] | None = None) -> None:
        matched = self._visible() if visible is None else visible
        self.count_label.set_text(
            i18n.tr(
                "{matched} matching · {selected} selected · {total} finished run(s)",
                matched=len(matched), selected=len(self.selected),
                total=len(self.runs),
            ),
        )
        self.launch_button.set_text(
            i18n.tr("Harvest selected ({n})", n=len(self.selected))
            if self.selected
            else i18n.t("Harvest selected"),
        )

    def _remember_scroll(self, event) -> None:
        # A rebuild collapses the content, and the browser then reports
        # scrollTop=0 without the operator touching anything. Remembering
        # that would lose the position the restore is about to use.
        if time.monotonic() < self._scroll_guard_until:
            return
        self._scroll_pos = float(event.vertical_position or 0)

    def _render_row(self, run: dict) -> None:
        """One selection row; created inside ``self.list_col``."""
        job_id = run["id"]
        state = str(run["state"].get("state") or "UNKNOWN")
        selected = job_id in self.selected
        row = ui.row().classes(
            "sop-listrow flex-nowrap"
            + (" sop-listrow--on" if selected else ""),
        )
        self._rows[job_id] = row
        with row:
            ui.checkbox(
                value=selected,
                on_change=lambda e, jid=job_id: self._toggle(jid, e),
            ).props("dense").classes("shrink-0")
            ui.label(job_id).classes("mono text-xs shrink-0 sop-jobcard__id").style(
                "width:150px",
            )
            # Fixed slot even when empty, exactly where the run board puts it
            # (left of the state pill): the pills start on the same x on every
            # row, marked or not.
            with ui.element("div").classes("sop-listrow__mark shrink-0"):
                harvest_dir = str(run.get("harvest_dir") or "")
                if harvest_dir:
                    # Same quiet glyph the run board's cards carry; the
                    # tooltip names the folder it was collected into.
                    harvested_mark(harvest_dir, cls="sop-listrow__harvest")
            ui.html(format_status_pill(state)).classes("shrink-0")
            ui.label(_run_meta(run)).classes(
                "sop-listrow__meta truncate grow",
            )

    def _update_more(self, visible: list[dict], rendered: int) -> None:
        remaining = len(visible) - rendered
        self.more_row.set_visibility(remaining > 0)
        if remaining <= 0:
            return
        self.more_label.set_text(
            i18n.tr(
                "Showing {shown} of {total} matching run(s)",
                shown=rendered, total=len(visible),
            ),
        )
        self.more_button.set_text(
            i18n.tr("Show {n} more", n=min(_LIST_PAGE, remaining)),
        )

    def _rebuild(self) -> None:
        visible = self._visible()
        self._update_counts(visible)
        if self.list_col is None:
            return
        shown = visible[: self._render_limit]
        saved_position = self._scroll_pos
        self._scroll_guard_until = time.monotonic() + 1.0
        self.list_col.clear()
        self._rows = {}
        with self.list_col:
            for run in shown:
                self._render_row(run)
            if not visible:
                ui.label(i18n.t("No matching runs.")).classes("sop-hint")
        self._update_more(visible, len(shown))
        # Restore AFTER the new rows exist, so the offset is meaningful.
        if self.scroll is not None and saved_position:
            self.scroll.scroll_to(pixels=saved_position)

    def _show_more(self) -> None:
        """Append the next page of rows without rebuilding the rendered ones."""
        visible = self._visible()
        start = len(self._rows)
        if start >= len(visible):
            self._update_more(visible, start)
            return
        self._render_limit += _LIST_PAGE
        end = min(self._render_limit, len(visible))
        with self.list_col:
            for run in visible[start:end]:
                self._render_row(run)
        self._update_more(visible, end)

    # ------------------------------------------------------------- launch --

    def _enqueue_batch(
        self,
        groups: list[tuple[str, ...]],
        location: str,
        prompt: str,
    ) -> tuple[list[str], list[Path], Exception | None]:
        """The off-loop half of the launch: settings, config build, enqueue.

        One harvest job per group, each inside its own fresh batch folder, so
        parallel harvesters never write the same INDEX.md / HARVEST.md. The
        enqueue's collision scan walks the whole job store; on the loop
        thread that froze serving for 40s+ while jobs streamed logs to the
        same directory (2026-12-15). Runs on the io_bound worker thread.

        Returns ``(job_ids, batches, error)``. A failure is returned instead
        of raised once harvesters are queued: those jobs keep running, so the
        operator has to be told which ones exist. Folder creation, config
        build and enqueue can fail with OSError (folder or job store write)
        or KeyError (a missing setting) as well as the workspace-collision
        ValueError. Only ValueError was caught, so the rest escaped to
        NiceGUI's default handler - a stderr line the browser never shows -
        leaving the operator with a Harvest click that silently did nothing.
        """
        app_state["harvest_prompt"] = prompt
        app_state["harvest_dir"] = location
        save_and_apply_settings()
        sync_max_parallel_jobs()
        overrides = _harvest_model_overrides()
        job_ids: list[str] = []
        batches: list[Path] = []
        try:
            for group in groups:
                batch = make_batch_dir(location)
                batches.append(batch)
                config = build_supervisor_config(
                    app_state.as_mapping(),
                    protocol_path=batch / "protocol.md",
                    workspace=batch,
                    harvest_job_ids=group,
                    harvest_prompt=prompt,
                    harvest_dir=str(batch),
                    **overrides,
                )
                job_ids.append(self.manager.enqueue_job(HARVEST_JOB_TYPE, config))
        except Exception as exc:  # noqa: BLE001 - must never be silent
            # Drop the folders no harvester claimed, so a retry starts clean.
            for batch in batches[len(job_ids):]:
                try:
                    batch.rmdir()
                except OSError:
                    pass
            return job_ids, batches[: len(job_ids)], exc
        return job_ids, batches, None

    async def _launch(self) -> None:
        job_ids = tuple(
            run["id"] for run in self.runs if run["id"] in self.selected
        )
        if not job_ids:
            ui.notify(
                i18n.t("Select at least one finished run."), type="warning",
            )
            return
        location = str(self.location_input.value or "").strip()
        if not location:
            ui.notify(i18n.t("Set a harvest location."), type="warning")
            return
        prompt = (
            str(self.prompt_input.value or "").strip() or DEFAULT_HARVEST_PROMPT
        )
        groups = _split_for_parallel(
            job_ids, int(float(self.parallel_input.value or 1)),
        )

        async with busy_buttons(self.launch_button):
            try:
                result = await nicegui_run.io_bound(
                    self._enqueue_batch, groups, location, prompt,
                )
            except Exception as exc:  # noqa: BLE001 - must never be silent
                ui.notify(
                    i18n.tr(
                        "Harvest launch failed: {detail}",
                        detail=f"{type(exc).__name__}: {str(exc)[:400]}",
                    ),
                    type="negative",
                )
                return
        if result is None:
            # The off-loop call was cancelled (client dropped mid-launch) or
            # the app is shutting down; io_bound returns None, not a result.
            return
        launched, batches, error = result
        if error is not None:
            detail = f"{type(error).__name__}: {str(error)[:400]}"
            if launched:
                ui.notify(
                    i18n.tr(
                        "Harvest launch failed after {n} harvester(s) started "
                        "({ids}): {detail}",
                        n=len(launched), ids=", ".join(launched), detail=detail,
                    ),
                    type="negative",
                )
            else:
                ui.notify(
                    i18n.tr("Harvest launch failed: {detail}", detail=detail),
                    type="negative",
                )
            return
        if len(launched) == 1:
            ui.notify(
                i18n.tr(
                    "Harvest launched: {id} → {path}",
                    id=launched[0], path=batches[0],
                ),
            )
        else:
            ui.notify(
                i18n.tr(
                    "{n} harvesters launched: {ids}",
                    n=len(launched), ids=", ".join(launched),
                ),
            )
        ui.navigate.to(f"/harvest/{launched[0]}")


async def render(job_id: str = "") -> None:
    manager = get_job_manager()
    if job_id:
        await render_live_screen(
            manager,
            job_id,
            job_type=HARVEST_JOB_TYPE,
            base_path="/harvest",
            not_found_label=i18n.tr("Harvest job {id} not found.", id=job_id),
        )
        return

    theme.page_header(
        "Harvester",
        "Collect finished runs into one clean folder: a subfolder per run, a "
        "root index and a batch summary — then hand the folder to a reader.",
        kicker="Distil",
    )
    loaded = await nicegui_run.io_bound(_load_runs_and_problems, manager)
    if loaded is None:
        # io_bound returns None when the call is cancelled (client dropped
        # mid-render) or the app is shutting down; HarvesterPanel iterates
        # the list, so feeding it None crashed the page render.
        return
    runs, problems = loaded
    HarvesterPanel(manager, runs, problems)

    theme.section_head(
        "Harvest Board",
        icon=icons.SECTION_BOARD,
        hint="finished harvest jobs",
    )
    JobBoard(manager, HARVEST_JOB_TYPE, base_path="/harvest")
