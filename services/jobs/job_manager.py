import logging
import os
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from services.jobs.event_recorder import EventRecorder
from services.jobs.file_lock import FileLock
from services.jobs.harvest_loop import HarvestLoop
from services.jobs.job_states import (
    ACTIVE_JOB_STATES,
    JOB_STORE_DIR,
    TERMINAL_JOB_STATES,
)
from services.jobs.state_store import JobStateStore, validate_job_id
from supervisor.core.failure_class import (
    classify_failure,
    classify_failure_text,
    failure_summary,
    is_retryable,
    summarize_failure_text,
)
from supervisor.core.loop import SupervisorLoop
from supervisor.runners.command_common import PARALLEL_RUNS_ENV
from supervisor.security.secrets import decrypt_secrets
from supervisor.utils.config import SupervisorConfig
from supervisor.utils.text_utils import sanitize_event_message

logger = logging.getLogger(__name__)

# Missing-engine preflight. A PENDING record must stay queued when the CLI it
# needs is not installed: on 2026-11-06 an interrupted npm upgrade removed
# codex's bin shims, and the worker claimed seven queued replicas that all
# died in under a second with "codex not found", burning them as FAILED.
_CODEX_PROBE_TTL_SECONDS = 30.0
_codex_probe: dict[str, Any] = {"at": 0.0, "path": "", "error": ""}

# Throttle of the RUNNING heartbeat written while the loop's event stream
# flows. It stays event-driven on purpose: a heartbeat that advances proves
# the supervisor observed engine output, so a frozen one means "no engine
# output at all", not merely "nothing worth logging".
_HEARTBEAT_INTERVAL_SECONDS = 5.0

# Per-store (mtime, size) parse cache for the enqueue collision scan, keyed
# weakly so test doubles recreated per test never see a previous store's rows.
_scan_cache: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_codex_blocked_logged: set[str] = set()


def codex_engine_ready(explicit: str = "") -> tuple[bool, str]:
    """Whether a codex job can start at all (probe cached for the poll loop)."""
    now = time.time()
    if not explicit and now - _codex_probe["at"] < _CODEX_PROBE_TTL_SECONDS:
        return bool(_codex_probe["path"]), str(_codex_probe["error"])
    try:
        from supervisor.runners.codex_support.locator import find_codex

        path, error = find_codex(explicit), ""
    except FileNotFoundError as exc:
        path, error = "", str(exc)
    if not explicit:
        _codex_probe.update(at=now, path=path, error=error)
    return bool(path), error


# Level -> terminal state. The newest one in the log wins: a run that emitted
# success long ago and then aborted must not be recorded SUCCESS off that old
# event (the previous `any(...)` scan did exactly that over 28h job logs).
_TERMINAL_EVENT_STATES = {"success": "SUCCESS", "blocked": "BLOCKED"}


def final_state_from_logs(logs: list[dict[str, Any]]) -> str:
    """Map a job's event log to its terminal state (last terminal event wins)."""
    for index in range(len(logs) - 1, -1, -1):
        state = _TERMINAL_EVENT_STATES.get(str(logs[index].get("level")))
        if not state:
            continue
        # An error newer than the closing marker means the run broke on its way
        # out (cleanup, occam pass, worker) - the marker cannot vouch for it.
        if any(str(e.get("level")) == "error" for e in logs[index + 1 :]):
            return "FAILED"
        return state
    return "FAILED"


def claim_order(state: dict[str, Any], job_id: str) -> tuple[float, str, int, str]:
    """FIFO key for PENDING claims (``list_jobs`` order is filesystem order).

    ``created_at`` is written by both enqueue paths; records from before that
    field fall back to the enqueue heartbeat. Batch replicas share a creation
    time, so ``replica_index`` keeps them in their intended order.
    """
    created = (
        state.get("created_at")
        or state.get("heartbeat_at")
        or state.get("updated_at")
        or 0.0
    )
    try:
        created = float(created)
    except (TypeError, ValueError):
        created = 0.0
    try:
        replica = int(state.get("replica_index") or 0)
    except (TypeError, ValueError):
        replica = 0
    return (created, str(state.get("batch_id") or ""), replica, job_id)


