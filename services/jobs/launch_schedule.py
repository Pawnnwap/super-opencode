"""Scheduled task starts, persisted in the job store.

The counterpart of :mod:`services.jobs.batch_schedule`: the Run page can carry
an optional absolute start time. The UI stores one record per scheduled start
in ``launch_schedules.json``; the worker daemon's poll loop
(:mod:`services.jobs.worker_service`) provisions/enqueues the task when the
time arrives. Closing the page or restarting either process therefore does not
lose the schedule.

The record snapshots every launch input (workspace, replica settings and the
settings used to build the config) at schedule time. Secrets stay encrypted on
disk through :func:`supervisor.security.secrets.protect_secrets`. A scheduled
start may also carry a cancel time; once the task exists the worker writes the
normal cancel record for it (batch-keyed or job-keyed).
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from services.jobs.batch_schedule import parse_cancel_at
from services.jobs.file_lock import FileLock
from supervisor.security.redaction import redact_text
from supervisor.security.secrets import decrypt_secrets, protect_secrets

logger = logging.getLogger(__name__)

LAUNCH_SCHEDULE_FILENAME = "launch_schedules.json"
LAUNCH_LOCK_FILENAME = "launch_schedules.lock"
FINAL_LAUNCH_STATES = frozenset({"done", "failed"})


def parse_launch_at(text: str) -> float | None:
    """Parse a local date/time string for a scheduled start."""
    return parse_cancel_at(text)


def validate_launch_at(raw: str, now: float | None = None) -> float:
    """Parse a UI-entered start time; raises ValueError when unusable."""
    epoch = parse_launch_at(raw)
    current = time.time() if now is None else float(now)
    if epoch is None or epoch <= current:
        raise ValueError("launch time must be in the future")
    return epoch


def launch_schedule_path(store_dir: str | Path) -> Path:
    return Path(store_dir) / LAUNCH_SCHEDULE_FILENAME


def load_launch_schedules(
    store_dir: str | Path | None,
) -> dict[str, dict[str, Any]]:
    """All persisted scheduled starts; unreadable files read as empty."""
    if not store_dir:
        return {}
    path = launch_schedule_path(store_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read launch schedules %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(schedule_id): record
        for schedule_id, record in data.items()
        if isinstance(record, dict)
    }


def _write_launch_schedules(
    store_dir: str | Path,
    schedules: dict[str, dict[str, Any]],
) -> None:
    path = launch_schedule_path(store_dir)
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


def _mutate_launch_schedules(
    store_dir: str | Path,
    mutator: Callable[[dict[str, dict[str, Any]]], None],
) -> dict[str, dict[str, Any]]:
    with FileLock(Path(store_dir) / LAUNCH_LOCK_FILENAME):
        schedules = load_launch_schedules(store_dir)
        mutator(schedules)
        _write_launch_schedules(store_dir, schedules)
        return schedules


def _patch_launch_schedule(
    store_dir: str | Path,
    schedule_id: str,
    **changes: Any,
) -> dict[str, Any]:
    updated: dict[str, Any] = {}

    def _apply(schedules: dict[str, dict[str, Any]]) -> None:
        record = schedules.get(schedule_id)
        if not isinstance(record, dict):
            return
        record.update(changes)
        record["updated_at"] = time.time()
        updated.update(record)

    _mutate_launch_schedules(store_dir, _apply)
    return updated


def schedule_batch_launch(
    store_dir: str | Path,
    launch_at: float,
    *,
    workspace: str | Path,
    replicas: int = 1,
    init_mode: str = "copy",
    session_state: dict[str, Any],
    plan_mode_rounds: int = 0,
    enable_occam_razor: bool = False,
    enable_supervisor_skills: bool = True,
    harvest_config: dict[str, Any] | None = None,
    harvest_parallel: int = 1,
    cancel_at: float | None = None,
) -> dict[str, Any]:
    """Persist one future task/batch launch and return its record.

    ``session_state`` is the settings mapping the launch will be built from,
    snapshotted now (with secrets encrypted on disk). ``cancel_at`` is optional
    and follows the normal scheduled-cancel rules: it needs a harvest template
    and must be after the start; a single task (``replicas == 1``) gets a
    job-keyed cancel record, a batch a batch-keyed one.
    """
    replicas = int(replicas)
    if replicas < 1:
        raise ValueError("replicas must be >= 1")
    if init_mode not in ("copy", "protocol"):
        raise ValueError(f"unknown replica init mode: {init_mode!r}")
    start_epoch = float(launch_at)
    now = time.time()
    if start_epoch <= 0:
        raise ValueError("launch time must be in the future")
    cancel_epoch = float(cancel_at) if cancel_at is not None else 0.0
    if cancel_epoch:
        if not harvest_config:
            raise ValueError("scheduled cancel requires harvest_config")
        if cancel_epoch <= start_epoch:
            raise ValueError("scheduled cancel time must be after the launch time")

    schedule_id = (
        f"launch_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    )
    record: dict[str, Any] = {
        "schedule_id": schedule_id,
        "launch_at": start_epoch,
        "status": "scheduled",
        "workspace": str(workspace),
        "replicas": replicas,
        "init_mode": init_mode,
        "plan_mode_rounds": max(0, int(plan_mode_rounds or 0)),
        "enable_occam_razor": bool(enable_occam_razor),
        "enable_supervisor_skills": bool(enable_supervisor_skills),
        "session_state": protect_secrets(dict(session_state)),
        "harvest_config": protect_secrets(dict(harvest_config or {})),
        "harvest_parallel": max(1, int(harvest_parallel or 1)),
        "cancel_at": cancel_epoch,
        "batch_id": "",
        "job_ids": [],
        "error": "",
        "created_at": now,
        "updated_at": now,
    }

    def _add(schedules: dict[str, dict[str, Any]]) -> None:
        schedules[record["schedule_id"]] = record

    _mutate_launch_schedules(store_dir, _add)
    return record


def update_scheduled_launch(
    store_dir: str | Path,
    schedule_id: str,
    launch_at: float,
) -> dict[str, Any]:
    """Move the start time of a still-pending scheduled launch."""
    epoch = float(launch_at)
    updated: dict[str, Any] = {}

    def _apply(schedules: dict[str, dict[str, Any]]) -> None:
        record = schedules.get(schedule_id)
        if not isinstance(record, dict):
            raise TypeError(f"scheduled launch {schedule_id} does not exist")
        if str(record.get("status") or "") != "scheduled":
            raise ValueError(
                f"scheduled launch {schedule_id} is no longer pending "
                f"({record.get('status') or 'unknown'})",
            )
        cancel_at = float(record.get("cancel_at") or 0)
        if cancel_at and epoch >= cancel_at:
            raise ValueError("launch time must be before the scheduled cancel time")
        record["launch_at"] = epoch
        record["updated_at"] = time.time()
        updated.update(record)

    _mutate_launch_schedules(store_dir, _apply)
    return updated


def remove_scheduled_launch(
    store_dir: str | Path,
    schedule_id: str,
) -> bool:
    """Drop one scheduled launch; True when a record was removed."""
    removed = False

    def _drop(schedules: dict[str, dict[str, Any]]) -> None:
        nonlocal removed
        record = schedules.get(schedule_id)
        if not isinstance(record, dict):
            return
        if str(record.get("status") or "") not in {
            "scheduled",
            "done",
            "failed",
        }:
            raise ValueError(
                f"scheduled launch {schedule_id} is already launching; "
                "it cannot be removed",
            )
        del schedules[schedule_id]
        removed = True

    _mutate_launch_schedules(store_dir, _drop)
    return removed


def _launch_scheduled_task(
    manager,
    record: dict[str, Any],
    session_state: dict[str, Any],
) -> tuple[str, list[str]]:
    """Create/enqueue the scheduled task; returns ``(batch_id, job_ids)``."""
    from services.config.supervisor_config_builder import build_supervisor_config
    from supervisor.protocols.protocol import resolve_protocol_path

    workspace = Path(str(record.get("workspace") or ""))
    if not str(workspace).strip():
        raise ValueError("scheduled launch has no workspace")
    replicas = max(1, int(record.get("replicas") or 1))
    overrides = {
        "plan_mode_rounds": int(record.get("plan_mode_rounds") or 0),
        "enable_occam_razor": bool(record.get("enable_occam_razor", False)),
        "enable_supervisor_skills": bool(
            record.get("enable_supervisor_skills", True),
        ),
    }
    cancel_at = float(record.get("cancel_at") or 0)

    if replicas > 1:
        from services.webui.batch_launch import launch_study_batch

        harvest_config = dict(record.get("harvest_config") or {})
        batch_id, job_ids, _configs = launch_study_batch(
            session_state,
            manager,
            workspace,
            replicas,
            init_mode=str(record.get("init_mode") or "copy"),
            cancel_at=cancel_at or None,
            harvest_config=harvest_config if cancel_at else None,
            harvest_parallel=int(record.get("harvest_parallel") or 1),
            **overrides,
        )
        return batch_id, list(job_ids)

    # A single scheduled task runs in the configured workspace itself, the
    # same way a normal one-instance launch does (no replica copy).
    protocol_path = resolve_protocol_path(workspace)
    if not protocol_path.is_file():
        raise ValueError(
            f"No protocol file (protocol.jsonl or protocol.md) in {workspace}",
        )
    from services.webui.batch_launch import refuse_self_contradictory_protocol

    refuse_self_contradictory_protocol(protocol_path)
    config = build_supervisor_config(
        session_state,
        protocol_path=protocol_path,
        workspace=workspace,
        **overrides,
    )
    job_id = manager.enqueue_job("run", config)
    if cancel_at:
        from services.jobs.batch_schedule import schedule_job_cancel

        schedule_job_cancel(
            manager.store.store_dir,
            job_id,
            cancel_at,
            dict(record.get("harvest_config") or {}),
            harvest_parallel=int(record.get("harvest_parallel") or 1),
        )
    return "", [job_id]


def _begin_launch(
    manager,
    schedule_id: str,
    record: dict[str, Any],
    now: float,
) -> list[str]:
    store_dir = manager.store.store_dir
    _patch_launch_schedule(store_dir, schedule_id, status="launching", started_at=now)
    session_state = decrypt_secrets(dict(record.get("session_state") or {}))
    batch_id, job_ids = _launch_scheduled_task(manager, record, session_state)
    _patch_launch_schedule(
        store_dir,
        schedule_id,
        status="done",
        batch_id=batch_id,
        job_ids=list(job_ids),
        launched_at=now,
        error="",
        # Drop the settings/harvest snapshot once consumed so the schedule
        # file stays small and holds no unnecessary encrypted credentials.
        session_state={},
        harvest_config={},
    )
    logger.info(
        "scheduled launch %s: %d job(s) enqueued%s",
        schedule_id,
        len(job_ids),
        f" (batch {batch_id})" if batch_id else "",
    )
    return [
        f"launch {schedule_id}: {', '.join(str(job_id) for job_id in job_ids)}",
    ]


def process_due_launch_schedules(
    manager,
    now: float | None = None,
) -> list[str]:
    """Advance every due scheduled launch once; called from the worker poll."""
    store = getattr(manager, "store", None)
    store_dir = getattr(store, "store_dir", None)
    if not store_dir or not launch_schedule_path(store_dir).exists():
        return []
    current = time.time() if now is None else float(now)
    schedules = load_launch_schedules(store_dir)
    events: list[str] = []
    for schedule_id, record in sorted(schedules.items()):
        status = str(record.get("status") or "")
        if status in FINAL_LAUNCH_STATES:
            continue
        try:
            if status == "scheduled":
                try:
                    launch_at = float(record.get("launch_at") or 0)
                except (TypeError, ValueError):
                    launch_at = 0.0
                if launch_at <= 0 or current < launch_at:
                    continue
                events.extend(_begin_launch(manager, schedule_id, record, current))
            elif status == "launching":
                # A process death mid-launch cannot be safely retried: jobs
                # may already have been enqueued. Surface it instead of
                # leaving the record stuck forever.
                logger.warning(
                    "scheduled launch %s was interrupted; marking failed",
                    schedule_id,
                )
                _patch_launch_schedule(
                    store_dir,
                    schedule_id,
                    status="failed",
                    error="launch was interrupted",
                    session_state={},
                    harvest_config={},
                )
                events.append(f"failed {schedule_id}: launch was interrupted")
            else:
                logger.warning(
                    "launch schedule %s has unknown status %r",
                    schedule_id,
                    status,
                )
        except Exception as exc:  # one bad schedule must not stop the poll
            logger.exception("scheduled launch %s failed", schedule_id)
            _patch_launch_schedule(
                store_dir,
                schedule_id,
                status="failed",
                error=redact_text(f"{type(exc).__name__}: {exc}")[:500],
                session_state={},
                harvest_config={},
            )
            events.append(f"failed {schedule_id}: {exc}")
    return events


__all__ = [
    "FINAL_LAUNCH_STATES",
    "LAUNCH_LOCK_FILENAME",
    "LAUNCH_SCHEDULE_FILENAME",
    "launch_schedule_path",
    "load_launch_schedules",
    "parse_launch_at",
    "process_due_launch_schedules",
    "remove_scheduled_launch",
    "schedule_batch_launch",
    "update_scheduled_launch",
    "validate_launch_at",
]
