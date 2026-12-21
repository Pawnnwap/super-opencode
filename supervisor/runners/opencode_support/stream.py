"""Parsing of opencode ``--format json`` event lines.

opencode's ``run --format json`` emits one JSON object per line. The shapes we
care about (verified against opencode 2.x output) are::

    {"type":"step_start", "part":{"type":"step-start", ...}}
    {"type":"text",       "part":{"type":"text","text":"...", ...}}
    {"type":"tool_use",   "part":{"type":"tool","tool":"bash",
                                  "state":{"status":"completed",
                                           "input":{...},"output":"...big..."}}}
    {"type":"step_finish","part":{"type":"step-finish",
                                  "tokens":{"total":16531, ...}, ...}}
                                  # opencode 2.2.x dropped "total":
                                  # tokens={"input":16030,"output":51,
                                  #         "reasoning":291,"cache":{...}} -
                                  # the context total is input+output+reasoning.

This module is deliberately pure (no I/O, no subprocess) so it can be unit
tested against captured event lines.  The supervisor consumes it to:

  * keep the model's prose (``text`` events) as the real turn output,
  * reduce each ``tool_use`` to a compact ``[tool] <intent>`` marker — the
    verbose tool input/output is dropped entirely, and the marker itself is
    kept only for live logging, NOT placed in the supervisor's context
    (intermediate tool use is "not so important" for judging). See
    ``build_output`` for the exact policy and the tool-only-turn fallback.
  * read REAL context-token counts off ``step_finish`` instead of estimating.

Anything unrecognised, or non-JSON output (e.g. a plain-text provider error),
falls back to raw text so behaviour degrades gracefully if opencode ever
changes its event schema.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from supervisor.runners.command_common import TOOL_DETAIL_LIMIT, compact_tool_detail

# Tool-input fields, most human-readable first, used to describe a tool call.
_TOOL_DETAIL_KEYS = (
    "description",
    "command",
    "query",
    "pattern",
    "url",
    "filePath",
    "file_path",
    "path",
)

# Call arguments that select WHICH slice of a resource a call reads. Two reads
# of the same file at different offsets are a sequential scan, not a repeat;
# leaving them out of the marker made seven chunked reads of ab_workflow.py
# look like one identical call and killed the run as a "tool loop"
# (2026-12-21 study batch). Appended to the marker so the loop detector can
# tell the chunks apart.
_TOOL_PAGING_KEYS = ("offset", "limit")

# Call arguments whose exact text IS the call's identity (file contents, patch
# bodies). They can be huge, so only a short digest is appended.
_TOOL_CONTENT_KEYS = ("content", "oldString", "newString", "old_string", "new_string")

# Secondary string arguments appended when they are not already the primary
# detail: a command hidden behind a description, or the path a grep/glob
# pattern searches (same pattern over a different tree = a different call).
_TOOL_SECONDARY_KEYS = ("command", "path")

_TOOL_DIGEST_CHARS = 8

# A remaining argument longer than this is represented by its digest instead
# of its text: identity stays exact without letting an unknown payload fill
# the whole marker.
_GENERIC_ARG_TEXT_CAP = 120


def _arg_digest(value: str) -> str:
    """Short stable digest of one content-bearing call argument."""
    return hashlib.sha1(value.encode("utf-8", "replace")).hexdigest()[
        :_TOOL_DIGEST_CHARS
    ]


def _arg_text(value) -> str:
    """Stable compact text for a scalar/structured tool argument."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return str(value)
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return str(value).strip()


