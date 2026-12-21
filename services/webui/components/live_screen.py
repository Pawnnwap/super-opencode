"""Full-page live view of one job (replaces the Streamlit JobStatusScreen)."""

from __future__ import annotations

import time
from pathlib import Path

from nicegui import run as nicegui_run
from nicegui import ui

from services.jobs.job_states import ACTIVE_JOB_STATES
from services.webui import i18n, icons, theme
from services.webui.components.kit import open_folder_button, workspace_glyph
from services.webui.components.log_panel import LogPanel, TailStrip
from services.webui.components.progress_widgets import ProgressWidgets
from services.webui.layout import format_status_pill
from services.webui.log_format import safe_logs, workspace_name
from services.webui.state import app_state

# Consecutive unreadable status reads before the poller gives up (each tick
# is 2 s, so 5 ≈ 10 s of store unreachability). The stop is announced; a
# single failed read never stops anything (see tick).
_MAX_CONSECUTIVE_READ_FAILURES = 5

# States where the run stopped short of its target: the page owes the operator
# an explanation, not just a status pill.
_FAILURE_STATES = frozenset({"FAILED", "ABANDONED", "BLOCKED"})


class LiveJobScreen:
    """Renders one job full-page with a 2s self-refresh timer."""

    def __init__(
        self,
        job_manager,
        *,
        job_type: str,
        job_id: str,
        base_path: str,
    ):
        self.job_manager = job_manager
        self.job_type = job_type
        self.job_id = job_id
        self.base_path = base_path
        # Harvest jobs have no code/test/review pipeline to show.
        self.show_phase = job_type != "harvest"
        self.max_tokens = int(app_state.get("max_tokens") or 524288)
        self._read_failures = 0
        self._report_signature = None
        self._failure_signature = None
        self.failure_slot = None

    # ------------------------------------------------------------------ #

    async def render(self) -> None:
        # Capped tail. Events are headline-sized since the write-time
        # recorder landed, so 2000 covers a full run's stream; the true full
        # history stays on disk (max_logs=None) for the download button.
        status = self.job_manager.get_job_status(self.job_id, max_logs=2000)
        if not status:
            # Unreachable in practice: render_live_screen resolves the summary
            # and the job type first and renders the not-found state itself.
            theme.empty_state(
                icons.EMPTY_NOT_FOUND,
                i18n.tr("Job {id} not found.", id=self.job_id),
                "It may have been removed by retention. The board lists every "
                "task still in the store.",
                action_label="Back to board",
                action=lambda: ui.navigate.to(self.base_path),
            )
            return

        state = status["state"]
        self._render_header(status, state)
        await self._render_switcher(status, state)
        # Report slot sits ABOVE the live stream: once a job finishes, its
        # report is the primary content, not an appendix below the logs.
        # The failure slot comes first: when a run dies, "why" outranks
        # everything else on the page.
        self.failure_slot = ui.column().classes("w-full")
        self.report_slot = ui.column().classes("w-full")

        with ui.row().classes("w-full gap-4 flex-nowrap items-start"):
            with ui.column().classes("sop-pane"):
                with theme.panel("Progress", icon=icons.SECTION_PROGRESS):
                    self.progress = ProgressWidgets(
                        self.max_tokens,
                        show_phase=self.show_phase,
                    )
                with theme.panel(
                    "Latest",
                    icon=icons.SECTION_LATEST,
                    subtitle="newest events, one line each",
                ):
                    self.tail = TailStrip(keep=5)
                from services.webui.ui_state import state_expansion

                with state_expansion(
                    f"job.{self.job_type}.fulllog",
                    i18n.t("Full log"),
                    icon=icons.SECTION_FULL_LOG,
                ).classes("sop-fold"):
                    self.log_panel = LogPanel(
                        detail_fetcher=self._fetch_event_detail,
                        download_fetcher=self._fetch_full_logs,
                    )
            with ui.column().classes("sop-pane sop-pane--side"):
                self._render_details(status)

        self._update_widgets(status, state)

        if state in ACTIVE_JOB_STATES:
            self.timer = ui.timer(2.0, self.tick)
        else:
            self._render_failure(status)
            self._render_report(status)

    def _update_widgets(self, status: dict, state: str) -> None:
        """Push one status snapshot into the three live widgets."""
        logs = safe_logs(status)
        self.progress.update(logs, state, status.get("heartbeat_at"))
        self.tail.update(logs)
        self.log_panel.update(logs)

    # ------------------------------------------------------------------ #

    async def tick(self) -> None:
        # The 2 s poll reads the job's tail (up to 2000 events) off the event
        # loop: on the loop it stalled every open detail page behind disk and
        # JSON work whenever the job's codex stream burst.
        status = await nicegui_run.io_bound(
            self.job_manager.get_job_status,
            self.job_id,
            2000,
        )
        if status is None:
            # An unreadable status is NOT a terminal state. The store is
            # shared with the worker's writes, and one transient read error
            # (2026-11-02: "[Errno 13] Permission denied" during a concurrent
            # os.replace) used to fall through to ``or {}`` → state UNKNOWN →
            # "finished", permanently freezing this screen while the job kept
            # running. Keep the last rendered state and try again next tick.
            self._read_failures += 1
            if self._read_failures < _MAX_CONSECUTIVE_READ_FAILURES:
                return
            self.timer.active = False
            self.state_pill.set_content(format_status_pill("UNKNOWN"))
            ui.notify(
                i18n.tr(
                    "Job {id} state is unreadable ({n} consecutive failed "
                    "reads) — use Refresh",
                    id=self.job_id,
                    n=self._read_failures,
                ),
                type="warning",
            )
            return
        self._read_failures = 0
        state = status.get("state", "UNKNOWN")
        self._update_widgets(status, state)
        self.state_pill.set_content(format_status_pill(state))
        if state not in ACTIVE_JOB_STATES:
            self.timer.active = False
            self._render_failure(status)
            self._render_report(status)
            ui.notify(
                i18n.tr("Job {id} finished: {state}", id=self.job_id, state=state)
            )

    def _fetch_event_detail(self, ref: int) -> dict | None:
        return self.job_manager.get_event_detail(self.job_id, ref)

    def _fetch_full_logs(self) -> list[dict]:
        """Full log history for the download button (worker thread only)."""
        return self.job_manager.store.get_logs(self.job_id)

    # ------------------------------------------------------------------ #

    def _stop(self) -> None:
        if self.job_manager.cancel_job(self.job_id):
            ui.notify(i18n.tr("Stop requested: {id}", id=self.job_id))
        else:
            ui.notify(
                i18n.t("Stop failed: cancellation was not persisted"), type="negative"
            )

    def _render_header(self, status: dict, state: str) -> None:
        workspace = str((status.get("config") or {}).get("workspace") or "")
        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            with ui.column().classes("gap-1 min-w-0"):
                ui.label(
                    i18n.t("Run job")
                    if self.job_type != "harvest"
                    else i18n.t("Harvest job"),
                ).classes("sop-kicker")
                with ui.row().classes("items-center gap-3 flex-nowrap"):
                    ui.label(self.job_id).classes("sop-h1 sop-h1--id mono")
                    self.state_pill = ui.html(format_status_pill(state))
            ui.space()
            with ui.row().classes("items-center gap-2 flex-nowrap"):
                if state in ACTIVE_JOB_STATES:
                    ui.button(
                        i18n.t("Stop"),
                        on_click=lambda: self._stop(),
                    ).props("color=red")
                else:
                    theme.outline_button(
                        "Back to board",
                        on_click=lambda: ui.navigate.to(self.base_path),
                        dense=False,
                    )
                theme.icon_button(
                    icons.REFRESH,
                    "Reload this page",
                    on_click=lambda: ui.run_javascript("location.reload()"),
                )
        if workspace:
            with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
                workspace_glyph()
                ui.label(workspace).classes("mono text-xs sop-listrow__meta truncate")
                if Path(workspace).is_dir():
                    # Same reveal path as the board's card: the server resolves
                    # the folder from the job record, never from the request.
                    open_folder_button(self.job_id)

    async def _render_switcher(self, status: dict, state: str) -> None:
        # Summaries only (no logs) and read ONCE per job: this widget used to
        # call get_job_status in the scan, in fmt() and in the sort key, i.e.
        # full log-file parses O(N log N) times per refresh. It now reads the
        # shell's shared snapshot — on a worker thread, like the shell and the
        # board: a batch launch navigates straight here while its own copies
        # and record writes saturate the disk, and the walk used to run on the
        # event loop and freeze the page for the length of that queue.
        from services.webui.layout import _store_snapshot

        snapshot = await nicegui_run.io_bound(_store_snapshot, self.job_manager)
        siblings: dict[str, dict] = {}
        for job_id, sibling in snapshot.items():
            if sibling.get("type") != self.job_type:
                continue
            if sibling.get("state") in ACTIVE_JOB_STATES or job_id == self.job_id:
                siblings[job_id] = sibling
        if len(siblings) <= 1:
            return

        def fmt(job_id: str) -> str:
            s = siblings.get(job_id) or {}
            name = workspace_name(s)
            # Batch replicas swap the random job suffix for r1/r2/… so the
            # switcher reads as "the same study, instance 2 of 3".
            replica = (
                f" r{s.get('replica_index', '?')}/{s.get('replica_count', '?')}"
                if s.get("batch_id")
                else ""
            )
            return f"{job_id}{replica} [{s.get('state', '?')}{(' - ' + name) if name else ''}]"

        ordered = sorted(
            siblings,
            key=lambda j: (
                j != self.job_id,
                -float(siblings[j].get("updated_at") or 0),
            ),
        )
        with ui.row().classes("w-full items-center gap-2 flex-nowrap"):
            ui.icon(icons.SWITCH_JOB).classes("sop-icon-muted")
            ui.select(
                ordered,
                value=self.job_id if self.job_id in ordered else ordered[0],
                label=i18n.t("Switch task"),
                on_change=lambda e: ui.navigate.to(f"{self.base_path}/{e.value}"),
            ).classes("w-96 mono")

    def _render_details(self, status: dict) -> None:
        config = status.get("config", {})
        engine = config.get("engine") or "opencode"
        started = time.strftime(
            "%Y-%m-%d %H:%M:%S",
            time.localtime(float(status.get("updated_at") or 0)),
        )
        rows: list[tuple[str, str]] = [("Started", started)]
        if self.job_type == "harvest":
            rows += [
                ("Engine", engine),
                (
                    "Model",
                    config.get("opencode_model")
                    or app_state.get("harvest_model")
                    or i18n.t("(not set)"),
                ),
                (
                    "Runs",
                    i18n.tr("{n} selected", n=len(config.get("harvest_job_ids") or [])),
                ),
                (
                    "Folder",
                    config.get("harvest_dir") or config.get("workspace") or "?",
                ),
            ]
        else:
            rows += [
                ("Engine", engine),
                (
                    "Agent model",
                    config.get("opencode_model")
                    or app_state.get("opencode_model")
                    or i18n.t("(not set)"),
                ),
                (
                    "Judge model",
                    config.get("supervisor_model")
                    or app_state.get("supervisor_model")
                    or i18n.t("(not set)"),
                ),
                (
                    "Occam Razor",
                    i18n.t("on")
                    if config.get("enable_occam_razor", False)
                    else i18n.t("off"),
                ),
            ]

        # Only the label and the two sentinel values go through the table;
        # the data (model ids, paths, engine names) passes through untouched.
        with theme.panel("Details", icon=icons.SECTION_DETAILS):
            theme.kv_rows(rows)

        # No report block here on purpose: _render_report is the single
        # report surface - this column used to render the SAME report a
        # second time on every finished-job page.

    def _render_failure(self, status: dict) -> None:
        """Why the run stopped, in full, above the log.

        A failed job used to render only the (empty) report section, while
        "Latest" truncated each event to its first line — so the operator saw
        "❌ Unhandled exception:" with the actual cause nowhere on screen and
        had to hunt through 500 uncoloured log lines.
        """
        import json as _json

        from supervisor.utils.text_utils import sanitize_event_message

        state = status.get("state", "")
        if state not in _FAILURE_STATES:
            return

        logs = safe_logs(status)
        culprit = next(
            (
                event
                for event in reversed(logs)
                if (event.get("level") or "") in {"error", "blocked"}
            ),
            None,
        )
        body = sanitize_event_message(culprit.get("msg") or "") if culprit else ""
        failure_class = str(status.get("failure_class") or "")
        summary = str(status.get("failure_summary") or "")
        headline = f"[{failure_class}] {summary}" if failure_class else summary
        # The newest error event is very often the summary line itself, just
        # without the "[class]" prefix — printing both showed the operator the
        # same sentence twice. Keep the longer of the two, drop the other.
        if body.strip() and body.strip() in headline:
            body = ""
        elif headline.strip() and headline.strip() in body:
            headline = ""

        signature = (state, failure_class, summary, len(body))
        if self._failure_signature == signature:
            return
        self._failure_signature = signature

        slot = self.failure_slot
        if slot is None:
            return
        slot.clear()
        with (
            slot,
            theme.panel(
                i18n.tr("Failure · {state}", state=state),
                icon=icons.BAD,
                tone="warn",
                anchor="failure",
            ),
        ):
            if headline:
                theme.code_block(headline[:4000], max_height="120px", strong=True)
            if body:
                theme.code_block(body[:4000], max_height="320px")
            if not headline and not body:
                ui.label(
                    "No error event was recorded — open the full log below.",
                ).classes("sop-hint")
            if status.get("resume_available"):
                ui.label(
                    "A pending plan judge was checkpointed — launching "
                    "this workspace again resumes it without re-running "
                    "the agent turn.",
                ).classes("sop-hint")
            copy_text = headline or body
            with ui.row().classes("items-center gap-2 flex-wrap"):
                if copy_text:
                    theme.outline_button(
                        "Copy error",
                        icon=icons.COPY,
                        on_click=lambda b=copy_text: ui.run_javascript(
                            f"navigator.clipboard.writeText({_json.dumps(b)})",
                        ),
                    )
                # No "Open folder" here: the page header already carries the
                # reveal button for this job's workspace, and two controls
                # doing the same thing on one screen is what this page used
                # to look like.
                theme.outline_button(
                    "Launch again",
                    icon=icons.RETRY,
                    on_click=lambda: ui.navigate.to("/run"),
                )

    def _render_report(self, status: dict) -> None:
        report = status.get("report")
        if not report:
            return
        if self.job_type == "harvest":
            title = "Harvest Summary"
        else:
            title = "Report"
        # Idempotent: tick() calls this whenever the state is terminal, and a
        # blind clear+rebuild folded the report the operator had collapsed
        # (and reset its scroll) every 2 s while the poller wound down.
        if self._report_signature == (title, len(report)):
            return
        self._report_signature = (title, len(report))
        from services.webui.ui_state import state_expansion

        self.report_slot.clear()
        with self.report_slot:  # noqa: SIM117 - NiceGUI element nesting
            with state_expansion(
                f"job.{self.job_id}.report",
                i18n.t(title),
                default=True,
                icon=icons.SECTION_REPORT,
            ).classes("sop-fold"):
                with ui.row().classes("w-full items-center gap-2"):
                    ui.label(i18n.tr("{n} chars", n=f"{len(report):,}")).classes(
                        "sop-hint",
                    )
                    ui.space()
                    theme.outline_button(
                        "Download markdown",
                        icon=icons.DOWNLOAD,
                        on_click=lambda: ui.download(
                            report.encode("utf-8"),
                            f"{self.job_type}_report_{self.job_id}.md",
                        ),
                    )
                ui.markdown(report)
