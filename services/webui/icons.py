"""One icon vocabulary for the console.

The UI had accumulated two parallel glyph languages: 52 Material icon names and
17 emoji used as icons, with five different glyphs for "success", four for
"failure", five folder-family icons for unrelated concepts, and three places
where one icon meant three different things (``bolt`` was the Live Run page,
the Active Queue section and the Latest panel).

The rules this module enforces:

1. **One glyph per meaning, one meaning per glyph.** Names below describe what
   the glyph *means*, never what it looks like, so a page cannot quietly
   reintroduce "another green tick".
2. **No emoji in chrome.** Emoji render as "red circle" / "wrench" to a screen
   reader, drift off the baseline and cannot be coloured by CSS. Log content
   that arrives with an emoji from the runner is left alone; anything the UI
   itself draws uses a Material icon or a text marker.
3. **Icon-only controls go through** :func:`services.webui.theme.icon_button`,
   which always pairs the glyph with an accessible name and a tooltip.

Adding an icon: add it here with a semantic name, then use the constant. A
literal ``ui.icon("…")`` in a page is a bug.
"""

from __future__ import annotations

# ── Pages (one per nav entry) ────────────────────────────────────────────────
PAGE_WIZARD = "edit_note"
PAGE_RUN = "bolt"
PAGE_HARVEST = "inventory_2"

# ── Sections and panels ─────────────────────────────────────────────────────
SECTION_CONFIG = "key"
SECTION_CONNECTIVITY = "cable"
SECTION_ADVANCED = "tune"
SECTION_PROTOCOL = "description"
SECTION_PROTECT = "shield"
SECTION_START = "play_arrow"
SECTION_BOARD = "view_kanban"
SECTION_QUEUE = "pending_actions"
SECTION_PROGRESS = "timeline"
SECTION_LATEST = "schedule"
SECTION_DETAILS = "info"
SECTION_FULL_LOG = "receipt_long"
SECTION_REPORT = "summarize"
SECTION_HOW_NOW = "radar"
SECTION_SELECT_RUNS = "checklist"
SECTION_HARVEST_OUTPUT = "drive_file_move"
SECTION_GATES = "rule"
SECTION_STARTUP = "settings"
SECTION_HISTORY = "history"
SECTION_FILTER = "filter_list"

# ── Objects ─────────────────────────────────────────────────────────────────
BRAND = "terminal"
WORKSPACE = "folder"  # marks a workspace path
OPEN_FOLDER = "folder_open"  # the ACTION "reveal this folder"
BATCH = "folder_copy"  # a parallel study batch
SCHEDULED_CANCEL = "event"  # a batch cancel scheduled for a future time
SCHEDULED_START = "event_available"  # a task/batch start scheduled for a future time
HARVESTED = "archive"  # "this run was already collected"
LANGUAGE = "translate"
MENU = "menu"
LOCKED = "lock"  # "this action is not available yet"
SWITCH_JOB = "swap_horiz"
READ_ONLY = "visibility"

# ── States ──────────────────────────────────────────────────────────────────
# Notice tones and their glyphs are paired in theme.notice(); these are the
# same four, named for the places that need one directly.
OK = "check_circle"
WARN = "warning"
BAD = "error"
INFO = "info"
DONE = "check"  # a completed step / task in a list
TODO = "radio_button_unchecked"  # an outstanding setup step
RUNNING = "progress_activity"
UNKNOWN = "circle"

# The notice tones and their glyphs, so every strip and every inline status
# icon agrees on what "warn" looks like.
TONE_ICONS = {
    "info": INFO,
    "ok": OK,
    "warn": WARN,
    "bad": BAD,
}

# ── Actions ─────────────────────────────────────────────────────────────────
REFRESH = "refresh"  # re-read from the source — a model list, or this page
RETRY = "replay"  # do the whole thing again
OPEN = "open_in_new"  # leave this view for another one
COPY = "content_copy"
DOWNLOAD = "download"
FETCH_BODY = "find_in_page"  # pull one event's full text out of the sidecar
DELETE = "delete"  # destroy a record
REMOVE = "close"  # take one row out of a list
STOP = "stop"  # cancel work that is running
LAUNCH = "rocket_launch"  # also the hand-off section: one glyph, one meaning
NEXT = "arrow_right_alt"  # "the next step is →"

# ── Empty states ────────────────────────────────────────────────────────────
EMPTY_NO_JOBS = "inbox"
EMPTY_NO_MATCH = "filter_alt_off"
EMPTY_NO_WORKSPACE = "folder_off"
EMPTY_NOT_FOUND = "search_off"

# ── Log level markers ───────────────────────────────────────────────────────
# Text, not glyphs: they align in the monospace column, survive a colour-blind
# reader and are read out literally by a screen reader.
LOG_MARKERS = {
    "agent_thought": "[THINK] ",
    "tool": "[TOOL] ",
    "warn": "[WRN] ",
    "error": "[ERR] ",
    "success": "[OK] ",
    "blocked": "[BLOCKED] ",
}

# Block headers in the full log: same idea, one line above the body.
LOG_BLOCKS = {
    "opencode_prompt": "PROMPT → agent",
    "opencode_output": "OUTPUT ← agent",
    "agent_thought": "AGENT THOUGHT",
    "supervisor_response": "SUPERVISOR",
    "supervisor_read_files": "SUPERVISOR READ FILES",
}

__all__ = [name for name in dir() if name.isupper() or name in {"LOG_MARKERS", "LOG_BLOCKS"}]
