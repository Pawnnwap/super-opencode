"""Shared subprocess event-stream driver for the opencode and codex runners.

Both engines stream one JSON event per stdout line. This module owns the
*mechanics* of consuming that stream safely; each engine supplies only its own
pure ``classify_line`` (see ``opencode_support.stream`` / ``codex_support.stream``).

Why a dedicated reader thread + queue instead of iterating ``proc.stdout``
directly: on a timeout we must kill the child, but ``proc.kill()`` does NOT
reliably deliver EOF to the read end of the pipe on Windows when the child has
spawned its own grandchildren (they inherit the write handle). A direct
``for line in proc.stdout`` then blocks forever. Reading in a daemon thread and
pulling from a ``queue.Queue`` with a deadline means the consumer never blocks
past the timeout; on timeout we kill the whole process tree and abandon the
(daemon) reader. Operator cancellation uses the same deadline: a cancel event
is checked every 0.5 s, so a detached descendant holding the pipe cannot keep
a cancelled job's worker slot occupied.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass

from supervisor.runners.opencode_support.stream import LineEvent, build_output
from supervisor.runners.process_utils import kill_process_tree

logger = logging.getLogger(__name__)

_STDOUT_DONE = object()  # sentinel: reader thread finished

# A single stdout line is parsed and regex-rewritten on the consumer's thread
# while every other job in the worker waits for the GIL. Legitimate events
# (prose, tool markers, reasoning) are orders of magnitude smaller than this;
# a bigger line is a runaway payload, so cut it before it enters the queue.
# Truncation breaks the JSON framing and the line surfaces as a raw event.
_MAX_LINE_CHARS = 8 * 1024 * 1024

# Engine output that yields nothing displayable (item.started, token deltas,
# session bookkeeping) still proves the engine is working. Surface it as a
# throttled heartbeat-level event so the job state advances; the job worker
# keeps that level out of the log.
_ACTIVITY_HEARTBEAT_SECONDS = 30.0


@dataclass
class StreamOutcome:
    """Aggregate result of consuming one engine's json event stream."""

    stdout: str  # compacted output (prose + tool markers, tool I/O dropped)
    stderr: str
    returncode: int
    timed_out: bool
    tokens_total: int  # real context tokens, 0 if unseen
    session_id: str | None = None  # captured session id, None if unseen
    looped: bool = False  # killed because the agent was stuck looping
    loop_reason: str = ""  # why, when looped
    prose: str = ""  # model text events only — no tool I/O, stderr, or errors
    aborted: bool = False  # killed because the provider was unreachable
    abort_reason: str = ""  # matched connection-error signature
    tool_count: int = 0  # tool items observed in this turn (≈ model requests - 1)
    cancelled: bool = False  # operator STOP; never retried or judged


def _drain_stderr(proc, sink: list[str]) -> None:
    """Read all of the child's stderr into *sink* (run in a worker thread).

    Draining stderr concurrently with stdout avoids the classic pipe-buffer
    deadlock. Only str payloads are appended so a mocked process (whose
    ``.read()`` returns a sentinel) never corrupts the join.
    """
    try:
        stream = proc.stderr
        if stream is None:
            return
        data = stream.read()
    except Exception:  # noqa: BLE001 - a broken pipe must not kill the turn
        return
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    if isinstance(data, str):
        sink.append(data)


def _read_stdout(stream, out_q: queue.Queue) -> None:
    """Push every stdout line onto *out_q*, then a sentinel (daemon thread)."""
    try:
        if stream is not None:
            for line in stream:
                if len(line) > _MAX_LINE_CHARS:
                    line = line[:_MAX_LINE_CHARS]
                out_q.put(line)
    except Exception:  # noqa: BLE001, S110 - EOF is the only signal we need
        pass
    finally:
        out_q.put(_STDOUT_DONE)


def _kill_process_tree(proc) -> None:
    """Kill *proc*'s contained tree (ownership gate inside the callee).

    The run id travels on the process object (stamped at spawn by
    ``process_common``), so this stays a one-argument call that cannot be
    tricked into signalling a process the run never started.
    """
    kill_process_tree(proc)


