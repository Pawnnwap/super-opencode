"""Scheduled cancel + automatic harvest, for study batches and single runs.

A task launched from the Live Run page may carry an optional absolute cancel
time. The UI writes one entry to ``batch_schedules.json`` in the job store;
the worker daemon's poll loop (:mod:`services.jobs.worker_service`) executes
due entries: a batch entry cancels every still-active replica through the
normal ``cancel_batch`` path, a single-run entry cancels its one job through
``cancel_job``; once every covered job is terminal, the matching ``harvest``
job(s) are enqueued — one per parallel group of the snapshot's
``harvest_parallel`` count.

Keeping the schedule in the job store (not in the browser page) means closing
the page or restarting either process does not lose it. The harvest config
template is snapshotted when the batch is launched, mirroring a manual harvest
launch from the Harvester page.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from services.jobs.file_lock import FileLock
from services.jobs.harvest import (
    HARVEST_JOB_TYPE,
    make_batch_dir,
    split_for_parallel,
)
from services.jobs.job_states import ACTIVE_JOB_STATES, TERMINAL_JOB_STATES
from supervisor.security.redaction import redact_text
from supervisor.utils.config import SupervisorConfig

logger = logging.getLogger(__name__)

SCHEDULE_FILENAME = "batch_schedules.json"
SCHEDULE_LOCK_FILENAME = "batch_schedules.lock"
FINAL_SCHEDULE_STATES = frozenset({"done", "failed"})


def parse_cancel_at(text: str) -> float | None:
    """Parse a local date/time string into an epoch value.

    Accepts the field's displayed format ``yyyy/mm/dd[ hh:mm[:ss]]`` and the
    ISO-style ``yyyy-mm-dd[T ]hh:mm[:ss]``.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("/", "-"))
    except ValueError as exc:
        raise ValueError(f"invalid date/time: {raw!r}") from exc
    return value.timestamp()


def validate_cancel_at(raw: str, now: float | None = None) -> float:
    """Parse a UI-entered cancel time; raises ValueError when unusable.

    Shared by the launch form and the board's mid-run schedule editing so
    both reject a past time exactly the same way.
    """
    epoch = parse_cancel_at(raw)
    current = time.time() if now is None else float(now)
    if epoch is None or epoch <= current:
        raise ValueError("cancel time must be in the future")
    return epoch


def schedule_path(store_dir: str | Path) -> Path:
    return Path(store_dir) / SCHEDULE_FILENAME


def load_batch_schedules(store_dir: str | Path | None) -> dict[str, dict[str, Any]]:
    """All persisted batch schedules; unreadable files read as empty."""
    if not store_dir:
        return {}
    path = schedule_path(store_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read batch schedules %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(batch_id): record
        for batch_id, record in data.items()
        if isinstance(record, dict)
    }


def _write_batch_schedules(
    store_dir: str | Path,
    schedules: dict[str, dict[str, Any]],
) -> None:
    path = schedule_path(store_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    payload = json.dumps(schedules, indent=2, ensure_ascii=False)
    try:
        for attempt in range(5):
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)
                return
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def _mutate_schedules(
    store_dir: str | Path,
    mutator: Callable[[dict[str, dict[str, Any]]], None],
) -> dict[str, dict[str, Any]]:
    with FileLock(Path(store_dir) / SCHEDULE_LOCK_FILENAME):
        schedules = load_batch_schedules(store_dir)
        mutator(schedules)
        _write_batch_schedules(store_dir, schedules)
        return schedules


