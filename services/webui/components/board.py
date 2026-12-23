"""Job board: metrics, filters, active queue, and history."""

from __future__ import annotations

import asyncio
import logging
import time
from html import escape
from pathlib import Path
from typing import ClassVar

from nicegui import run as nicegui_run
from nicegui import ui

from services.jobs.batch_schedule import load_batch_schedules
from services.jobs.harvest import HARVEST_JOB_TYPE, harvest_batch_dir, scan_harvest_dirs
from services.jobs.job_states import (
    ACTIVE_JOB_STATES,
    ATTENTION_JOB_STATES,
    TERMINAL_JOB_STATES,
)
from services.jobs.launch_schedule import load_launch_schedules
from services.webui import i18n, icons, theme
from services.webui.components.busy import busy_buttons
from services.webui.components.kit import (
    harvested_mark,
    open_folder_button,
    workspace_glyph,
)
from services.webui.layout import format_status_pill
from services.webui.log_format import workspace_name, workspace_path
from services.webui.ui_state import state_expansion, stored_expansion
from supervisor.security.redaction import redact_text

logger = logging.getLogger(__name__)


def may_pause_autorefresh(
    auto_refresh: bool,
    active: int,
    scan_incomplete: bool,
) -> bool:
    """Whether the 1.5 s board timer may pause itself.

    Only a COMPLETE idle scan may pause: when a listed job's state was
    momentarily unreadable (the store is shared with the worker's writes),
    that job may well be the RUNNING one being watched — pausing on an
    incomplete scan froze the board silently (2026-11-02).
    """
    return bool(auto_refresh) and not active and not scan_incomplete