def consume_process_stream(
    proc,
    *,
    classify_line: Callable[[str | None], LineEvent | None],
    timeout: int,
    loop_detector=None,
    abort_on: Callable[[str], str | None] | None = None,
    cancel_event: threading.Event | None = None,
    on_kill: Callable[[], None] | None = None,
) -> Generator[dict, None, StreamOutcome]:
    """Stream *proc* stdout via *classify_line*, yield live tool markers.

    Text events accumulate as the real output; tool events are emitted live as
    ``{"level":"tool","msg":"[tool] …"}`` events (own log level so the UI can
    style them distinctly) AND collapsed to markers (verbose I/O dropped);
    codex reasoning items are emitted live as ``{"level":"agent_thought", ...}``
    events but never enter the turn output the judge reads; tokens/session/
    error events update the outcome. Returns a :class:`StreamOutcome`; never
    blocks past *timeout*.

    ``abort_on(line) -> reason`` kills the process tree as soon as a raw or
    error line matches a provider-down signature — but only while the turn
    has produced no model text and no tool activity, so a healthy run whose
    agent merely *mentions* connection errors is never aborted.

    ``on_kill`` runs after every engine tree-kill (loop, cancel, timeout,
    provider abort). Engines whose CLI is only a client of a background
    service use it to stop the server-side session: killing the client does
    not stop the work the session keeps doing.
    """

    def _kill_engine() -> None:
        _kill_process_tree(proc)
        if on_kill is not None:
            try:
                on_kill()
            except Exception:
                logger.warning("engine on_kill hook failed", exc_info=True)
    text_parts: list[str] = []
    prose_parts: list[str] = []
    markers: list[str] = []
    raw_parts: list[str] = []
    saw_json = False
    tokens_total = 0
    session_id: str | None = None

    def _accumulate(event: LineEvent | None) -> str | None:
        """Fold one classified event into the running state.

        Returns the tool marker to live-yield (caller decides whether to), or
        ``None``. Mutates the enclosing lists/flags.
        """
        nonlocal saw_json, tokens_total, session_id
        if event is None:
            return None
        kind = event.kind
        if kind == "text":
            if event.text:
                text_parts.append(event.text)
                # Model prose only — the "error" kind below also lands in
                # text_parts, but must not count as model output.
                prose_parts.append(event.text)
                saw_json = True
        elif kind == "tool":
            markers.append(event.marker)
            saw_json = True
            return event.marker
        elif kind == "thought":
            # Live-log context only: reasoning must not enter text_parts or
            # prose_parts, or the judge would receive the model's private
            # chain-of-thought as agent output.
            saw_json = True
        elif kind == "tokens":
            saw_json = True
            if event.tokens_total:
                tokens_total = event.tokens_total
        elif kind == "session":
            saw_json = True
            if event.session_id:
                session_id = event.session_id
        elif kind == "error":
            saw_json = True
            if event.text:
                text_parts.append(event.text)
        elif kind == "other":
            saw_json = True
        else:  # "raw" — non-JSON line
            raw_parts.append(event.raw)
        return None

    out_q: queue.Queue = queue.Queue()
    reader = threading.Thread(target=_read_stdout, args=(proc.stdout, out_q), daemon=True)
    stderr_sink: list[str] = []
    stderr_thread = threading.Thread(
        target=_drain_stderr,
        args=(proc, stderr_sink),
        daemon=True,
    )
    reader.start()
    stderr_thread.start()

    deadline = time.monotonic() + max(1, timeout)
    timed_out = False
    looped = False
    loop_reason = ""
    aborted = False
    abort_reason = ""
    cancelled = False
    succeeded = False  # any model text or tool activity happened
    lines_seen = 0
    last_activity_beat = time.monotonic()
    while True:
        # Operator STOP is checked on the same 0.5 s cadence as the queue
        # wait. This is the only exit that does not depend on EOF: a detached
        # descendant can inherit the child's stdout write handle and keep the
        # reader blocked long after the engine tree was killed.
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        try:
            item = out_q.get(timeout=min(remaining, 0.5))
        except queue.Empty:
            continue
        if item is _STDOUT_DONE:
            break
        lines_seen += 1
        yielded = False
        event = classify_line(item)
        if (
            abort_on is not None
            and not succeeded
            and event is not None
            and event.kind in ("raw", "error")
        ):
            reason = abort_on(event.raw or event.text or "")
            if reason:
                aborted = True
                abort_reason = reason
                logger.error(
                    "Provider unreachable (%s) before any model output — "
                    "aborting the turn fast", reason,
                )
                _kill_engine()
                break
        if event is not None and (
            (event.kind == "text" and event.text) or event.kind == "tool"
        ):
            succeeded = True
        if event is not None and event.kind == "thought" and event.text:
            # Reasoning proves the model is already producing output; it must
            # count as activity for the provider-unreachable fast-abort guard,
            # and it is surfaced live without entering the judge's output.
            succeeded = True
            yielded = True
            yield {"level": "agent_thought", "msg": event.text}
        if loop_detector is not None and event is not None and event.kind == "text" and event.text:
            loop_detector.record_text()
        marker = _accumulate(event)
        if marker is not None:
            # Own "tool" level so the log UI can style it; msg stays ASCII
            # (it is also logged to cp1252 stderr on Windows).
            yielded = True
            yield {"level": "tool", "msg": marker}
            if loop_detector is not None and event.count_for_loop:
                signal = loop_detector.record_tool(marker)
                if signal is not None:
                    looped = True
                    loop_reason = f"{signal.reason} ({signal.marker})"
                    _kill_engine()
                    break
                if event.made_progress:
                    # A successfully applied patch is forward progress even
                    # when its marker repeats (same file, new content): reset
                    # the stuck counters so legitimate edit streaks survive.
                    # A shell write proves less - its marker cannot show the
                    # bytes it appended - so it breaks the consecutive chain
                    # but must not also whitelist an unbounded silent streak.
                    loop_detector.record_text(
                        silent_budget=event.progress_kind != "shell_write"
                    )

        if not yielded and (
            time.monotonic() - last_activity_beat >= _ACTIVITY_HEARTBEAT_SECONDS
        ):
            # Engine output that yields nothing displayable (item.started,
            # token deltas, session bookkeeping) is still proof of life: a
            # long reasoning stretch must not read as a dead run. The job
            # worker turns this into a state heartbeat and keeps it out of
            # the log.
            last_activity_beat = time.monotonic()
            kind = event.kind if event is not None else "blank"
            yield {
                "level": "heartbeat",
                "msg": (
                    f"engine stream alive: {lines_seen} line(s) seen, "
                    f"last kind {kind}"
                ),
            }

    if cancelled:
        _kill_engine()
        # The direct child dies here; the daemon reader/stderr threads may
        # still be blocked on a pipe inherited by a detached descendant. They
        # must not delay the cancelled job, so no join and only a short reap.
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001, S110 - best-effort reap
            pass
    else:
        if timed_out or looped or aborted:
            if timed_out:
                _kill_engine()
            # Best-effort: fold any lines already buffered before the kill, so
            # a timeout/loop-kill still preserves partial output. No live
            # yields here.
            drain_deadline = time.monotonic() + 1.0
            while time.monotonic() < drain_deadline:
                try:
                    item = out_q.get(timeout=0.1)
                except queue.Empty:
                    break
                if item is _STDOUT_DONE:
                    break
                _accumulate(classify_line(item))

        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001, S110 - best-effort reap; kill already ran
            pass
        stderr_thread.join(timeout=5)

    returncode = proc.returncode
    if returncode is None:
        returncode = -1

    stdout_text = build_output(
        text_parts=text_parts,
        markers=markers,
        saw_json=saw_json,
        raw_parts=raw_parts,
    )
    return StreamOutcome(
        stdout=stdout_text,
        stderr="".join(stderr_sink),
        returncode=returncode,
        timed_out=timed_out,
        tokens_total=tokens_total,
        session_id=session_id,
        looped=looped,
        loop_reason=loop_reason,
        prose="\n".join(p for p in prose_parts if p.strip()),
        aborted=aborted,
        abort_reason=abort_reason,
        tool_count=len(markers),
        cancelled=cancelled,
    )