def _create_schedule(
    store_dir: str | Path,
    target_field: str,
    target_id: str,
    cancel_at: float,
    harvest_config: dict[str, Any],
    harvest_parallel: int = 1,
) -> dict[str, Any]:
    """Persist one scheduled cancel + auto-harvest record.

    ``target_field`` is ``"batch_id"`` for a study batch or ``"job_id"`` for
    a single run; both live in the same schedule file keyed by that id.
    """
    target_id = str(target_id)
    now = time.time()
    record: dict[str, Any] = {
        target_field: target_id,
        "cancel_at": float(cancel_at),
        "status": "scheduled",
        "created_at": now,
        "updated_at": now,
        "harvest_parallel": max(1, int(harvest_parallel or 1)),
        "harvest_config": dict(harvest_config),
        "cancelled_job_ids": [],
        "error": "",
    }

    def _add(schedules: dict[str, dict[str, Any]]) -> None:
        existing = schedules.get(target_id)
        if isinstance(existing, dict) and str(
            existing.get("status") or "",
        ) == "cancelling":
            # Replacing a record whose cancel is already in flight would
            # strand the automatic harvest that follows it.
            raise ValueError(
                f"{target_id} is already cancelling; the schedule cannot be "
                "replaced",
            )
        schedules[target_id] = record

    _mutate_schedules(store_dir, _add)
    return record


def schedule_batch_cancel(
    store_dir: str | Path,
    batch_id: str,
    cancel_at: float,
    harvest_config: dict[str, Any],
    harvest_parallel: int = 1,
) -> dict[str, Any]:
    """Persist a scheduled cancel + auto-harvest for one batch.

    ``harvest_parallel`` is the Harvester page's "Parallel harvesters"
    number snapshotted at launch: how the batch members are dealt over
    harvest jobs once the cancel completes.
    """
    return _create_schedule(
        store_dir,
        "batch_id",
        batch_id,
        cancel_at,
        harvest_config,
        harvest_parallel,
    )


def schedule_job_cancel(
    store_dir: str | Path,
    job_id: str,
    cancel_at: float,
    harvest_config: dict[str, Any],
    harvest_parallel: int = 1,
) -> dict[str, Any]:
    """Persist a scheduled cancel + auto-harvest for one standalone run.

    The record is keyed by the job id in the same schedule file as batch
    entries; the due scan cancels that job and harvests it like a batch.
    """
    return _create_schedule(
        store_dir,
        "job_id",
        job_id,
        cancel_at,
        harvest_config,
        harvest_parallel,
    )


def _patch_schedule(
    store_dir: str | Path,
    batch_id: str,
    **changes: Any,
) -> dict[str, Any]:
    updated: dict[str, Any] = {}

    def _apply(schedules: dict[str, dict[str, Any]]) -> None:
        record = schedules.get(batch_id)
        if not isinstance(record, dict):
            return
        record.update(changes)
        record["updated_at"] = time.time()
        updated.update(record)

    _mutate_schedules(store_dir, _apply)
    return updated


def update_batch_cancel(
    store_dir: str | Path,
    batch_id: str,
    cancel_at: float,
) -> dict[str, Any]:
    """Move the cancel time of a still-scheduled batch or single run.

    An id without a stored schedule is a caller bug (the board checks the
    status first), so that path raises TypeError; ValueError is reserved for
    records whose schedule left the editable ``scheduled`` state.
    """
    epoch = float(cancel_at)
    updated: dict[str, Any] = {}

    def _apply(schedules: dict[str, dict[str, Any]]) -> None:
        record = schedules.get(batch_id)
        if not isinstance(record, dict):
            raise TypeError(f"{batch_id} has no schedule to update")
        if str(record.get("status") or "") != "scheduled":
            raise ValueError(
                f"schedule {batch_id} is no longer scheduled "
                f"({record.get('status') or 'unknown'})",
            )
        record["cancel_at"] = epoch
        record["updated_at"] = time.time()
        updated.update(record)

    _mutate_schedules(store_dir, _apply)
    return updated


def remove_batch_schedule(store_dir: str | Path, batch_id: str) -> bool:
    """Drop one batch's (or single run's) schedule; True when removed.

    Removing while the job runs simply lets it run on. A ``cancelling``
    record refuses: its cancel has already been requested, and dropping the
    record now would strand the automatic harvest behind it.
    """
    removed = False

    def _drop(schedules: dict[str, dict[str, Any]]) -> None:
        nonlocal removed
        record = schedules.get(batch_id)
        if not isinstance(record, dict):
            return
        if str(record.get("status") or "") not in {"scheduled", "done", "failed"}:
            raise ValueError(
                f"schedule {batch_id} is already cancelling; it cannot be "
                "removed",
            )
        del schedules[batch_id]
        removed = True

    _mutate_schedules(store_dir, _drop)
    return removed