def pending_record(
    job_type: str,
    config: SupervisorConfig,
    meta: dict[str, Any] | None,
    now: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The PENDING store record shared by both enqueue paths, plus its meta.

    ``meta`` gains the created_at claim-order key, which is also carried into
    the RUNNING write; returning it keeps the two callers from drifting.
    """
    meta = dict(meta or {})
    meta.setdefault("created_at", now)
    return {
        "type": job_type,
        "state": "PENDING",
        "progress": 0.0,
        "heartbeat_at": now,
        "config": config.to_state_dict(),
        "report": "",
        **meta,
    }, meta


def _resume_available(config) -> bool:
    """A persisted plan judge means a replay can skip the agent turn."""
    try:
        return (Path(config.workspace) / ".opencode" / "judge_pending.json").is_file()
    except (AttributeError, OSError):
        return False


def assert_workspace_free(store: JobStateStore, workspace: Path) -> None:
    """Raise when an active job already owns *workspace*.

    Blocks on any non-terminal state: a PENDING peer sharing the workspace
    would race the run for ``.opencode/sessions``. The caller holds its
    manager's lock so the scan and the following PENDING write are atomic
    (two concurrent enqueues for one workspace must not both pass).

    The scan reuses a per-store parse cache when the store offers one
    (the board and shell use the same (mtime, size) trick in layout.py):
    only files whose stat changed are re-read, so a repeat enqueue stats
    its way past the history instead of parsing all of it on the caller's
    thread.
    """
    try:
        cache = _scan_cache.setdefault(store, {})
    except TypeError:  # not weak-referenceable: scan uncached
        cache = None
    job_ids = store.list_jobs()
    for job_id in job_ids:
        if cache is not None and hasattr(store, "get_job_state_cached"):
            state = store.get_job_state_cached(job_id, cache)
        else:
            state = store.get_job_state(job_id)
        if state and state.get("state") in ACTIVE_JOB_STATES:
            existing = Path(state.get("config", {}).get("workspace", "")).resolve()
            if existing == workspace:
                raise ValueError(
                    f"Another task is already active in this workspace: {workspace}",
                )
    if cache is not None:
        for dead in set(cache) - set(job_ids):
            cache.pop(dead, None)


class JobManager:
    """Manages long-running supervisor jobs."""

    TERMINAL_STATES = TERMINAL_JOB_STATES

    def __init__(
        self,
        store_dir: str = JOB_STORE_DIR,
        max_parallel_jobs: int = 4,
        max_stored_jobs: int = 50,
    ):
        self.store = JobStateStore(store_dir)
        self._active_jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        # Concurrency cap: at most ``max_parallel_jobs`` workers hold a slot
        # (RUNNING); extra workers park in PENDING until one frees. A
        # condition + counter instead of a Semaphore so the cap is adjustable
        # while jobs are queued, and so waiting workers can notice
        # cancellation instead of blocking on acquire().
        self._cond = threading.Condition(self._lock)
        self._max_parallel = max(1, int(max_parallel_jobs))
        self._running_count = 0
        # Retention cap for TERMINAL jobs: beyond this many, the oldest
        # jobs' log payloads (.logs/.full) are pruned on enqueue; their
        # state json summaries stay for the board history.
        self._max_stored = max(0, int(max_stored_jobs))
        self._retention_cursor = 0
        self._retention_terminal: dict[str, float] = {}

    def set_max_parallel_jobs(self, value: int) -> None:
        with self._cond:
            self._max_parallel = max(1, int(value))
            self._cond.notify_all()

    def set_max_stored_jobs(self, value: int) -> None:
        self._max_stored = max(0, int(value))

    def available_slots(self) -> int:
        """Free run slots for the daemon's claim gate (no parked threads)."""
        with self._cond:
            return max(0, self._max_parallel - self._running_count)

    def prune_stored_jobs(
        self,
        *,
        max_files: int | None = None,
        cancel_pending: Callable[[], bool] | None = None,
    ) -> list[str]:
        """Prune oldest terminal payloads, scanning a bounded batch when requested.

        The cursor makes partial scans progressive without rescanning the same
        old records forever. Cancellation always wins over maintenance.
        """
        if self._max_stored <= 0:
            return []
        job_ids = self.store.list_jobs()
        if not job_ids:
            self._retention_cursor = 0
            self._retention_terminal.clear()
            return []
        start = self._retention_cursor % len(job_ids)
        ordered = job_ids[start:] + job_ids[:start]
        limit = len(ordered) if max_files is None else max(0, int(max_files))
        scanned = ordered[:limit]
        cancelled = False
        for job_id in scanned:
            if cancel_pending is not None and cancel_pending():
                cancelled = True
                break
            state = self.store.get_job_state(job_id) or {}
            if state.get("state") in self.TERMINAL_STATES:
                self._retention_terminal[job_id] = float(
                    state.get("updated_at") or 0
                )
                try:
                    self.store.backfill_summary(job_id, state)
                except OSError:
                    logger.debug("summary backfill failed for %s", job_id, exc_info=True)
            else:
                self._retention_terminal.pop(job_id, None)
        self._retention_cursor = (start + len(scanned)) % len(job_ids)
        live_ids = set(job_ids)
        for dead in set(self._retention_terminal) - live_ids:
            self._retention_terminal.pop(dead, None)
        if cancelled:
            return []
        excess = len(self._retention_terminal) - self._max_stored
        if excess <= 0:
            return []
        oldest = sorted(
            self._retention_terminal,
            key=self._retention_terminal.get,
        )[:excess]
        pruned: list[str] = []
        for job_id in oldest:
            if cancel_pending is not None and cancel_pending():
                break
            current = self.store.get_job_state(job_id) or {}
            if current.get("state") not in self.TERMINAL_STATES:
                self._retention_terminal.pop(job_id, None)
                continue
            if self.store.drop_job_logs(job_id):
                pruned.append(job_id)
        return pruned

    def _wait_for_slot(self, stop_event: threading.Event) -> bool:
        """Park until a run slot frees. Returns False if cancelled while parked."""
        with self._cond:
            while self._running_count >= self._max_parallel:
                if stop_event.is_set():
                    return False
                self._cond.wait(timeout=0.5)
            self._running_count += 1
            self._sync_parallel_flag()
            return True

    def _release_slot(self) -> None:
        with self._cond:
            self._running_count = max(0, self._running_count - 1)
            self._sync_parallel_flag()
            self._cond.notify()

    def _sync_parallel_flag(self) -> None:
        """Announce multi-run concurrency to child-facing code.

        The command builders read :data:`PARALLEL_RUNS_ENV` to disable their
        resume fallback: with several runs sharing one session store, a run
        without a captured session id must not adopt the globally latest
        rollout — it could be another replica's.
        """
        if self._running_count > 1:
            os.environ[PARALLEL_RUNS_ENV] = "1"
        else:
            os.environ.pop(PARALLEL_RUNS_ENV, None)

    def enqueue_job(
        self,
        job_type: str,
        config: SupervisorConfig,
        meta: dict[str, Any] | None = None,
    ) -> str:
        """Submit a job to be executed in the background.

        ``meta`` carries optional grouping fields (``batch_id``,
        ``replica_index``, ``replica_count``) persisted into the job state so
        parallel-study batches can be rendered and cancelled as one unit.
        """
        new_workspace = Path(config.workspace).resolve()
        job_id = f"{job_type}_{uuid.uuid4().hex[:8]}"
        config = replace(config, run_id=job_id)
        stop_event = threading.Event()
        record, meta = pending_record(job_type, config, meta, time.time())

        # Hold the lock across the collision check AND the PENDING write so
        # two concurrent enqueues for the same workspace cannot both pass the
        # guard. Without this, each caller could read the store before either
        # one has written its PENDING record.
        with self._lock, FileLock(self.store.store_dir / "enqueue.lock"):
            assert_workspace_free(self.store, new_workspace)
            self._active_jobs[job_id] = {"stop_event": stop_event, "loop": None}
            self.store.save_job_state(job_id, record)

        # Start worker thread. The name shows up in log records (via the
        # threadName formatter token) so concurrent jobs can be told apart
        # on shared stderr.
        thread = threading.Thread(
            target=self._worker,
            args=(job_id, job_type, config, stop_event, meta),
            daemon=True,
            name=f"job-{job_id}",
        )
        thread.start()

        # Opportunistic retention: prune old terminal payloads off the
        # enqueue path (cheap scan, no locks held).
        pruned = self.prune_stored_jobs()
        if pruned:
            logger.info("Pruned log payloads of %d old job(s)", len(pruned))

        return job_id

    def get_job_status(
        self, job_id: str, max_logs: int | None = None
    ) -> dict[str, Any] | None:
        """Retrieve current status and logs for a job (see ``read_job_status``)."""
        return self.store.read_job_status(job_id, max_logs)

    def get_job_summary(self, job_id: str) -> dict[str, Any] | None:
        """State WITHOUT logs - for board/switcher scans.

        Those widgets call this for every job on a 1.5 s timer, and attaching
        logs there meant parsing every job's whole log file on every refresh
        (tens of MB with a few hundred historical jobs), which is what made
        ``/run`` unrenderable. Nothing in the list widgets reads logs.
        """
        return self.store.get_job_state(job_id)

    def get_event_detail(self, job_id: str, ref: int) -> dict[str, Any] | None:
        """Fetch one full event body from the job's sidecar by ref."""
        return self.store.read_full(job_id, ref)

    def config_from_state(self, job_id: str) -> SupervisorConfig | None:
        """Rebuild a SupervisorConfig from the job's stored record."""
        from dataclasses import fields as dataclass_fields

        state = self.store.get_job_state(job_id)
        if not state:
            return None
        raw = decrypt_secrets(dict(state.get("config") or {}))
        names = {f.name for f in dataclass_fields(SupervisorConfig)}
        kwargs = {k: v for k, v in raw.items() if k in names}
        kwargs["protocol_path"] = Path(kwargs["protocol_path"])
        kwargs["workspace"] = Path(kwargs["workspace"])
        kwargs["protected_files"] = tuple(kwargs.get("protected_files") or ())
        kwargs["harvest_job_ids"] = tuple(kwargs.get("harvest_job_ids") or ())
        return SupervisorConfig(**kwargs)

    def run_stored_job(self, job_id: str) -> bool:
        """Claim a PENDING record under an interprocess exclusive lock."""
        job_id = validate_job_id(job_id)
        claim = FileLock(self.store.store_dir / f"{job_id}.claim")
        if not claim.acquire():
            return False
        try:
            claimed = self._run_stored_job_claimed(job_id, claim)
        except Exception:
            claim.release()
            raise
        if not claimed:
            claim.release()
        return claimed

    def _run_stored_job_claimed(self, job_id: str, claim: FileLock) -> bool:
        """Execute the claim after the caller has exclusive ownership."""
        state = self.store.get_job_state(job_id)
        if not state:
            return False
        if state.get("state") == "STOPPING":
            self.store.update_job_state(
                job_id,
                lambda current: current.update({"state": "CANCELLED"}),
            )
            return False
        if state.get("state") != "PENDING":
            return False
        if self.cancel_sentinel_exists(job_id):
            # Cancelled between enqueue and claim: never start it.
            state["state"] = "CANCELLED"
            self.store.save_job_state(job_id, state)
            return False
        config = self.config_from_state(job_id)
        if config is None:
            return False
        # Ownership: every process this job starts is ledgered under the job
        # id, so a kill can only ever reach this job's own process tree.
        config = replace(config, run_id=job_id)
        if str(getattr(config, "engine", "") or "").lower() == "codex":
            ready, why = codex_engine_ready(
                str(getattr(config, "opencode_executable", "") or ""),
            )
            if not ready:
                if job_id not in _codex_blocked_logged:
                    _codex_blocked_logged.add(job_id)
                    logger.error(
                        "leaving PENDING job %s queued: %s",
                        job_id,
                        (why or "codex CLI not found").splitlines()[0],
                    )
                return False
            _codex_blocked_logged.discard(job_id)
        job_type = str(state.get("type") or "run")
        meta = {
            k: state[k]
            for k in ("batch_id", "replica_index", "replica_count", "created_at")
            if state.get(k) is not None
        }
        stop_event = threading.Event()
        with self._cond:
            if self._running_count >= self._max_parallel:
                return False
            self._running_count += 1
            self._sync_parallel_flag()
            self._active_jobs[job_id] = {
                "stop_event": stop_event,
                "loop": None,
                "claim": claim,
            }
        thread = threading.Thread(
            target=self._worker,
            args=(job_id, job_type, config, stop_event, meta, True),
            daemon=True,
            name=f"job-{job_id}",
        )
        try:
            thread.start()
        except Exception:
            self._release_slot()
            with self._lock:
                self._active_jobs.pop(job_id, None)
            raise
        return True

    def active_job_count(self) -> int:
        """Live entries owned by this process (parked PENDING included)."""
        with self._lock:
            return len(self._active_jobs)

    def cancel_if_live(self, job_id: str) -> bool:
        """Cancel only when this process owns a live job not already stopping.

        The worker's poll visits a claimed job every second until its thread
        exits. Re-cancelling an already-signalled job spammed "Job cancelled
        by user." every poll for the whole drain (observed for ~60 s on a
        stuck codex turn), so the stop flag is the idempotence marker.
        """
        with self._lock:
            entry = self._active_jobs.get(job_id)
            if entry is None:
                return False
            if entry["stop_event"].is_set():
                return False
        self.cancel_job(job_id)
        return True

    def _cancel_sentinel_path(self, job_id: str) -> Path:
        return self.store.store_dir / f"{validate_job_id(job_id)}.cancel"

    def cancel_sentinel_exists(self, job_id: str) -> bool:
        return self._cancel_sentinel_path(job_id).exists()

    def cancel_job(self, job_id: str) -> bool:
        """Request cancellation without releasing ownership before cleanup."""
        job_id = validate_job_id(job_id)
        state = self.store.get_job_state(job_id) or {}
        with self._lock:
            locally_active = job_id in self._active_jobs
        if state and state.get("state") not in ACTIVE_JOB_STATES:
            return False
        if not state and not locally_active:
            return False
        try:
            self.store.write_cancel_sentinel(job_id)
        except OSError as exc:
            logger.warning("Could not write cancel sentinel for %s: %s", job_id, exc)
            return False
        with self._lock:
            if job_id in self._active_jobs:
                entry = self._active_jobs[job_id]
                entry["stop_event"].set()
                loop = entry.get("loop")
            else:
                loop = None
        if loop is not None:
            self._request_loop_stop(loop)

        # A PENDING record this process never claimed has no worker thread to
        # drain it: finalize it CANCELLED directly, exactly as StoreJobClient
        # does. Without this, a batch cancel issued by the worker daemon left
        # queued replicas in STOPPING forever and blocked the auto-harvest.
        claim = None
        if locally_active:
            worker_owns_claim = True
        else:
            claim = FileLock(self.store.store_dir / f"{job_id}.claim")
            worker_owns_claim = not claim.acquire()
            if not worker_owns_claim:
                claim.release()
                claim = None
        try:

            def _transition(state):
                if state.get("state") in TERMINAL_JOB_STATES:
                    return
                state["state"] = "STOPPING" if worker_owns_claim else "CANCELLED"
                state["heartbeat_at"] = time.time()
                state["cancel_requested_at"] = time.time()
                state["cancel_phase"] = (
                    "signalled" if worker_owns_claim else "complete"
                )
                if not worker_owns_claim:
                    state["cancel_finished_at"] = time.time()

            self.store.update_job_state(job_id, _transition)
        finally:
            if claim is not None:
                claim.release()
        if not worker_owns_claim:
            # No worker will consume this sentinel: the job is already
            # terminal, so leave no stale *.cancel behind.
            try:
                self._cancel_sentinel_path(job_id).unlink(missing_ok=True)
            except OSError:
                pass
        self.store.append_log(
            job_id, {"level": "warn", "msg": "Job cancelled by user."}
        )
        return True

    def _request_loop_stop(self, loop: Any) -> None:
        """Ask a loop to stop without assuming its concrete implementation."""
        request_stop = getattr(loop, "request_stop", None)
        if callable(request_stop):
            request_stop()
            return

        runner = getattr(loop, "runner", None)
        if runner is not None:
            runner.stop()

    def list_batch_jobs(self, batch_id: str) -> list[dict[str, Any]]:
        """Summaries (no logs) of every job belonging to a study batch."""
        return self.store.list_batch_jobs(batch_id)

    def cancel_batch(self, batch_id: str) -> list[str]:
        """Cancel every still-active job of a batch. Returns cancelled ids."""
        cancelled: list[str] = []
        for jid in self.store.list_jobs():
            state = self.store.get_job_state(jid) or {}
            if state.get("batch_id") != batch_id:
                continue
            if state.get("state") in ACTIVE_JOB_STATES and self.cancel_job(jid):
                cancelled.append(jid)
        return cancelled

    def _worker(
        self,
        job_id: str,
        job_type: str,
        config: SupervisorConfig,
        stop_event: threading.Event,
        meta: dict[str, Any] | None = None,
        slot_reserved: bool = False,
    ):
        """Worker thread that executes the job loop."""
        meta = dict(meta or {})
        # Ownership id: the in-process enqueue path does not pass through
        # run_stored_job, so stamp it here too. Every child process of this
        # job is then ledgered under this id.
        if not getattr(config, "run_id", ""):
            from dataclasses import replace as dataclass_replace

            config = dataclass_replace(config, run_id=job_id)
        # Only release a slot that was taken: run_stored_job reserves it
        # before the thread starts, the in-process enqueue path parks here.
        slot_held = slot_reserved
        report_content = ""
        sentinel = self._cancel_sentinel_path(job_id)
        try:
            if not slot_reserved:
                # Park in PENDING while all run slots are taken. A cancellation
                # while parked has already written CANCELLED — just leave.
                if not self._wait_for_slot(stop_event):
                    with self._lock:
                        self._active_jobs.pop(job_id, None)
                    return
                slot_held = True

            # cancel_batch may have written CANCELLED while we were parked.
            stored = self.store.get_job_state(job_id) or {}
            if stored.get("state") in self.TERMINAL_STATES:
                return
            if stored.get("state") == "STOPPING" or sentinel.exists():
                return

            def _mark_running(current):
                if (
                    current.get("state") in self.TERMINAL_STATES
                    or current.get("state") == "STOPPING"
                    or sentinel.exists()
                ):
                    return
                current.clear()
                current.update(
                    {
                        "type": job_type,
                        "state": "RUNNING",
                        "progress": 0.0,
                        "heartbeat_at": time.time(),
                        "config": self._serialize_config(config),
                        "report": "",
                        **meta,
                    }
                )

            self.store.update_job_state(job_id, _mark_running)
            if (self.store.get_job_state(job_id) or {}).get("state") != "RUNNING":
                return

            # Select the appropriate loop
            if job_type == "run":
                loop = SupervisorLoop(config)
            elif job_type == "harvest":
                loop = HarvestLoop(config, store=self.store)
            else:
                raise ValueError(f"Unknown job type: {job_type}")

            with self._lock:
                if job_id in self._active_jobs:
                    self._active_jobs[job_id]["loop"] = loop

            heartbeat_interval = _HEARTBEAT_INTERVAL_SECONDS
            last_heartbeat = time.time()
            # Headline mode condenses large blocks to one key line each (full
            # bodies go to the .full sidecar); "full" restores verbatim logs.
            recorder = EventRecorder(
                self.store,
                job_id,
                mode=str(getattr(config, "log_detail", "headline")),
            )

            # Run the loop and stream events
            stream = loop.run_streaming()
            # Cross-process cancel: the UI (or another process) may drop a
            # sentinel file at any moment - the state field alone is racy
            # against this worker's own RUNNING heartbeats.
            stop_requested = lambda: stop_event.is_set() or sentinel.exists()
            for event in stream:
                if stop_requested():
                    self._request_loop_stop(loop)
                    stream.close()
                    return

                # Periodic heartbeat. The heartbeat lands in the state file
                # only — a heartbeat *event* per 5 s was 3k+ noise lines per
                # run and nothing in the UI consumed them. It runs BEFORE the
                # recorder on purpose: the recorder drops heartbeat-level
                # events, and an event it drops must still prove the worker
                # saw activity (the engine stream's own liveness events
                # arrive at exactly that level).
                now = time.time()
                if now - last_heartbeat >= heartbeat_interval:
                    if stop_requested():
                        self._request_loop_stop(loop)
                        stream.close()
                        return

                    def _heartbeat(current, now=now, report_content=report_content):
                        if (
                            current.get("state") in self.TERMINAL_STATES
                            or current.get("state") == "STOPPING"
                            or stop_requested()
                        ):
                            return
                        current.update(
                            {
                                "heartbeat_at": now,
                                "report": report_content,
                            }
                        )

                    self.store.update_job_state(job_id, _heartbeat)
                    last_heartbeat = now

                # Handle non-dict events (e.g., strings) by converting to event dict
                if not isinstance(event, dict):
                    if isinstance(event, str):
                        event = {"level": "info", "msg": event}
                    else:
                        event = {"level": "info", "msg": sanitize_event_message(event)}

                # Rewrite to headline form BEFORE sanitizing: the recorder
                # builds the final msg (digest/headline), so sanitizing the
                # raw body first would be wasted work on soon-dropped text.
                recorded = recorder.record(event)
                if recorded is None:
                    continue
                event = recorded
                # Sanitize msg field before logging
                if "msg" in event:
                    event["msg"] = sanitize_event_message(event["msg"])
                # Liveness is state-only in EVERY recorder mode: the log panel
                # hides the level, and "full" logs would otherwise collect the
                # engine's activity events as noise.
                if event.get("level") != "heartbeat":
                    self.store.append_log(job_id, event)

                # Capture report if it's emitted as an event
                if event.get("level") == "report":
                    report_content = event.get("msg", "")

            if stop_requested():
                self._request_loop_stop(loop)
                return
            # Determine final state
            logs = self.store.get_logs(job_id)
            final_state = final_state_from_logs(logs)

            # Final report check if not captured during streaming
            if not report_content:
                report_content = self._fetch_report(config.workspace, job_type)
            if stop_requested():
                self._request_loop_stop(loop)
                return

            if final_state == "FAILED":
                error_events = [e for e in logs if e.get("level") == "error"]
                last_error = (
                    str(error_events[-1].get("msg") or "") if error_events else ""
                )
                failure_class = classify_failure_text(last_error)
                summary = summarize_failure_text(last_error)
                if summary:
                    # Newest error first in the panel: the traceback stays in
                    # the log, the operator gets the cause line on top.
                    self.store.append_log(
                        job_id,
                        {
                            "level": "error",
                            "msg": f"[{failure_class}] {summary}",
                        },
                    )
                self._update_state(
                    job_id,
                    final_state,
                    report=report_content,
                    failure_class=failure_class,
                    failure_summary=summary,
                    retryable=is_retryable(failure_class),
                    resume_available=_resume_available(config),
                )
            else:
                self._update_state(job_id, final_state, report=report_content)

        except Exception as e:
            import traceback

            failure_class = classify_failure(e)
            summary = failure_summary(e)
            error_msg = f"Worker error: {e!s}\n{traceback.format_exc()}"
            logger.exception("Job %s failed", job_id)
            self.store.append_log(job_id, {"level": "error", "msg": error_msg})
            # Appended last so the failure panel shows the one-line cause;
            # the full traceback above stays available in the log.
            self.store.append_log(
                job_id,
                {
                    "level": "error",
                    "msg": f"[{failure_class}] {summary}",
                },
            )
            if not (stop_event.is_set() or sentinel.exists()):
                self._update_state(
                    job_id,
                    "FAILED",
                    report=report_content,
                    failure_class=failure_class,
                    failure_summary=summary,
                    retryable=is_retryable(failure_class),
                    resume_available=_resume_available(config),
                )
        finally:
            # A finished job owns nothing: whatever it left running is a
            # stray of THIS run's tree (ledger-proved()), so it is cleaned
            # here instead of being swept later by name/keyword. Processes of
            # other runs are not reachable through this call by construction.
            try:
                from supervisor.runtime.process_control import terminate_run

                terminate_run(job_id, reason="job final")
            except Exception:
                logger.debug(
                    "final process cleanup failed for %s", job_id, exc_info=True
                )

            current = self.store.get_job_state(job_id) or {}
            if current.get("state") not in TERMINAL_JOB_STATES and (
                stop_event.is_set()
                or sentinel.exists()
                or current.get("state") == "STOPPING"
            ):
                self._update_state(
                    job_id,
                    "CANCELLED",
                    report=report_content,
                    cancel_phase="complete",
                    cancel_finished_at=time.time(),
                )
            if slot_held:
                self._release_slot()
            with self._lock:
                entry = self._active_jobs.pop(job_id, None)
            claim = entry.get("claim") if entry else None
            if claim is not None:
                claim.release()
            # The request has been fully consumed (worker exited); leave no
            # stale sentinel behind to cancel a future re-enqueue.
            try:
                sentinel.unlink(missing_ok=True)
            except OSError:
                pass

    def _update_state(self, job_id: str, state_name: str, report: str = "", **extra):
        """Apply a monotonic terminal transition under the per-job state lock."""

        def _transition(current):
            if current.get("state") in TERMINAL_JOB_STATES:
                return
            if current.get("state") == "STOPPING" and state_name != "CANCELLED":
                return
            current.update(
                {
                    "state": state_name,
                    "heartbeat_at": time.time(),
                    "report": report,
                }
            )
            if extra:
                current.update(extra)

        self.store.update_job_state(job_id, _transition)

    def _fetch_report(self, workspace: Path, job_type: str) -> str:
        """Try to read final report files from workspace."""
        if job_type != "run":
            return ""
        # One shared list with the harvester: two copies had already drifted
        # (this one lacked report.md), so a run whose only report file was
        # report.md stored an empty report while harvest could read it.
        from services.jobs.harvest import REPORT_FILENAMES

        for filename in REPORT_FILENAMES:
            p = workspace / filename
            if p.exists():
                try:
                    return p.read_text(encoding="utf-8")
                except OSError as exc:
                    logger.warning("Could not read report file %s: %s", p, exc)
        return ""

    def _serialize_config(self, config: SupervisorConfig) -> dict[str, Any]:
        """Convert SupervisorConfig to a serializable dict."""
        return config.to_state_dict()