@dataclass
class LineEvent:
    """Normalised result of classifying a single json event line.

    Shared by the opencode and codex parsers. opencode never populates
    ``session_id`` (it captures sessions out-of-band); codex sets it from the
    ``thread.started`` event and uses the ``"session"`` / ``"error"`` kinds.
    """

    kind: str  # "text" | "thought" | "tool" | "tokens" | "session" | "error" | "other" | "raw"
    text: str = ""  # populated for kind in ("text", "thought", "error")
    marker: str = ""  # populated for kind == "tool"
    tokens_total: int = 0  # populated for kind == "tokens"
    raw: str = ""  # populated for kind == "raw" (non-JSON fallback)
    session_id: str = ""  # populated for kind == "session"
    # False for engine bookkeeping surfaced as a tool marker (e.g. codex
    # session-level error items): logged live but never fed to the loop
    # detector — the agent did not make a tool call.
    count_for_loop: bool = True
    # True when the tool call demonstrably changed the world (a patch that
    # applied successfully). The loop detector treats it as progress, like
    # prose: the wire carries no patch content, so consecutive edits of one
    # file are indistinguishable markers even when every patch differs.
    made_progress: bool = False
    # Which kind of world-changing call made_progress reports: "patch" (an
    # applied file_change) or "shell_write" (a shell command that wrote a
    # file). The driver keeps the silent-streak budget running for shell
    # writes, because their marker cannot show what they appended.
    progress_kind: str = ""


def parse_event_line(line: str | None) -> tuple[str | None, dict | None]:
    """Split one engine stream line into ``(line, event)``.

    ``(None, None)`` for a blank line; ``(line, None)`` for a non-JSON or
    non-object payload (the caller surfaces it as raw text). Shared so both
    engines treat malformed lines identically.
    """
    if line is None:
        return None, None
    line = line.strip()
    if not line:
        return None, None
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, TypeError, ValueError):
        return line, None
    if not isinstance(event, dict):
        return line, None
    return line, event


def tool_marker_from(tool, inp) -> str:
    """Compact ``[tool] <intent>`` marker from a tool name + input payload.

    Shared by the opencode parser (``tool_use`` part) and the pi parser
    (``toolCall`` block): the loop detector keys on the marker, so the call's
    IDENTITY must be preserved — repeated calls on different arguments
    (different read offsets, different commands, different edit contents)
    must yield different markers, while identical repeats still collapse.

    The primary detail stays the human-readable one (first key from
    ``_TOOL_DETAIL_KEYS``); every other argument is appended as a compact
    qualifier, in priority order: known secondary keys (``offset=225
    limit=200``, a command behind a description, the searched path, a content
    digest), then any remaining argument sorted by key. Generic tail coverage
    matters because a hard-coded key list silently collapses distinct calls
    again whenever a tool adds or renames a paging/range argument.
    """
    if not isinstance(tool, str) or not tool.strip():
        tool = "tool"

    parts: list[str] = []
    if isinstance(inp, dict):
        used: set[str] = set()
        primary_key = ""
        for key in _TOOL_DETAIL_KEYS:
            val = inp.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
                primary_key = key
                used.add(key)
                break
        pathish = primary_key in ("path", "filePath", "file_path")
        for key in _TOOL_SECONDARY_KEYS:
            if key in used or key == primary_key or (key == "path" and pathish):
                continue
            val = inp.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(f"{key}={val.strip()}")
                used.add(key)
        for key in _TOOL_PAGING_KEYS:
            if key in used:
                continue
            val = inp.get(key)
            if val is None or isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                parts.append(f"{key}={val}")
                used.add(key)
            elif isinstance(val, str) and val.strip():
                parts.append(f"{key}={val.strip()}")
                used.add(key)
        for key in _TOOL_CONTENT_KEYS:
            if key in used:
                continue
            val = inp.get(key)
            if isinstance(val, str) and val:
                parts.append(f"{key}#{_arg_digest(val)}")
                used.add(key)
        for key in sorted(inp):
            if key in used or key == primary_key:
                continue
            val = inp.get(key)
            text = _arg_text(val) if val is not None else ""
            if not text:
                continue
            if len(text) > _GENERIC_ARG_TEXT_CAP:
                parts.append(f"{key}#{_arg_digest(text)}")
            else:
                parts.append(f"{key}={text}")

    if parts:
        identity = compact_tool_detail(" ".join(parts), TOOL_DETAIL_LIMIT)
        return f"[{tool}] {identity}"
    return f"[{tool}]"


def _tool_marker(part: dict) -> str:
    """Build a compact ``[tool] <intent>`` marker from a tool_use part."""
    tool = part.get("tool") or "tool"
    state = part.get("state")
    inp = state.get("input") if isinstance(state, dict) else None
    return tool_marker_from(tool, inp)