def _config_from_dict(raw: dict[str, Any]) -> SupervisorConfig:
    """Rebuild a SupervisorConfig from its serialized (secret-protected) dict."""
    return SupervisorConfig.from_state_dict(raw)


def _build_harvest_config(
    record: dict[str, Any],
    job_ids: list[str],
) -> tuple[Path, SupervisorConfig]:
    template = _config_from_dict(record.get("harvest_config") or {})
    location = str(template.harvest_dir or template.workspace or "").strip()
    if not location:
        raise ValueError("harvest location is empty")
    batch_dir = make_batch_dir(location)
    config = replace(
        template,
        workspace=batch_dir,
        protocol_path=batch_dir / "protocol.md",
        harvest_dir=str(batch_dir),
        harvest_job_ids=tuple(job_ids),
    )
    return batch_dir, config


def _schedule_members(manager, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Every job a schedule record covers: one job id or a batch's members."""
    job_id = str(record.get("job_id") or "")
    if job_id:
        state = manager.store.get_job_state(job_id)
        return [state] if isinstance(state, dict) else []
    batch_id = str(record.get("batch_id") or "")
    if not batch_id:
        return []
    return manager.store.list_batch_jobs(batch_id)


def _cancel_schedule_members(manager, record: dict[str, Any]) -> list[str]:
    """Cancel every still-active job a schedule record covers."""
    job_id = str(record.get("job_id") or "")
    if job_id:
        return [job_id] if manager.cancel_job(job_id) else []
    return list(manager.cancel_batch(str(record.get("batch_id") or "")))


def _begin_cancel(
    manager,
    schedule_id: str,
    record: dict[str, Any],
    now: float,
) -> list[str]:
    store_dir = manager.store.store_dir
    members = _schedule_members(manager, record)
    if not members:
        _patch_schedule(
            store_dir, schedule_id, status="failed", error="schedule has no jobs",
        )
        return [f"failed {schedule_id}: schedule has no jobs"]

    active = [
        member for member in members
        if member.get("state") in ACTIVE_JOB_STATES
    ]
    cancelled_ids: list[str] = []
    if active:
        # Only ask for jobs without a durable sentinel yet, so a job the
        # operator already stopped is not signalled twice.
        needs_cancel = [
            str(member.get("job_id") or "")
            for member in active
            if str(member.get("job_id") or "")
            and not manager.store.request_cancel_exists(
                str(member.get("job_id") or ""),
            )
        ]
        if needs_cancel:
            cancelled_ids = _cancel_schedule_members(manager, record)

    updated = _patch_schedule(
        store_dir,
        schedule_id,
        status="cancelling",
        cancel_requested_at=now,
        cancelled_job_ids=cancelled_ids,
    )
    logger.info(
        "scheduled cancel %s: %d active job(s), %d cancelled",
        schedule_id,
        len(active),
        len(cancelled_ids),
    )
    events = [f"cancel {schedule_id}: {len(cancelled_ids)} job(s)"]
    events.extend(_maybe_harvest(manager, schedule_id, updated or record, now))
    return events


def _maybe_harvest(
    manager,
    schedule_id: str,
    record: dict[str, Any],
    now: float,
) -> list[str]:
    store_dir = manager.store.store_dir
    members = _schedule_members(manager, record)
    if not members:
        _patch_schedule(
            store_dir, schedule_id, status="failed", error="schedule has no jobs",
        )
        return [f"failed {schedule_id}: schedule has no jobs"]

    states = {
        str(member.get("job_id") or ""): str(member.get("state") or "")
        for member in members
    }
    active_ids = [
        job_id for job_id, state in states.items()
        if state in ACTIVE_JOB_STATES
    ]
    if active_ids:
        # Retry only jobs whose durable sentinel is missing (a failed first
        # attempt); signalled jobs just need time to drain.
        missing = [
            job_id for job_id in active_ids
            if job_id and not manager.store.request_cancel_exists(job_id)
        ]
        if missing:
            _cancel_schedule_members(manager, record)
        return []
    if not all(state in TERMINAL_JOB_STATES for state in states.values()):
        return []

    job_ids = [
        str(member.get("job_id"))
        for member in members
        if member.get("job_id")
    ]
    if not job_ids:
        _patch_schedule(
            store_dir, schedule_id, status="failed", error="schedule has no jobs",
        )
        return [f"failed {schedule_id}: schedule has no jobs"]

    parallel = record.get("harvest_parallel") or 1
    enqueued: list[str] = []
    dirs: list[str] = []
    try:
        for group in split_for_parallel(tuple(job_ids), parallel):
            batch_dir, config = _build_harvest_config(record, group)
            dirs.append(str(batch_dir))
            enqueued.append(manager.enqueue_job(HARVEST_JOB_TYPE, config))
    except Exception:
        # Drop the folders no harvester claimed, so a retry starts clean.
        for stale in dirs[len(enqueued):]:
            try:
                Path(stale).rmdir()
            except OSError:
                pass
        raise

    _patch_schedule(
        store_dir,
        schedule_id,
        status="done",
        harvest_job_ids=enqueued,
        harvest_batch_dirs=dirs,
        harvest_enqueued_at=now,
        # The template carries a full config (and encrypted secrets); drop it
        # once consumed so the schedule file stays small.
        harvest_config={},
    )
    logger.info(
        "scheduled %s harvested: %s job(s) over %d harvester(s) -> %s",
        schedule_id,
        len(job_ids),
        len(enqueued),
        dirs,
    )
    return [f"harvest {schedule_id}: {', '.join(enqueued)}"]


def process_due_batch_schedules(
    manager,
    now: float | None = None,
) -> list[str]:
    """Advance every due scheduled cancel once; called from the worker poll.

    Entries cover study batches and standalone runs alike, keyed by
    ``batch_id`` or ``job_id`` in the same schedule file.
    """
    store = getattr(manager, "store", None)
    store_dir = getattr(store, "store_dir", None)
    if not store_dir or not schedule_path(store_dir).exists():
        return []
    current = time.time() if now is None else float(now)
    schedules = load_batch_schedules(store_dir)
    events: list[str] = []
    for schedule_id, record in sorted(schedules.items()):
        status = str(record.get("status") or "")
        if status in FINAL_SCHEDULE_STATES:
            continue
        try:
            if status == "scheduled":
                try:
                    cancel_at = float(record.get("cancel_at") or 0)
                except (TypeError, ValueError):
                    cancel_at = 0.0
                if cancel_at <= 0 or current < cancel_at:
                    continue
                events.extend(_begin_cancel(manager, schedule_id, record, current))
            elif status == "cancelling":
                events.extend(_maybe_harvest(manager, schedule_id, record, current))
            else:
                logger.warning(
                    "schedule %s has unknown status %r", schedule_id, status,
                )
        except Exception as exc:  # one bad schedule must not stop the poll
            logger.exception("schedule %s failed", schedule_id)
            _patch_schedule(
                store_dir,
                schedule_id,
                status="failed",
                error=redact_text(f"{type(exc).__name__}: {exc}")[:500],
            )
            events.append(f"failed {schedule_id}: {exc}")
    return events


__all__ = [
    "FINAL_SCHEDULE_STATES",
    "SCHEDULE_FILENAME",
    "SCHEDULE_LOCK_FILENAME",
    "load_batch_schedules",
    "parse_cancel_at",
    "process_due_batch_schedules",
    "remove_batch_schedule",
    "schedule_batch_cancel",
    "schedule_job_cancel",
    "schedule_path",
    "update_batch_cancel",
    "validate_cancel_at",
]
