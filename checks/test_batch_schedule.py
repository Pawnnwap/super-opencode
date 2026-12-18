"""Scheduled batch cancel + automatic harvest.

Contract:
- the optional cancel time is an absolute local datetime, persisted in the
  job store (not in the browser page);
- the worker poll cancels every still-active replica through ``cancel_batch``
  and, once every replica is terminal, enqueues ONE harvest job covering the
  whole batch regardless of each replica's final state;
- harvest config is snapshotted at launch (engine/model/prompt/location),
  secrets stay encrypted on disk, and the fresh harvest folder is created at
  harvest time;
- unclaimed PENDING replicas cancelled from the worker daemon become
  CANCELLED immediately instead of stranding in STOPPING.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from services.config.supervisor_config_builder import build_supervisor_config
from services.jobs.batch_schedule import (
    load_batch_schedules,
    parse_cancel_at,
    process_due_batch_schedules,
    schedule_batch_cancel,
)
from services.jobs.job_manager import JobManager
from services.jobs.job_states import ACTIVE_JOB_STATES
from services.jobs.state_store import JobStateStore
from services.jobs.store_client import StoreJobClient
from services.webui.batch_launch import launch_study_batch
from supervisor.utils.config import SupervisorConfig


def _session_state(ws: Path) -> dict:
    return {
        "max_retries": 3,
        "context_threshold": 60,
        "engine": "opencode",
        "codex_base_url": "",
        "codex_api_key": "",
        "opencode_model": "m",
        "opencode_model_backup": "",
        "opencode_executable": "opencode",
        "supervisor_model": "gpt-4o",
        "supervisor_model_backup": "",
        "supervisor_reasoning": "",
        "agent_reasoning": "",
        "timeout": 10,
        "protected_files": [],
        "max_tokens": 100000,
        "enable_occam_razor": False,
        "enable_supervisor_skills": True,
        "supervisor_skills_dir": "",
        "openai_key": "sk-test-secret",
        "base_url": "",
    }


def _harvest_template(ws: Path) -> dict:
    location = Path(ws) / "harvest"
    location.mkdir(parents=True, exist_ok=True)
    return build_supervisor_config(
        _session_state(ws),
        protocol_path=location / "protocol.md",
        workspace=location,
        harvest_job_ids=(),
        harvest_prompt="Extract the best arm.",
        harvest_dir=str(location),
        engine="pi",
        opencode_model="prov/harvest-model",
        opencode_model_backup=None,
        supervisor_model="",
        supervisor_model_backup=None,
        supervisor_reasoning="",
        agent_reasoning="",
    ).to_state_dict()


def _save_run(
    store: JobStateStore,
    job_id: str,
    state: str,
    *,
    batch_id: str = "study_x",
    index: int = 1,
    workspace: Path | None = None,
) -> None:
    store.save_job_state(
        job_id,
        {
            "type": "run",
            "state": state,
            "batch_id": batch_id,
            "replica_index": index,
            "replica_count": 3,
            "config": {"workspace": str(workspace or (Path(store.store_dir).parent / job_id))},
        },
    )


class FakeManager:
    """Store-backed manager double; optionally leaves cancel draining."""

    def __init__(self, store: JobStateStore, *, drain: bool = False):
        self.store = store
        self.drain = drain
        self.cancelled_batches: list[str] = []
        self.enqueued: list[tuple[str, SupervisorConfig]] = []

    def cancel_batch(self, batch_id: str) -> list[str]:
        self.cancelled_batches.append(batch_id)
        cancelled: list[str] = []
        for job_id in self.store.list_jobs():
            state = self.store.get_job_state(job_id) or {}
            if state.get("batch_id") != batch_id:
                continue
            if state.get("state") not in ACTIVE_JOB_STATES:
                continue
            state["state"] = "STOPPING" if self.drain else "CANCELLED"
            self.store.save_job_state(job_id, state)
            cancelled.append(job_id)
        return cancelled

    def enqueue_job(self, job_type, config):
        self.enqueued.append((job_type, config))
        return f"harvest_{len(self.enqueued):08x}"


def test_parse_cancel_at_uses_local_absolute_time():
    raw = "2026-12-18T15:30"
    expected = datetime(2026, 12, 18, 15, 30).timestamp()
    assert parse_cancel_at(raw) == expected
    # The field's displayed format swaps the ISO separators for slashes,
    # with an optional time and a date-only variant.
    slashed = raw.replace("-", "/").replace("T", " ")
    assert parse_cancel_at(slashed) == expected
    assert parse_cancel_at(slashed[:10]) == datetime(2026, 12, 18).timestamp()
    assert parse_cancel_at("") is None
    try:
        parse_cancel_at("not-a-date")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid datetime must raise")


def test_batch_launch_persists_optional_schedule(tmp_path):
    ws = tmp_path / "study_ws"
    ws.mkdir()
    (ws / "protocol.md").write_text(
        "## INPUT\nx\n## TARGET\ny\n## RESTRICTIONS\nz", encoding="utf-8",
    )
    client = StoreJobClient(str(tmp_path / "store"))
    template = _harvest_template(ws)
    cancel_at = time.time() + 3600
    batch_id, job_ids, _configs = launch_study_batch(
        _session_state(ws),
        client,
        ws,
        2,
        init_mode="copy",
        cancel_at=cancel_at,
        harvest_config=template,
    )

    schedules = load_batch_schedules(client.store.store_dir)
    assert set(schedules) == {batch_id}
    record = schedules[batch_id]
    assert record["status"] == "scheduled"
    assert record["cancel_at"] == cancel_at
    assert record["harvest_config"]["engine"] == "pi"
    # Secrets are encrypted on disk, never written in clear text.
    raw = (Path(client.store.store_dir) / "batch_schedules.json").read_text(
        encoding="utf-8",
    )
    assert "sk-test-secret" not in raw
    assert all(
        (client.store.get_job_state(job_id) or {}).get("batch_id") == batch_id
        for job_id in job_ids
    )
    # The schedule file is a control file, never listed as a job.
    assert "batch_schedules" not in client.store.list_jobs()


def test_due_schedule_cancels_and_harvests_every_member(tmp_path):
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "SUCCESS", index=1)
    _save_run(store, "run_b", "RUNNING", index=2)
    _save_run(store, "run_c", "PENDING", index=3)
    manager = FakeManager(store)
    template = _harvest_template(tmp_path)
    now = time.time()
    schedule_batch_cancel(store.store_dir, "study_x", now - 1, template)

    events = process_due_batch_schedules(manager, now=now)

    assert events
    assert manager.cancelled_batches == ["study_x"]
    assert len(manager.enqueued) == 1
    job_type, config = manager.enqueued[0]
    assert job_type == "harvest"
    # Every member is harvested regardless of its final state.
    assert config.harvest_job_ids == ("run_a", "run_b", "run_c")
    assert config.engine == "pi"
    assert config.opencode_model == "prov/harvest-model"
    assert config.supervisor_model == ""
    assert config.harvest_prompt == "Extract the best arm."
    assert config.openai_api_key == "sk-test-secret"
    batch_dir = Path(config.harvest_dir)
    assert batch_dir.is_dir()
    assert batch_dir.parent == tmp_path / "harvest"
    assert config.workspace == batch_dir
    assert config.protocol_path == batch_dir / "protocol.md"

    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "done"
    assert record["harvest_job_id"] == "harvest_00000001"
    assert record["harvest_batch_dir"] == str(batch_dir)
    assert record["harvest_config"] == {}
    # Completed schedules never re-enqueue on later polls.
    assert process_due_batch_schedules(manager, now=now + 10) == []
    assert len(manager.enqueued) == 1


def test_future_schedule_waits_until_cancel_time(tmp_path):
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "RUNNING", index=1)
    manager = FakeManager(store)
    now = time.time()
    schedule_batch_cancel(
        store.store_dir, "study_x", now + 60, _harvest_template(tmp_path),
    )

    assert process_due_batch_schedules(manager, now=now) == []
    assert manager.cancelled_batches == []
    assert manager.enqueued == []
    assert load_batch_schedules(store.store_dir)["study_x"]["status"] == "scheduled"


def test_harvest_waits_for_cancel_to_finish(tmp_path):
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "SUCCESS", index=1)
    _save_run(store, "run_b", "RUNNING", index=2)
    manager = FakeManager(store, drain=True)
    now = time.time()
    schedule_batch_cancel(store.store_dir, "study_x", now - 1, _harvest_template(tmp_path))

    process_due_batch_schedules(manager, now=now)

    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "cancelling"
    assert manager.enqueued == []

    for job_id in ("run_a", "run_b"):
        state = store.get_job_state(job_id) or {}
        state["state"] = "CANCELLED"
        store.save_job_state(job_id, state)
    process_due_batch_schedules(manager, now=now + 1)

    assert len(manager.enqueued) == 1
    assert manager.enqueued[0][1].harvest_job_ids == ("run_a", "run_b")
    assert load_batch_schedules(store.store_dir)["study_x"]["status"] == "done"


def test_worker_batch_cancel_finalizes_unclaimed_pending(tmp_path):
    """PENDING replicas the daemon has not claimed must not strand STOPPING."""
    store_dir = tmp_path / "store"
    client = StoreJobClient(str(store_dir))
    manager = JobManager(str(store_dir), max_parallel_jobs=1)
    ids = []
    for index in (1, 2):
        ws = tmp_path / f"r{index}"
        ws.mkdir()
        ids.append(
            client.enqueue_job(
                "run",
                SupervisorConfig(
                    protocol_path=ws / "protocol.md",
                    workspace=ws,
                ),
                meta={
                    "batch_id": "study_p",
                    "replica_index": index,
                    "replica_count": 2,
                },
            )
        )

    cancelled = manager.cancel_batch("study_p")

    assert set(cancelled) == set(ids)
    for job_id in ids:
        state = manager.store.get_job_state(job_id) or {}
        assert state["state"] == "CANCELLED"
        assert state["cancel_phase"] == "complete"