def _error_message(event: dict) -> str:
    """Pull the human-readable message off an opencode ``error`` event.

    Verified live on v2.2.7 for an unavailable model::

        {"type":"error","sessionID":"ses_…",
         "error":{"type":"provider.no-route","message":"Model unavailable: X"}}

    Falls back through the shapes older/other builds use, and returns "" when
    the event carries no text at all (the caller then surfaces a generic note
    rather than nothing).
    """
    for key in ("message", "error"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            inner = val.get("message")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
            inner = val.get("type")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    props = event.get("properties")
    if isinstance(props, dict):
        inner = props.get("message")
        if isinstance(inner, str) and inner.strip():
            return inner.strip()
    return ""


def classify_line(line: str | None) -> LineEvent | None:
    """Classify one opencode json event line.

    Returns ``None`` for blank lines.  Non-JSON / unexpected shapes return a
    ``raw`` event so the caller can still surface the text.
    """
    line, event = parse_event_line(line)
    if line is None:
        return None
    if event is None:
        return LineEvent(kind="raw", raw=line)

    etype = event.get("type", "")
    part = event.get("part")
    if not isinstance(part, dict):
        part = {}

    if etype == "text":
        txt = part.get("text", "")
        return LineEvent(kind="text", text=txt if isinstance(txt, str) else "")

    if etype == "tool_use":
        return LineEvent(kind="tool", marker=_tool_marker(part))

    # opencode reports a turn that never reached the model (unavailable model,
    # auth failure, provider route missing) as one `error` event and exits 1.
    # It MUST NOT fall through to "other": a JSON-parseable line never reaches
    # the raw fallback, so swallowing it left the supervisor with a bare
    # `[exit 1]` and zero evidence on every turn — the judge then closed the
    # run BLOCKED for "no evidence" (run_70c94806). `kind="error"` puts the
    # text in the turn output while `prose` stays model-text-only, so this is
    # never mistaken for "the agent answered".
    if etype == "error":
        return LineEvent(kind="error", text=_error_message(event))

    if etype in ("step_finish", "step-finish"):
        tokens = part.get("tokens")
        if not isinstance(tokens, dict):
            return LineEvent(kind="tokens", tokens_total=0)
        total = tokens.get("total")
        if not (isinstance(total, (int, float)) and total > 0):
            # opencode 2.2.x dropped the "total" field (verified live on
            # v2.2.7): the per-request context size is the prompt tokens plus
            # this step's output and reasoning. Without this the supervisor's
            # context tracking would read 0 for every step on 2.x.
            total = sum(
                tokens.get(key) or 0
                for key in ("input", "output", "reasoning")
                if isinstance(tokens.get(key), (int, float))
            )
        n = int(total) if isinstance(total, (int, float)) and total > 0 else 0
        return LineEvent(kind="tokens", tokens_total=n)

    # step_start and any other recognised-but-uninteresting event.
    return LineEvent(kind="other")


def build_output(
    *,
    text_parts: list[str],
    markers: list[str],
    saw_json: bool,
    raw_parts: list[str],
    include_markers: bool = False,
) -> str:
    """Compose the compacted turn output fed back to the supervisor.

    Intermediate tool-use markers are *not* in the supervisor's context by
    default: only the model's prose is returned. The markers are still emitted
    as live events for logging/UI, so nothing is lost operationally — they just
    don't clutter the judge's context.

    The marker trail is used as a fallback only when the turn produced no prose
    at all, so a tool-only turn still surfaces *something* instead of empty
    output (which the loop would treat as a no-op failure). Pass
    ``include_markers=True`` to prepend the trail in-band (e.g. for tooling
    that wants the breadcrumb).

    When no json events were seen, fall back to the raw lines (covers
    plain-text errors or a future schema change).
    """
    if saw_json:
        prose = "".join(text_parts).strip()
        if prose:
            if include_markers and markers:
                return (" ".join(markers) + "\n\n" + prose).strip()
            return prose
        # No prose this turn — fall back to the marker trail so a tool-only
        # turn is not surfaced as empty output.
        if markers:
            return " ".join(markers).strip()
        return ""
    return "\n".join(raw_parts).strip()
