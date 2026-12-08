"""Cross-page blocks: the small pieces more than one page draws.

Everything here needs app knowledge (a job id, a harvest folder), so it sits
above :mod:`services.webui.theme` (which owns CSS and pure primitives) and
below the pages. Each function exists because the same block had been written
two or three times, in slightly different shapes.

None of them opens a container: each page lays out its own row, because the
board card, the detail header and the failure panel put these pieces in
different places.
"""

from __future__ import annotations

from nicegui import ui

from services.webui import i18n, icons, theme


def open_folder_button(job_id: str, *, label: str = "") -> ui.button:
    """Reveal a job's workspace in the OS file manager.

    The POST target is resolved server-side from the job record, never from the
    request, so this cannot open an arbitrary path. Three copies of this
    ``fetch`` string existed; two of them were on the same screen.
    """
    button = theme.icon_button(
        icons.OPEN_FOLDER,
        label or "Open in the file manager",
        on_click=lambda: ui.run_javascript(
            f"fetch('/jobs/{job_id}/open-folder', {{method: 'POST'}})",
        ),
    )
    if label:
        button.props("outline")
    return button


def workspace_glyph() -> ui.icon:
    """The muted folder glyph that marks a workspace path."""
    return ui.icon(icons.WORKSPACE).classes("sop-icon-muted")


def harvested_mark(folder: str, *, cls: str) -> ui.icon:
    """The quiet "already collected" glyph, with the folder in its tooltip.

    The board card and the harvester's selection row drew this separately, with
    the same tooltip string and two near-identical CSS rules.
    """
    return ui.icon(icons.HARVESTED).classes(cls).tooltip(
        i18n.tr("Harvested into {folder}", folder=folder),
    )


__all__ = ["harvested_mark", "open_folder_button", "workspace_glyph"]
