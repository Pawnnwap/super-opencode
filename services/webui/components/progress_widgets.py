"""Progress widgets: phase breadcrumb + token usage bar (in-place updates)."""

from __future__ import annotations

from nicegui import ui

from services.jobs import liveness
from services.webui import i18n
from services.webui.log_format import (
    latest_token_current,
    phase_breadcrumb,
    phase_state,
    regex_token_current,
)

# Token-usage severity, by fraction of the budget. The colour lives in a class
# rather than a coloured emoji: an emoji cannot be themed, is announced as
# "red circle" by a screen reader, and moves the baseline of the figure.
_TOKEN_TONES = ((0.9, "bad"), (0.7, "warn"))


class ProgressWidgets:
    """Breadcrumb + token bar that update element values (no rebuilds)."""

    def __init__(self, max_tokens: int, show_phase: bool = True):
        self.max_tokens = max_tokens
        # ui.html (not ui.label): the breadcrumb carries .phase-* markup that
        # a plain-text label would show literally. Harvest jobs have no
        # code/test/review pipeline, so they render without it.
        self.breadcrumb_label = None
        if show_phase:
            self.breadcrumb_label = ui.html("").classes("sop-meta")
        self._breadcrumb_html = ""
        with ui.row().classes("w-full items-center gap-3 flex-wrap"):
            self.status_label = ui.label("").classes("sop-value mono")
        with ui.row().classes("w-full items-center gap-2") as self.token_row:
            self.token_bar = ui.linear_progress(value=0, show_value=False).classes(
                "grow",
            )
            self.token_label = ui.label("").classes("sop-hint mono")
        self._tone = ""
        self._status_tone = ""
        # Nothing measured yet: an empty rail across the panel says nothing,
        # so the row appears with the first token figure.
        self.token_row.set_visibility(False)

    def update(
        self, logs: list[dict], state: str, heartbeat_at: float | None = None,
    ) -> None:
        logs = logs or []
        # The 2s poll rebuilds the DOM on every set_content, which restarts
        # the chip's CSS animations — push only genuine phase changes.
        if self.breadcrumb_label is not None:
            html = phase_breadcrumb(phase_state(logs, state)) if logs else ""
            if html != self._breadcrumb_html:
                self.breadcrumb_label.set_content(html)
                self._breadcrumb_html = html

        status_tone = ""
        if state == "RUNNING":
            # Liveness comes from the job state's heartbeat_at, not from
            # counting heartbeat EVENTS: the recorder drops those in the
            # default headline mode, so the old counter was permanently 0.
            # The staleness rule itself lives in services.jobs.liveness so the
            # how-now sweep and this line cannot drift apart.
            info = liveness.describe({"heartbeat_at": heartbeat_at})
            beat = ""
            if info["age"] != float("inf"):
                beat = i18n.tr(" · heartbeat {age}s ago", age=int(info["age"]))
            step_count = sum(
                1 for e in logs
                if isinstance(e, dict) and e.get("level") in ("step", "phase_transition")
            )
            text = (
                i18n.t("running")
                + beat
                + i18n.tr(" · {n} step(s)", n=step_count)
            )
            if info["stale"]:
                # Visible alarm only: nothing is ever killed on this signal.
                text += i18n.tr(
                    " · no activity for {min} min",
                    min=int(info["age"] // 60),
                )
                status_tone = "warn"
            self.status_label.set_text(text)
        else:
            self.status_label.set_text(
                i18n.tr("ended · {state}", state=(state or "unknown").lower()),
            )
        if status_tone != self._status_tone:
            if self._status_tone:
                self.status_label.classes(remove=f"sop-tone-{self._status_tone}")
            if status_tone:
                self.status_label.classes(add=f"sop-tone-{status_tone}")
            self._status_tone = status_tone

        current = latest_token_current(logs)
        fraction = None
        if current is not None and self.max_tokens > 0:
            fraction = current / self.max_tokens
        elif current is None:
            fallback = regex_token_current(logs)
            if fallback is not None:
                current, fraction = fallback

        if current is not None and fraction is not None:
            tone = next(
                (name for limit, name in _TOKEN_TONES if fraction > limit), "ok",
            )
            if tone != self._tone:
                self.token_label.classes(
                    remove=f"sop-tone-{self._tone}" if self._tone else None,
                    add=f"sop-tone-{tone}",
                )
                self._tone = tone
            self.token_row.set_visibility(True)
            self.token_bar.set_value(min(fraction, 1.0))
            self.token_label.set_text(
                i18n.tr(
                    "{current} / {maximum} tokens",
                    current=f"{current:,}", maximum=f"{self.max_tokens:,}",
                ),
            )