def _fmt_cancel_at(schedule: dict, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Local timestamp of a schedule's cancel time, '' when unreadable.

    The record is a JSON file an external editor can break; a bad value must
    not take the whole board rebuild down while it is being displayed.
    """
    try:
        return time.strftime(
            fmt,
            time.localtime(float(schedule.get("cancel_at") or 0)),
        )
    except (TypeError, ValueError, OSError):
        return ""


def _fmt_launch_at(schedule: dict, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Local timestamp of a scheduled launch's start time, '' when unreadable."""
    try:
        return time.strftime(
            fmt,
            time.localtime(float(schedule.get("launch_at") or 0)),
        )
    except (TypeError, ValueError, OSError):
        return ""


def _fmt_when(status: dict) -> str:
    """Compact local timestamp of the last write, '' when unknown.

    Deliberately minute-resolution: the board redraws on state changes only,
    and a seconds field would make every streaming card look stale the moment
    it was drawn.
    """
    ts = status.get("updated_at")
    if not isinstance(ts, (int, float)) or ts <= 0:
        return ""
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _fmt_duration(status: dict) -> str:
    """Elapsed time of a finished job, '' when the record predates created_at.

    Cards used to show only "when it last changed", so "did yesterday's run
    take 4 minutes or 4 hours" required opening the detail page.
    """
    try:
        created = float(status.get("created_at") or 0)
        updated = float(status.get("updated_at") or 0)
    except (TypeError, ValueError):
        return ""
    if created <= 0 or updated <= created:
        return ""
    seconds = int(updated - created)
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h{rest:02d}m"


# History is paged. A live store holds hundreds of finished jobs (the
# retention cap prunes LOG payloads, never the summary json), and building a
# card per job is hundreds of elements in one round trip: the browser stalls,
# the websocket bursts, and the panel arrives late or not at all. One page
# renders at a time; "Show more" appends the next.
_HISTORY_PAGE = 20


class JobBoard:
    """Self-refreshing board for one job type ("run" | "harvest")."""

    # Class-level fallback: the board tests build JobBoard with __new__, so
    # every read needs a map even when __init__ never ran. The harvest board
    # never scans one; the empty answers "not harvested".
    _collected: ClassVar[dict[str, str]] = {}
    _harvest_problems: ClassVar[list[str]] = []
    _harvest_problem_signature: ClassVar[tuple[str, ...]] = ()
    _batch_schedules: ClassVar[dict[str, dict]] = {}
    _launch_schedules: ClassVar[dict[str, dict]] = {}

    def __init__(
        self,
        job_manager,
        job_type: str,
        *,
        base_path: str | None = None,
    ):
        self.job_manager = job_manager
        self.job_type = job_type
        self.base_path = base_path or "/run"
        self._active_signature = None
        self._history_signature = None
        self._history_title = ""
        self._history_auto_opened = False
        # How many history cards the operator has asked to see. One page is
        # built at a time; "Show more" grows this by another page.
        self._history_limit = _HISTORY_PAGE
        self._history_total = 0
        # job_id -> (mtime_ns, size, record) for the store walk.
        self._state_cache: dict[str, tuple] = {}
        self._collect_task: asyncio.Task | None = None
        # Run-board only: run id -> its per-run harvest folder ("already
        # collected"), rebuilt by every scan.
        self._collected = {}
        # Harvest folders the mark could not be built from; surfaced, never
        # dropped silently (a moved location otherwise reads as "not
        # collected" and buys a duplicate harvest).
        self._harvest_problems: list[str] = []
        self._harvest_problem_signature: tuple[str, ...] = ()
        self._batch_schedules = {}
        self._launch_schedules = {}
        self._scheduled_signature = None
        # batch ids whose inline schedule editor the operator has open. Part
        # of the card signature so a board rebuild cannot swallow typed text.
        self._open_editors: set[str] = set()
        # Text typed into an open editor. A tick that changes a member's state
        # still rebuilds the whole column, so the draft is what survives it.
        self._editor_draft: dict[str, str] = {}
        # Pending scheduled starts (launch_schedules.json) get the same inline
        # editor state, keyed by schedule id.
        self._open_launch_editors: set[str] = set()
        self._launch_editor_draft: dict[str, str] = {}

        self._build_filters()
        self._empty_signature = None
        self.queue_col = ui.column().classes("w-full")
        with self.queue_col:
            self._empty_label = ui.column().classes("w-full")
            self.scheduled_col = ui.column().classes("w-full")
            self.active_col = ui.column().classes("w-full")
            # Built ONCE and never re-created: only its contents and
            # visibility change. Re-creating the expansion per refresh (the
            # old queue_col.clear() path) sent it back at the constructor
            # default, so a History the operator had just opened collapsed
            # again on the next 1.5 s tick.
            self._history_key = f"board.{self.job_type}.history"
            self.history_exp = state_expansion(
                self._history_key,
                i18n.t("History"),
                icon=icons.SECTION_HISTORY,
            ).classes("sop-fold")
            with self.history_exp:
                self.history_grid = ui.element("div").classes(
                    "sop-cards sop-cards--jobs",
                )
                # Footer: the one element that says how much of History is on
                # screen and offers the next page. It lives outside the grid
                # so appending cards never disturbs it.
                with ui.row().classes(
                    "w-full items-center gap-3 mt-1 flex-wrap",
                ) as self.history_footer:
                    self.history_count_label = ui.label("").classes("sop-hint")
                    self.history_more_button = ui.button(
                        i18n.t("Show more"),
                        on_click=self._show_more_history,
                    ).props("flat dense")
                self.history_footer.set_visibility(False)
            self.history_exp.set_visibility(False)
            self._empty_label.set_visibility(False)
        self.timer = ui.timer(1.5, self.refresh)
        # Page construction must never perform the store walk on the event
        # loop. A zero-delay async timer starts after the page is built.
        ui.timer(0, self.initialize, once=True)

    async def _collect_shared(self) -> tuple[list[dict], int]:
        """Share one in-flight store walk across page load and timer refreshes."""
        task = getattr(self, "_collect_task", None)
        if task is None or task.done():
            task = asyncio.create_task(nicegui_run.io_bound(self._collect))
            self._collect_task = task
        return await asyncio.shield(task)

    async def initialize(self) -> None:
        """Load the first board snapshot without blocking page construction."""
        self._render(*await self._collect_shared())

    # ------------------------------------------------------------------ #

    def _collect(self) -> tuple[list[dict], int]:
        """Return (matching jobs, count of listed-but-unreadable jobs).

        The unreadable count marks the scan incomplete: a failed state read
        is not a deleted job, and treating it as one once made the only
        active job vanish and paused the board's timer forever.

        Summaries are read through a per-file (mtime, size) cache: a finished
        job's summary never changes and the store keeps hundreds of them, so
        re-parsing the whole set every 1.5 s was pure disk work under the
        worker's writes (2026-11-13: the walk blocked the event loop).
        """
        jobs: list[dict] = []
        unreadable = 0
        harvest_dirs: list[str] = []
        store = self.job_manager.store
        try:
            job_ids = store.list_jobs()
        except OSError:
            return jobs, 1
        # Older/duck-typed stores and bare test doubles may not offer the
        # cached reader; fall back to the plain summary read then.
        cache = getattr(self, "_state_cache", None)
        cached_reader = (
            store.get_job_state_cached
            if hasattr(store, "get_job_state_cached")
            else None
        )
        for job_id in job_ids:
            # Cards never read logs, so do not pay for parsing them: on a 1.5 s
            # timer across every historical job this was the dominant cost.
            if cached_reader is not None and cache is not None:
                status = cached_reader(job_id, cache)
            else:
                status = self.job_manager.get_job_summary(job_id)
            if status is None:
                unreadable += 1
                continue
            record_type = status.get("type")
            # Harvest batch folders feed the history mark ("was this run
            # collected?"); one scandir per batch, never a second store walk.
            # No state filter: a harvest that ended FAILED still wrote a
            # folder (and report.md) for every run it reached, and that folder
            # is exactly what the mark points at.
            if record_type == HARVEST_JOB_TYPE:
                harvest_dirs.append(harvest_batch_dir(status))
            if record_type == self.job_type:
                jobs.append({"id": job_id, "status": status})
        # Deleted jobs must not keep a parse-cache entry alive forever.
        if cache is not None and cached_reader is not None:
            for dead in set(cache) - set(job_ids):
                cache.pop(dead, None)
        # Only a RUN's history card can be marked: harvest records are never
        # harvested themselves, so that board skips the directory scans.
        if self.job_type == "run":
            self._collected, self._harvest_problems = scan_harvest_dirs(harvest_dirs)
            self._batch_schedules = load_batch_schedules(
                getattr(store, "store_dir", None),
            )
            self._launch_schedules = load_launch_schedules(
                getattr(store, "store_dir", None),
            )
            signature = tuple(self._harvest_problems)
            if signature and signature != self._harvest_problem_signature:
                logger.warning("harvest mark incomplete: %s", "; ".join(signature))
            self._harvest_problem_signature = signature
        jobs.sort(key=lambda j: j["status"].get("updated_at", 0), reverse=True)
        return jobs, unreadable

    def _build_filters(self) -> None:
        # Secondary controls: collapsed until asked for. The metrics strip
        # below stays visible, and the header flags when a filter is active
        # so a narrowed board is never a silent surprise.
        self.filter_exp = state_expansion(
            f"board.{self.job_type}.filters",
            i18n.t("Search & filter"),
            icon=icons.SECTION_FILTER,
        ).classes("sop-fold sop-fold--dense")
        self._filter_caption = i18n.t("Search & filter")
        # Option VALUES stay the English sentinels the filter logic compares
        # against; only the shown labels go through the translation table.
        state_choices = [
            "All states",
            "Active queue",
            "RUNNING",
            "PENDING",
            "SUCCESS",
            "FAILED",
            "CANCELLED",
            "BLOCKED",
            "ABANDONED",
        ]
        with self.filter_exp:  # noqa: SIM117 - NiceGUI element nesting
            with ui.row().classes("w-full items-end gap-3 flex-wrap"):
                self.state_filter = ui.select(
                    {choice: i18n.t(choice) for choice in state_choices},
                    value="All states",
                    label=i18n.t("State"),
                    on_change=self.refresh,
                ).classes("w-40")
                self.workspace_filter = ui.select(
                    {"All workspaces": i18n.t("All workspaces")},
                    value="All workspaces",
                    label=i18n.t("Workspace"),
                    on_change=self.refresh,
                ).classes("w-48")
                self.search_input = (
                    ui.input(
                        i18n.t("Search"),
                        on_change=self.refresh,
                    )
                    .classes(
                        "mono w-64",
                    )
                    .props("debounce=350 clearable")
                )
                # Esc clears without moving the mouse; the debounce means one
                # scan per pause, not one per keystroke.
                self.search_input.on(
                    "keydown.esc",
                    lambda: self.search_input.set_value(""),
                )
                self.auto_refresh = ui.switch(i18n.t("Auto-refresh"), value=True)
        # One html element re-written per tick: five chip spans are cheaper to
        # update than five widgets, and the strip never moves.
        self.metrics_label = ui.html("").classes("sop-metrics")

    def _render_empty(self, *, any_jobs: bool) -> None:
        """One honest empty state, rebuilt only when its wording changes.

        An empty board used to print the filter bar, a five-chip metrics strip
        all reading 0 and the words "No matching tasks" — a lot of chrome
        saying nothing. A store with no jobs of this type gets a plain
        explanation instead, and the filter bar hides until there is
        something to filter.
        """
        signature = (any_jobs, self.job_type)
        if signature != self._empty_signature:
            self._empty_signature = signature
            self._empty_label.clear()
            with self._empty_label:
                if any_jobs:
                    theme.empty_state(
                        icons.EMPTY_NO_MATCH,
                        "No tasks match these filters",
                        "Widen the state filter, clear the workspace filter or "
                        "the search box — History keeps every task the store "
                        "still holds.",
                    )
                else:
                    theme.empty_state(
                        icons.EMPTY_NO_JOBS,
                        "No tasks yet",
                        "Launches appear here the moment they are queued: an "
                        "active card while the job runs, then a History card "
                        "with its report.",
                    )
        self._empty_label.set_visibility(True)
        self.metrics_label.set_content("")
        self.filter_exp.set_visibility(bool(any_jobs))

    def _apply_filters(self, jobs: list[dict]) -> list[dict]:
        state = self.state_filter.value
        workspace = self.workspace_filter.value
        query = (self.search_input.value or "").strip().lower()
        out = []
        for job in jobs:
            job_state = job["status"].get("state", "UNKNOWN")
            name = workspace_name(job)
            if state == "Active queue" and job_state not in ACTIVE_JOB_STATES:
                continue
            if state not in {"All states", "Active queue"} and job_state != state:
                continue
            if workspace != "All workspaces" and name != workspace:
                continue
            if query:
                cfg = job["status"].get("config") or {}
                haystack = " ".join(
                    str(v)
                    for v in (
                        job["id"],
                        name,
                        job_state,
                        cfg.get("engine", ""),
                        cfg.get("opencode_model", ""),
                        cfg.get("supervisor_model", ""),
                    )
                    if v
                ).lower()
                if query not in haystack:
                    continue
            out.append(job)
        return out

    # ------------------------------------------------------------------ #

    async def refresh(self) -> None:
        """Timer/filter refresh: collect job states on a worker thread.

        The collect reads one state JSON per stored job; run synchronously on
        the event loop (this timer fires on every open board page) it stalled
        the loop behind worker-thread disk/GIL pressure whenever jobs streamed
        heavily - the browser saw the websocket die: "UI loses connection".
        """
        self._render(*await self._collect_shared())

    def _render(self, jobs: list[dict], incomplete: int = 0) -> None:
        workspaces = sorted({workspace_name(j) for j in jobs} - {""})
        known = set(self.workspace_filter.options or {}) - {"All workspaces"}
        if set(workspaces) != known:
            # Dict form: the sentinel value stays "All workspaces" for the
            # filter comparison, the label follows the UI language.
            self.workspace_filter.options = {
                "All workspaces": i18n.t("All workspaces"),
                **{w: w for w in workspaces},
            }
            self.workspace_filter.update()

        # Keys must match the STORE's state vocabulary exactly - lowercase
        # keys here once made every count stay 0 and the metrics line read
        # "0 active / 0 success" forever. The vocabulary is imported, not
        # re-typed, so a new state cannot be counted in one place and missed
        # in another.
        counts = dict.fromkeys(
            ACTIVE_JOB_STATES | TERMINAL_JOB_STATES,
            0,
        )
        for job in jobs:
            state = str(job["status"].get("state", "")).upper()
            if state in counts:
                counts[state] += 1
        active = counts["RUNNING"] + counts["PENDING"]
        attention = sum(counts[s] for s in ATTENTION_JOB_STATES)

        def metric(value: int, label: str, tone: str = "", **fmt) -> str:
            # Tone is constant per position: it used to be applied only when
            # the value was non-zero, so "23 success" was green while
            # "0 blocked" was white and the strip could not be read by
            # position or by colour. A zero now dims the number instead.
            cls = "sop-metric" + (f" sop-metric--{tone}" if tone else "")
            if not value:
                cls += " sop-metric--zero"
            return f'<span class="{cls}"><b>{value}</b>{label}</span>'

        chips = [metric(len(jobs), i18n.t("task(s)"))]
        if active:
            chips.append(
                metric(
                    active,
                    i18n.tr(
                        "active · {run} run / {queued} queued",
                        run=counts["RUNNING"],
                        queued=counts["PENDING"],
                    ),
                    "live",
                ),
            )
        chips.append(metric(counts["SUCCESS"], i18n.t("success"), "ok"))
        # Blocked is rare and only meaningful when non-zero: keeping a
        # permanent "0 blocked" next to "need attention" read as a
        # contradiction.
        if counts["BLOCKED"]:
            chips.append(metric(counts["BLOCKED"], i18n.t("blocked"), "warn"))
        chips.append(metric(attention, i18n.t("need attention"), "bad"))
        self.metrics_label.set_content("".join(chips))

        pending_launches = self._pending_launches()
        self._render_scheduled(pending_launches)

        filters_active = (
            self.state_filter.value != "All states"
            or self.workspace_filter.value != "All workspaces"
            or bool((self.search_input.value or "").strip())
        )
        caption = (
            i18n.t("Search & filter · active")
            if filters_active
            else i18n.t(
                "Search & filter",
            )
        )
        if caption != self._filter_caption:
            self._filter_caption = caption
            self.filter_exp.set_text(caption)

        filtered = self._apply_filters(jobs)
        if not filtered:
            self._active_signature = None
            self._history_signature = None
            self.active_col.clear()
            self.history_grid.clear()
            self.history_exp.set_visibility(False)
            self._render_empty(any_jobs=bool(jobs))
            if pending_launches:
                if self.auto_refresh.value and not self.timer.active:
                    self.timer.active = True
            elif may_pause_autorefresh(self.auto_refresh.value, active, incomplete):
                self.timer.active = False
            return
        self._empty_label.set_visibility(False)
        self.filter_exp.set_visibility(True)

        if not self.auto_refresh.value:
            if self.timer.active:
                self.timer.active = False
        elif not self.timer.active:
            self.timer.active = True

        active_jobs = [
            j for j in filtered if j["status"].get("state") in ACTIVE_JOB_STATES
        ]
        history_jobs = [
            j for j in filtered if j["status"].get("state") not in ACTIVE_JOB_STATES
        ]
        self._render_active(active_jobs)
        self._render_history(
            history_jobs, auto_open=not active_jobs and not filters_active
        )

    # ------------------------------------------------------------------ #

    def _card_signature(self, job: dict) -> tuple:
        """What a card actually renders: identity, state, workspace, batch.

        Neither card type shows log content, so log churn must not be part of
        the signature - a streaming run would otherwise force a full rebuild
        of the board (History included) on every tick.
        """
        status = job["status"]
        batch_id = status.get("batch_id") or ""
        # Standalone runs carry their own cancel schedule, keyed by job id.
        schedule_key = batch_id or job["id"]
        schedule = self._batch_schedules.get(schedule_key)
        return (
            job["id"],
            status.get("state", ""),
            workspace_name(job),
            batch_id,
            status.get("replica_index"),
            # A harvest finishing changes a history card, so the mark is part
            # of what the card renders.
            self._collected.get(job["id"], ""),
            (schedule or {}).get("status", ""),
            (schedule or {}).get("cancel_at", 0),
            # The open editor is card content: toggling it must rebuild. The
            # draft map, not this flag, is what keeps typed text across the
            # rebuilds that member state changes force.
            schedule_key in getattr(self, "_open_editors", frozenset()),
        )

    def _launch_editors(self) -> set[str]:
        editors = getattr(self, "_open_launch_editors", None)
        if editors is None:
            editors = set()
            self._open_launch_editors = editors
        return editors

    def _launch_drafts(self) -> dict[str, str]:
        drafts = getattr(self, "_launch_editor_draft", None)
        if drafts is None:
            drafts = {}
            self._launch_editor_draft = drafts
        return drafts

    def _pending_launches(self) -> dict[str, dict]:
        """Pending scheduled starts shown above the Active Queue (run board)."""
        if getattr(self, "job_type", "run") != "run":
            return {}
        records = getattr(self, "_launch_schedules", None) or {}
        return {
            str(schedule_id): record
            for schedule_id, record in records.items()
            if isinstance(record, dict)
            and str(record.get("status") or "") in {"scheduled", "launching"}
        }

    def _render_scheduled(self, pending: dict[str, dict]) -> None:
        """Render the run board's pending scheduled starts.

        Kept in its own column (never in active_col): a pending launch has no
        job record yet, so it must not be part of the job-card signature or be
        cleared when the job list is empty.
        """
        col = getattr(self, "scheduled_col", None)
        if col is None:
            return

        def _sort_key(item: tuple[str, dict]) -> tuple[float, str]:
            schedule_id, record = item
            try:
                launch_at = float(record.get("launch_at") or 0)
            except (TypeError, ValueError):
                launch_at = 0.0
            return launch_at, schedule_id

        ordered = sorted(pending.items(), key=_sort_key)
        editors = self._launch_editors()
        signature = tuple(
            (
                schedule_id,
                str(record.get("status") or ""),
                record.get("workspace"),
                record.get("replicas"),
                record.get("launch_at"),
                record.get("cancel_at"),
                schedule_id in editors,
            )
            for schedule_id, record in ordered
        )
        if signature == getattr(self, "_scheduled_signature", None):
            return
        self._scheduled_signature = signature
        col.clear()
        if not pending:
            return
        with col:
            theme.section_head(
                "Scheduled starts",
                icon=icons.SCHEDULED_START,
                count=len(pending),
                hint="fires automatically from the worker",
            )
            with ui.element("div").classes("sop-cards sop-cards--jobs"):
                for schedule_id, record in ordered:
                    self._render_scheduled_card(schedule_id, record)

    def _render_scheduled_card(self, schedule_id: str, record: dict) -> None:
        status = str(record.get("status") or "")
        try:
            replicas = max(1, int(record.get("replicas") or 1))
        except (TypeError, ValueError):
            replicas = 1
        workspace = (
            Path(str(record.get("workspace") or "")).name
            or i18n.t("(no workspace)")
        )
        editing = (
            schedule_id in self._launch_editors()
            and status == "scheduled"
        )
        with ui.card().classes("sop-jobcard sop-jobcard--pending gap-2"):
            with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                ui.icon(icons.SCHEDULED_START).classes("sop-icon-accent")
                ui.label(workspace).classes(
                    "sop-jobcard__id truncate grow min-w-0",
                ).tooltip(str(record.get("workspace") or ""))
                chip = (
                    i18n.tr("{n} replica(s)", n=replicas)
                    if replicas > 1
                    else i18n.t("single task")
                )
                ui.html(f'<span class="chip chip--accent">{escape(chip)}</span>')
            with ui.row().classes("w-full items-center gap-1 flex-wrap"):
                if status == "scheduled":
                    theme.icon_button(
                        icons.SCHEDULED_START,
                        i18n.t("Edit scheduled start"),
                        on_click=lambda s=schedule_id: self._toggle_launch_editor(s),
                    ).classes("sop-iconbtn")
                if status == "launching":
                    ui.label(i18n.t("Launching task…")).classes(
                        "sop-jobcard__meta",
                    )
                else:
                    stamp = _fmt_launch_at(record) or "?"
                    ui.label(
                        i18n.tr("Scheduled start: {time}", time=stamp),
                    ).classes("sop-jobcard__meta mono")
                try:
                    cancel_at = float(record.get("cancel_at") or 0)
                except (TypeError, ValueError):
                    cancel_at = 0.0
                cancel_stamp = (
                    _fmt_cancel_at({"cancel_at": cancel_at})
                    if cancel_at > 0
                    else ""
                )
                if cancel_stamp:
                    ui.label(
                        i18n.tr("Scheduled cancel: {time}", time=cancel_stamp),
                    ).classes("sop-jobcard__meta mono")
            if editing:
                with ui.row().classes("w-full items-center gap-1 flex-nowrap"):
                    scheduled_value = _fmt_launch_at(
                        record, "%Y/%m/%d %H:%M",
                    )
                    draft = self._launch_drafts().get(schedule_id)
                    time_input = ui.input(
                        placeholder="yyyy/mm/dd hh:mm",
                        value=draft if draft is not None else scheduled_value,
                        on_change=lambda e, s=schedule_id: self._remember_launch_draft(s, e),
                    ).classes("w-40 mono").props("dense")
                    apply_button = ui.button(
                        i18n.t("Apply"),
                        on_click=lambda: self._apply_launch_inline(
                            time_input, apply_button, schedule_id,
                        ),
                    ).props("color=primary dense size=sm")
                    ui.button(
                        i18n.t("Remove"),
                        on_click=lambda s=schedule_id: self._remove_launch_inline(s),
                    ).props("flat dense color=red size=sm")
                    ui.space()
                    ui.button(
                        i18n.t("Close"),
                        on_click=lambda s=schedule_id: self._toggle_launch_editor(s),
                    ).props("flat dense size=sm")

    def _remember_launch_draft(self, schedule_id: str, event) -> None:
        self._launch_drafts()[schedule_id] = str(event.value or "")

    async def _toggle_launch_editor(self, schedule_id: str) -> None:
        editors = self._launch_editors()
        if schedule_id in editors:
            editors.discard(schedule_id)
        else:
            editors.add(schedule_id)
        self._launch_drafts().pop(schedule_id, None)
        await self.refresh()

    async def _apply_launch_inline(
        self,
        time_input,
        apply_button,
        schedule_id: str,
    ) -> None:
        """Validate the inline editor's time, then move the scheduled start."""
        from services.jobs.launch_schedule import (
            load_launch_schedules,
            update_scheduled_launch,
            validate_launch_at,
        )

        store_dir = self.job_manager.store.store_dir
        raw = str(time_input.value or "").strip()
        async with busy_buttons(apply_button):
            try:
                launch_at = validate_launch_at(raw)
            except ValueError:
                ui.notify(
                    i18n.tr("Invalid scheduled start time: {value}", value=raw),
                    type="negative",
                )
                return
            try:
                record = load_launch_schedules(store_dir).get(schedule_id) or {}
                status = str(record.get("status") or "")
                if status != "scheduled":
                    raise ValueError(
                        f"scheduled launch {schedule_id} is no longer pending "
                        f"({status or 'unknown'})",
                    )
                updated = update_scheduled_launch(store_dir, schedule_id, launch_at)
                ui.notify(
                    i18n.tr(
                        "Scheduled start moved to {time}",
                        time=_fmt_launch_at(updated),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - a dead Apply is worse
                ui.notify(
                    redact_text(f"{type(exc).__name__}: {exc}"),
                    type="negative",
                )
                return
        self._launch_editors().discard(schedule_id)
        self._launch_drafts().pop(schedule_id, None)
        await self.refresh()

    async def _remove_launch_inline(self, schedule_id: str) -> None:
        from services.jobs.launch_schedule import remove_scheduled_launch

        store_dir = self.job_manager.store.store_dir
        try:
            remove_scheduled_launch(store_dir, schedule_id)
        except Exception as exc:  # noqa: BLE001 - surface it, never a dead button
            ui.notify(redact_text(f"{type(exc).__name__}: {exc}"), type="negative")
            return
        self._launch_editors().discard(schedule_id)
        self._launch_drafts().pop(schedule_id, None)
        ui.notify(i18n.t("Scheduled start removed"))
        await self.refresh()

    def _render_active(self, active: list[dict]) -> None:
        signature = tuple(self._card_signature(j) for j in active)
        if signature == self._active_signature:
            return
        self._active_signature = signature
        self.active_col.clear()
        if not active:
            return
        with self.active_col:
            theme.section_head(
                "Active Queue",
                icon=icons.SECTION_QUEUE,
                count=len(active),
                hint="stops take effect between turns",
            )
            # Parallel-study replicas render as ONE group card per batch;
            # standalone jobs keep their individual cards. Auto-fill keeps the
            # whole board readable from 1100 px to 2500 px wide.
            by_batch: dict[str, list[dict]] = {}
            standalone: list[dict] = []
            for job in active:
                batch_id = job["status"].get("batch_id")
                if batch_id:
                    by_batch.setdefault(batch_id, []).append(job)
                else:
                    standalone.append(job)
            with ui.element("div").classes("sop-cards sop-cards--jobs"):
                for batch_id, members in sorted(by_batch.items()):
                    self._render_batch_card(batch_id, members)
                for job in standalone:
                    self._render_card(job)

    def _render_history(self, history: list[dict], *, auto_open: bool) -> None:
        """Fill the persistent History panel; never touch its open state.

        This expansion is created once in __init__ and only its contents and
        visibility change here. Its open state is owned by
        :mod:`services.webui.ui_state`: the operator's toggle wins forever,
        so a streaming job's 1.5 s refresh can no longer fold the panel.
        The idle default ("open when nothing is running") applies only until
        the operator toggles it once.

        Paged: only ``self._history_limit`` cards exist at a time. A store can
        hold hundreds of finished jobs, and building them all in one message
        was the "open History and the tab stalls" failure - the browser chokes
        on the burst and the websocket drops.
        """
        if not history:
            self._history_signature = None
            self._history_total = 0
            self.history_grid.clear()
            self.history_footer.set_visibility(False)
            self.history_exp.set_visibility(False)
            return
        if not self._history_auto_opened:
            self._history_auto_opened = True
            if auto_open and stored_expansion(self._history_key) is None:
                self.history_exp.value = True
        self._history_total = len(history)
        title = i18n.tr("History ({n})", n=len(history))
        if title != self._history_title:
            self._history_title = title
            self.history_exp.set_text(title)
        self.history_exp.set_visibility(True)

        shown = history[: self._history_limit]
        signature = tuple(self._card_signature(j) for j in shown)
        rendered = self._history_signature
        if signature == rendered:
            self._update_history_footer(shown=len(shown))
            return
        # Append when the new page merely EXTENDS what is on screen: rebuilding
        # the whole grid on "Show more" threw the operator back up the panel.
        appended = (
            rendered is not None
            and len(signature) > len(rendered)
            and signature[: len(rendered)] == rendered
        )
        if appended:
            new_cards = shown[len(rendered) :]
            with self.history_grid:
                for job in new_cards:
                    self._render_card(job)
        else:
            self.history_grid.clear()
            with self.history_grid:
                for job in shown:
                    self._render_card(job)
        self._history_signature = signature
        self._update_history_footer(shown=len(shown))

    def _update_history_footer(self, *, shown: int) -> None:
        total = self._history_total
        more = shown < total
        text = i18n.tr(
            "Showing {shown} of {total} finished task(s)",
            shown=shown,
            total=total,
        )
        if not more:
            text += i18n.t(" — all shown")
        if self._harvest_problems:
            text += i18n.tr(
                " · {n} harvest folder(s) unusable — collected marks may be "
                "incomplete",
                n=len(self._harvest_problems),
            )
        self.history_count_label.set_text(text)
        self.history_more_button.set_text(
            i18n.tr("Show {n} more", n=min(_HISTORY_PAGE, total - shown)),
        )
        self.history_more_button.set_visibility(more)
        self.history_footer.set_visibility(True)

    async def _show_more_history(self) -> None:
        """Grow History by one page, then render the new cards.

        The signature is deliberately NOT cleared: ``_render_history`` sees
        that the wider page merely extends what is already rendered and
        appends only the new cards, keeping the operator's scroll position.
        """
        self._history_limit += _HISTORY_PAGE
        await self.refresh()

    def _render_cancel_schedule(self, schedule_id: str, schedule: dict) -> None:
        """Status line + inline editor for one scheduled cancel.

        Shared by the batch card and a standalone running card; the record is
        keyed by ``batch_id`` or ``job_id`` alike.
        """
        schedule_status = str(schedule.get("status") or "")
        # A record the worker has already started cancelling has no time left
        # to edit; hide the editor even if the operator had it open.
        editing = (
            schedule_id in getattr(self, "_open_editors", frozenset())
            and schedule_status != "cancelling"
        )
        if schedule_status == "scheduled":
            with ui.row().classes("w-full items-center gap-1 flex-nowrap"):
                # The calendar icon IS the control: one click on it opens
                # (or closes) the inline editor.
                theme.icon_button(
                    icons.SCHEDULED_CANCEL,
                    i18n.t("Schedule cancel"),
                    on_click=lambda s=schedule_id: self._toggle_editor(s),
                ).classes("sop-iconbtn")
                stamp = _fmt_cancel_at(schedule) or "?"
                ui.label(
                    i18n.tr("Scheduled cancel: {time}", time=stamp),
                ).classes("sop-jobcard__meta mono").tooltip(
                    i18n.t(
                        "After cancellation harvesting runs automatically."
                    ),
                )
        elif schedule_status == "cancelling":
            with ui.row().classes("w-full items-center gap-1 flex-nowrap"):
                ui.icon(icons.SCHEDULED_CANCEL).classes("sop-icon-accent")
                ui.label(i18n.t("Cancelling…")).classes("sop-jobcard__meta")
        else:
            # No schedule yet: the same icon opens the editor to add one.
            theme.icon_button(
                icons.SCHEDULED_CANCEL,
                i18n.t("Schedule cancel"),
                on_click=lambda s=schedule_id: self._toggle_editor(s),
            ).classes("sop-iconbtn")
        if not editing:
            return
        with ui.row().classes("w-full items-center gap-1 flex-nowrap"):
            scheduled_value = (
                _fmt_cancel_at(schedule, "%Y/%m/%d %H:%M")
                if schedule_status == "scheduled"
                else ""
            )
            draft = getattr(self, "_editor_draft", {}).get(schedule_id)
            time_input = ui.input(
                placeholder="yyyy/mm/dd hh:mm",
                # The draft wins after a rebuild: a tick that changed a
                # member's state must not erase what was typed.
                value=draft if draft is not None else scheduled_value,
                on_change=lambda e, s=schedule_id: self._remember_draft(s, e),
            ).classes("w-40 mono").props("dense")
            apply_button = ui.button(
                i18n.t("Apply"),
                on_click=lambda: self._apply_inline(
                    time_input, apply_button, schedule_id,
                ),
            ).props("color=primary dense size=sm")
            if schedule_status == "scheduled":
                ui.button(
                    i18n.t("Remove"),
                    on_click=lambda s=schedule_id: self._remove_inline(s),
                ).props("flat dense color=red size=sm")
            ui.space()
            ui.button(
                i18n.t("Close"),
                on_click=lambda s=schedule_id: self._toggle_editor(s),
            ).props("flat dense size=sm")

    def _render_batch_card(self, batch_id: str, members: list[dict]) -> None:
        states = [m["status"].get("state", "?") for m in members]
        running = states.count("RUNNING")
        queued = states.count("PENDING")
        summary = (
            i18n.tr(
                "{running} running / {queued} queued", running=running, queued=queued
            )
            if queued
            else i18n.tr("{n} running", n=running)
        )
        with ui.card().classes("sop-jobcard sop-jobcard--running gap-2"):
            # Identity line and control line stay separate: one nowrap row
            # crushed the chip, summary and button into vertical text at the
            # grid's 300-345 px column width.
            with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                ui.icon(icons.BATCH).classes("sop-icon-accent")
                ui.label(i18n.tr("Study batch {id}", id=batch_id)).classes(
                    "sop-jobcard__id truncate grow min-w-0",
                ).tooltip(batch_id)
                ui.html(
                    f'<span class="chip chip--accent">'
                    f"{escape(i18n.tr('{n} replica(s)', n=len(members)))}</span>",
                )
            with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                ui.label(summary).classes("sop-jobcard__meta sop-jobcard__summary")
                ui.space()
                ui.button(
                    i18n.t("Cancel batch"),
                    on_click=lambda b=batch_id: self._cancel_batch(b),
                ).props("flat dense color=red")
            # Scheduled cancel lives entirely in this card: a status line with
            # an add/edit toggle, and one inline editor row that appears inside
            # the card (never a dialog - the 1.5 s board rebuild would own it).
            self._render_cancel_schedule(
                batch_id, self._batch_schedules.get(batch_id) or {},
            )
            with ui.row().classes("w-full gap-1 flex-wrap"):
                for member in sorted(
                    members,
                    key=lambda m: int(m["status"].get("replica_index") or 0),
                ):
                    state = member["status"].get("state", "?")
                    index = member["status"].get("replica_index", "?")
                    theme.outline_button(
                        f"r{index} · {state}",
                        on_click=lambda j=member["id"]: ui.navigate.to(
                            f"{self.base_path}/{j}",
                        ),
                    ).classes("text-xs")

    async def _cancel_batch(self, batch_id: str) -> None:
        cancelled = await nicegui_run.io_bound(self.job_manager.cancel_batch, batch_id)
        ui.notify(
            i18n.tr(
                "Cancelled {n} job(s) of batch {id}",
                n=len(cancelled),
                id=batch_id,
            ),
        )

    def _remember_draft(self, schedule_id: str, event) -> None:
        """Keep an open editor's text across a board rebuild."""
        self._editor_draft[schedule_id] = str(event.value or "")

    async def _toggle_editor(self, schedule_id: str) -> None:
        """Open/close a card's inline schedule editor.

        The open flag is part of the card signature, so this rebuilds the
        active column once. While the editor is open, ``_editor_draft`` keeps
        whatever was typed, so a tick that changes a member's state cannot
        swallow it.
        """
        if schedule_id in self._open_editors:
            self._open_editors.discard(schedule_id)
        else:
            self._open_editors.add(schedule_id)
        # A fresh open starts from the saved schedule, not a stale draft.
        self._editor_draft.pop(schedule_id, None)
        await self.refresh()

    def _is_single_run(self, schedule_id: str) -> bool:
        """True when *schedule_id* names a standalone run, not a batch id."""
        reader = getattr(self.job_manager.store, "get_job_state", None)
        if not callable(reader):
            return False
        try:
            state = reader(schedule_id)
        except ValueError:
            return False
        return isinstance(state, dict) and not state.get("batch_id")

    async def _apply_inline(
        self,
        time_input,
        apply_button,
        schedule_id: str,
    ) -> None:
        """Validate the inline editor's time, then add or move the schedule."""
        from services.jobs.batch_schedule import (
            schedule_batch_cancel,
            schedule_job_cancel,
            update_batch_cancel,
            validate_cancel_at,
        )

        store_dir = self.job_manager.store.store_dir
        raw = str(time_input.value or "").strip()
        async with busy_buttons(apply_button):
            try:
                cancel_at = validate_cancel_at(raw)
            except ValueError:
                ui.notify(
                    i18n.tr("Invalid scheduled cancel time: {value}", value=raw),
                    type="negative",
                )
                return
            try:
                # Read the record fresh: the board's snapshot can be 1.5 s old,
                # and the worker may have begun the cancel since it was taken.
                record = load_batch_schedules(store_dir).get(schedule_id) or {}
                status = str(record.get("status") or "")
                if status == "cancelling":
                    # Overwriting this record would discard the cancel already
                    # in flight and strand the automatic harvest behind it.
                    raise ValueError(
                        f"{schedule_id} is already cancelling; the schedule "
                        "cannot be changed",
                    )
                if status == "scheduled":
                    updated = update_batch_cancel(store_dir, schedule_id, cancel_at)
                    ui.notify(
                        i18n.tr(
                            "Scheduled cancel moved to {time}",
                            time=_fmt_cancel_at(updated),
                        ),
                    )
                else:
                    # The new schedule carries the Harvester page's snapshot
                    # (prompt/location/parallel), exactly as a launch does.
                    from services.webui.pages.harvest import harvest_config_template
                    from services.webui.state import app_state

                    create = (
                        schedule_job_cancel
                        if self._is_single_run(schedule_id)
                        else schedule_batch_cancel
                    )
                    create(
                        store_dir,
                        schedule_id,
                        cancel_at,
                        harvest_config_template(),
                        harvest_parallel=int(
                            app_state.get("harvest_parallel") or 1,
                        ),
                    )
                    ui.notify(
                        i18n.tr(
                            "Scheduled cancel set for {time}",
                            time=time.strftime(
                                "%Y-%m-%d %H:%M",
                                time.localtime(cancel_at),
                            ),
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - a dead Apply button is worse
                ui.notify(
                    redact_text(f"{type(exc).__name__}: {exc}"),
                    type="negative",
                )
                return
        self._open_editors.discard(schedule_id)
        self._editor_draft.pop(schedule_id, None)
        await self.refresh()

    async def _remove_inline(self, schedule_id: str) -> None:
        from services.jobs.batch_schedule import remove_batch_schedule

        store_dir = self.job_manager.store.store_dir
        try:
            remove_batch_schedule(store_dir, schedule_id)
        except Exception as exc:  # noqa: BLE001 - surface it, never a dead button
            ui.notify(redact_text(f"{type(exc).__name__}: {exc}"), type="negative")
            return
        self._open_editors.discard(schedule_id)
        self._editor_draft.pop(schedule_id, None)
        ui.notify(i18n.t("Scheduled cancel removed"))
        await self.refresh()

    def _render_card(self, job: dict) -> None:
        """Three lines: identity, workspace reveal, actions."""
        job_id = job["id"]
        status = job["status"]
        state = status.get("state", "UNKNOWN")
        workspace = workspace_path(job)

        with ui.card().classes(
            f"sop-jobcard sop-jobcard--{state.lower()} gap-1",
        ):
            # line 1: run id + status (stop stays with the state it changes)
            with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                ui.label(job_id).classes("sop-jobcard__id truncate grow")
                harvest_folder = self._collected.get(job_id)
                if harvest_folder:
                    # Collected already: a quiet glyph left of the state keeps
                    # the identity row's width intact; the tooltip names the
                    # folder it went to.
                    harvested_mark(harvest_folder, cls="sop-jobcard__harvest")
                ui.html(format_status_pill(state))
                if state == "RUNNING":
                    theme.icon_button(
                        icons.STOP,
                        "Stop this run",
                        on_click=lambda j=job_id: self._stop(j),
                        tone="alert",
                    )

            # line 2: workspace folder + one-click reveal in the file manager
            name = workspace_name(job) or i18n.t("(no workspace)")
            with ui.row().classes("w-full items-center gap-1 flex-nowrap"):
                workspace_glyph()
                ui.label(name).classes("sop-jobcard__meta truncate")
                if workspace and Path(workspace).is_dir():
                    open_folder_button(job_id)
                ui.space()
                stamp = _fmt_when(status)
                if stamp:
                    duration = _fmt_duration(status)
                    ui.label(
                        stamp + (f" · {duration}" if duration else ""),
                    ).classes("sop-jobcard__meta mono")

            # A standalone active run gets the same scheduled-cancel control
            # as a batch card (its schedule is keyed by the job id).
            if not status.get("batch_id") and state in ACTIVE_JOB_STATES:
                self._render_cancel_schedule(
                    job_id, self._batch_schedules.get(job_id) or {},
                )

            # line 3: detail + removal
            with ui.row().classes(
                "w-full items-center gap-2 sop-jobcard__actions",
            ):
                ui.button(
                    i18n.t("View"),
                    icon=icons.OPEN,
                    on_click=lambda j=job_id: ui.navigate.to(
                        f"{self.base_path}/{j}",
                        new_tab=True,
                    ),
                ).props("flat dense").tooltip(i18n.t("Open the live screen"))
                if state in TERMINAL_JOB_STATES:
                    ui.space()
                    # Destructive and irreversible (the summary and the report
                    # go with it), so it is red on hover - Stop and Cancel
                    # batch are the recoverable actions and stay red outright.
                    theme.icon_button(
                        icons.DELETE,
                        "Delete this job record",
                        on_click=lambda j=job_id: self._delete(j),
                        tone="danger",
                    )

    async def _stop(self, job_id: str) -> None:
        cancelled = await nicegui_run.io_bound(self.job_manager.cancel_job, job_id)
        if cancelled:
            ui.notify(i18n.tr("Stop requested: {id}", id=job_id))
        else:
            ui.notify(
                i18n.t("Stop failed: cancellation was not persisted"), type="negative"
            )

    async def _delete(self, job_id: str) -> None:
        await nicegui_run.io_bound(self.job_manager.store.delete_job, job_id)
        await self.refresh()

    # ------------------------------------------------------------------ #
