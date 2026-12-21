"""Bounded streaming helper for one-shot LLM text calls.

The UI's protocol-generation calls used to post a *non-streaming* chat
completion on an OpenAI client built with no timeout, so the SDK fell back
to its defaults (read=600s, max_retries=2). A long generation hit the read
timeout, and the SDK then retried the same over-long request two more times
— a 30-minute frozen UI from a single click (observed in
supervisor_app.err.log as io_bound workers stuck in 600s-spaced retry
loops).

Streaming fixes the retry loop, but the deeper issue is what makes
generation *long* in the first place: this model (DeepSeek-V4-Flash)
streams its entire chain-of-thought in a separate ``reasoning_content``
field, delivering ``content`` only after the reasoning finishes. A protocol
refine on a few KB of notes can legitimately produce tens of thousands of
reasoning characters over several minutes while ``content`` stays empty —
indistinguishable from a hung connection if you only look at ``content``.

So this helper: counts reasoning as activity (so a healthy thinking phase is
never declared stalled), reports both counters to the UI, accepts a
user-driven stop event, and keeps a generous wall-clock deadline as a last
resort.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx2

from supervisor.utils.text_utils import normalize_model_response

logger = logging.getLogger(__name__)

# Reasoning-first model families reject ``temperature``.
_TEMPERATURE_FREE_PREFIXES = ("o1", "o3")

# Per-chunk network timeouts. A stream of any length stays alive as long as
# *some* bytes arrive inside this window; a dropped connection fails here
# instead of blocking a UI thread-pool worker for ten minutes.
STREAM_TIMEOUT = httpx2.Timeout(connect=10.0, read=180.0, write=180.0, pool=180.0)

# One retry only: the original failure mode was the SDK compounding a
# slow-generation timeout into three consecutive 10-minute attempts.
STREAM_MAX_RETRIES = 1

# Wall-clock safety net. A protocol refine that is genuinely working streams
# reasoning continuously; the UI shows progress and offers Cancel, so this
# only fires when something really has gone wrong. Reasoning on a few KB of
# notes has been observed to run well past ten minutes.
STREAM_DEADLINE_SECONDS = 30 * 60

# How long the endpoint may go with no activity *at all* — no content and no
# reasoning — before it is declared stalled. Real thinking streams reasoning
# continuously, so this is a stall detector, not a patience limit.
STREAM_IDLE_SECONDS = 120

# Silence longer than this is worth re-reporting to the UI even without new
# activity, so a live stall shows a ticking "still waiting" line rather than a
# frozen counter. Well under STREAM_IDLE_SECONDS: the point is visible
# feedback long before the stall verdict.
_STALL_QUIET = 10.0

ProgressFn = Callable[[int, int, int], None]


class GenerationCancelled(Exception):
    """Raised when the user cancels an in-flight generation."""


def make_stream_client(
    api_key: str | None = None,
    base_url: str | None = None,
    *,
    timeout: httpx2.Timeout | None = None,
    max_retries: int | None = None,
):
    """Build an OpenAI client sized for streamed one-shot text calls."""
    from services.config.settings import sanitize_proxy_env

    sanitize_proxy_env()
    from openai import OpenAI

    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = api_key
    if base_url:
        kwargs["base_url"] = base_url
    kwargs["timeout"] = timeout or STREAM_TIMEOUT
    kwargs["max_retries"] = (
        STREAM_MAX_RETRIES if max_retries is None else max_retries
    )
    return OpenAI(**kwargs)


class StreamedLLMHelper:
    """Mixin for one-shot streamed text generators.

    The protocol wizards, the feasibility wizard and the meta-protocol builder
    all take the same ``(model, api_key, base_url)`` triple and hold the same
    streamed client. Without this they each re-declared the constructor; a
    timeout or retry change had to be applied in every copy.
    """

    def __init__(
        self,
        model: str = "",
        api_key: str | None = None,
        base_url: str | None = None,
    ):
        # Streamed + bounded: a long refine used to blow past the SDK's 600s
        # read timeout and then retry twice more, freezing the UI for half an
        # hour. See supervisor.utils.llm_stream.
        self._client = make_stream_client(api_key=api_key, base_url=base_url)
        self._model = model
        self._base_url = base_url or ""
        # Measured on first use (see thinking_probe): the cheapest effort this
        # endpoint actually honours. None = not measured yet.
        self._thinking_effort: str | None = None

    def thinking_body(self) -> dict | None:
        """``extra_body`` carrying the cheapest thinking level that works here.

        Auto-generation is transcription-grade work: it wants the lowest rung
        that still reasons, never the provider default (which can be minutes
        of chain-of-thought per draft, multiplied by every gate fix round).
        The rung is measured against the real endpoint because names differ
        per provider and a proxy may accept a name while clamping it to off.
        """
        from supervisor.utils.thinking_probe import (
            lowest_thinking_effort,
            thinking_body_for,
        )

        if self._thinking_effort is None:
            self._thinking_effort = lowest_thinking_effort(
                self._client, self._model, self._base_url,
            )
        return thinking_body_for(self._thinking_effort)

    def stream_with_thinking_fallback(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.3,
        field_name: str = "streamed model response",
        on_progress: ProgressFn | None = None,
        stop_event: Any = None,
        stream_fn: Callable[..., str] | None = None,
    ) -> str:
        """Stream with the measured effort body, retrying plain on rejection.

        Cancellation and timeouts propagate; only an endpoint that rejects the
        measured ``reasoning_effort`` gets one plain retry without it.
        """
        send = stream_fn or stream_chat_text
        body = self.thinking_body()
        kwargs = {
            "temperature": temperature,
            "field_name": field_name,
            "on_progress": on_progress,
            "stop_event": stop_event,
        }
        try:
            return send(
                self._client,
                self._model,
                messages,
                extra_body=body,
                **kwargs,
            )
        except (GenerationCancelled, TimeoutError):
            raise
        except Exception as exc:  # parameter rejection
            if body is None:
                raise
            logger.info(
                "%s: reasoning suppression rejected (%s); retrying without it",
                field_name,
                exc,
            )
            return send(self._client, self._model, messages, **kwargs)


def _delta_fields(delta: Any) -> tuple[str, str]:
    """Return ``(content, reasoning)`` text from a stream delta.

    ``reasoning_content`` is the field DeepSeek-style endpoints use for
    chain-of-thought; the OpenAI SDK exposes it as a plain attribute when the
    server sends it.
    """
    content = getattr(delta, "content", None) or ""
    reasoning = (
        getattr(delta, "reasoning_content", None)
        or getattr(delta, "reasoning", None)
        or ""
    )
    return content, reasoning


def stream_chat_text(
    client,
    model: str,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = 0.3,
    field_name: str = "streamed model response",
    deadline_seconds: float = STREAM_DEADLINE_SECONDS,
    idle_seconds: float = STREAM_IDLE_SECONDS,
    on_progress: ProgressFn | None = None,
    stop_event: Any = None,
    extra_body: dict | None = None,
) -> str:
    """Run one streamed chat completion and return the assembled text.

    ``on_progress(content_chars, reasoning_chars, chunks)`` is invoked about
    once a second so the UI can show a thinking model is making progress.
    ``stop_event`` (a ``threading.Event``) is checked on every chunk; setting
    it aborts the stream with :class:`GenerationCancelled`.
    """
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if extra_body:
        kwargs["extra_body"] = extra_body
    if temperature is not None and not model.startswith(_TEMPERATURE_FREE_PREFIXES):
        kwargs["temperature"] = temperature

    started = time.monotonic()
    last_activity = started
    last_progress = started
    content_chars = 0
    reasoning_chars = 0
    chunks = 0
    stream = client.chat.completions.create(**kwargs)

    # The deadline and idle guards used to live ONLY inside the loop body, so
    # they required a chunk to arrive before they could fire. An endpoint that
    # holds the connection open and sends SSE keep-alive comments (bytes DO
    # arrive, so httpx's read timeout never trips) while never emitting a
    # choice hung the call forever, with no log line at all - the "generation
    # silently sticks" symptom. The watchdog below owns those two limits on
    # its own clock and closes the stream to break the blocked iterator.
    activity = {"last": last_activity, "content": 0, "reasoning": 0, "chunks": 0}
    watchdog_stop = threading.Event()
    timed_out: list[str] = []
    close_lock = threading.Lock()

    def _close_stream() -> None:
        # Idempotent: the loop's finally block also closes it.
        with close_lock:
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug("closing the stream failed", exc_info=True)

    def _report(
        content: int, reasoning: int, chunk_count: int, *, force: bool = False,
    ) -> None:
        # ONE throttle shared by the loop: the watchdog has its own (unthrottled
        # but slower) cadence for the stall case.
        nonlocal last_progress
        now = time.monotonic()
        if on_progress is None or (not force and now - last_progress <= 1.0):
            return
        last_progress = now
        try:
            on_progress(content, reasoning, chunk_count)
        except Exception:
            logger.debug("progress callback failed", exc_info=True)

    def _watch() -> None:
        while not watchdog_stop.wait(0.5):
            now = time.monotonic()
            if now - started > deadline_seconds:
                timed_out.append(
                    f"Model response exceeded {deadline_seconds / 60:.0f} min "
                    f"({activity['reasoning']} reasoning chars, "
                    f"{activity['content']} answer chars, {activity['chunks']} "
                    "chunks); the endpoint appears stuck. Retry, or shorten the "
                    "input sections.",
                )
                _close_stream()
                return
            if now - activity["last"] > idle_seconds:
                timed_out.append(
                    f"No activity from the endpoint for {idle_seconds:.0f}s "
                    f"(neither reasoning nor answer; {activity['chunks']} empty "
                    "chunks received); it appears stalled. Retry, or shorten the "
                    "input sections.",
                )
                _close_stream()
                return
            # ONLY while actually stalled: a stream that is making progress is
            # already reported from the loop, and reporting from both places
            # tripled the UI update rate. A live stall is exactly when the
            # operator needs a ticking "still waiting" line instead of a dead
            # page, so this path bypasses the loop's 1 s throttle.
            if on_progress is not None and now - activity["last"] > _STALL_QUIET:
                try:
                    on_progress(
                        activity["content"], activity["reasoning"],
                        activity["chunks"],
                    )
                except Exception:
                    logger.debug("stall progress callback failed", exc_info=True)

    watcher = threading.Thread(
        target=_watch, name="llm-stream-watchdog", daemon=True,
    )
    watcher.start()
    parts: list[str] = []
    try:
        for chunk in stream:
            now = time.monotonic()
            if stop_event is not None and stop_event.is_set():
                raise GenerationCancelled("Generation cancelled by the user.")
            # Kept in the loop as well: a deadline that has ALREADY passed must
            # fail on the first chunk, not 0.5 s later when the watchdog ticks.
            if now - started > deadline_seconds:
                raise TimeoutError(
                    f"Model response exceeded {deadline_seconds / 60:.0f} min "
                    f"({reasoning_chars} reasoning chars, {content_chars} "
                    "answer chars); the endpoint appears stuck. Retry, or "
                    "shorten the input sections.",
                )
            chunks += 1
            choices = getattr(chunk, "choices", None) or []
            delta = getattr(choices[0], "delta", None) if choices else None
            content, reasoning = _delta_fields(delta)
            if content:
                parts.append(content)
                content_chars += len(content)
            if content or reasoning:
                # A thinking model streams reasoning continuously; only a
                # total silence counts as a stall.
                reasoning_chars += len(reasoning)
                last_activity = now
                activity["last"] = now
            activity["content"] = content_chars
            activity["reasoning"] = reasoning_chars
            activity["chunks"] = chunks
            _report(content_chars, reasoning_chars, chunks)
        _report(content_chars, reasoning_chars, chunks, force=True)
    except Exception as exc:
        # A stream closed by the watchdog surfaces here as whatever the SDK
        # raises on a closed response; the recorded reason is the real story.
        if timed_out:
            raise TimeoutError(timed_out[0]) from exc
        raise
    finally:
        watchdog_stop.set()
        _close_stream()
    if timed_out:
        # The stream ended cleanly right as the watchdog fired: report the
        # stall rather than returning a silently truncated answer.
        raise TimeoutError(timed_out[0])
    logger.debug(
        "stream_chat_text done: %d answer chars / %d reasoning chars in %.1fs (model=%s)",
        content_chars, reasoning_chars, time.monotonic() - started, model,
    )
    return normalize_model_response("".join(parts), field_name)
