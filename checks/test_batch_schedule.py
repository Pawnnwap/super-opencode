"""Scheduled batch cancel + automatic harvest.

Contract:
- the optional cancel time is an absolute local datetime, persisted in the
  job store (not in the browser page);
- the worker poll cancels every still-active replica through ``cancel_batch``
  and, once every replica is terminal, enqueues harvest job(s) covering the
  whole batch regardless of each replica's final state (one job per parallel
  group when the snapshot asked for n > 1 harvesters);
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
    _patch_schedule,
    load_batch_schedules,
    parse_cancel_at,
    process_due_batch_schedules,
    remove_batch_schedule,
    schedule_batch_cancel,
    schedule_job_cancel,
    update_batch_cancel,
    validate_cancel_at,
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
        self.cancelled_jobs: list[str] = []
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

    def cancel_job(self, job_id: str) -> bool:
        state = self.store.get_job_state(job_id) or {}
        if state.get("state") not in ACTIVE_JOB_STATES:
            return False
        state["state"] = "STOPPING" if self.drain else "CANCELLED"
        self.store.save_job_state(job_id, state)
        self.cancelled_jobs.append(job_id)
        return True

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
    assert record["harvest_job_ids"] == ["harvest_00000001"]
    assert record["harvest_batch_dirs"] == [str(batch_dir)]
    assert record["harvest_config"] == {}
    # Completed schedules never re-enqueue on later polls.
    assert process_due_batch_schedules(manager, now=now + 10) == []
    assert len(manager.enqueued) == 1


def test_due_job_schedule_cancels_and_harvests_a_single_run(tmp_path):
    """A standalone run's scheduled cancel cancels that one job and harvests
    it — the same contract as a batch, keyed by job id."""
    store = JobStateStore(str(tmp_path / "store"))
    store.save_job_state(
        "run_single",
        {
            "type": "run",
            "state": "RUNNING",
            "config": {"workspace": str(tmp_path / "ws")},
        },
    )
    manager = FakeManager(store)
    now = time.time()
    record = schedule_job_cancel(
        store.store_dir,
        "run_single",
        now - 1,
        _harvest_template(tmp_path),
    )
    assert record["job_id"] == "run_single"
    assert "batch_id" not in record

    events = process_due_batch_schedules(manager, now=now)

    assert events
    assert manager.cancelled_jobs == ["run_single"]
    assert len(manager.enqueued) == 1
    job_type, config = manager.enqueued[0]
    assert job_type == "harvest"
    assert config.harvest_job_ids == ("run_single",)
    saved = load_batch_schedules(store.store_dir)["run_single"]
    assert saved["status"] == "done"
    assert saved["job_id"] == "run_single"


def test_parallel_harvesters_split_the_batch(tmp_path):
    """The scheduled harvest reuses the Harvester page's parallel number:
    members are dealt round-robin over n harvest jobs, each with its own
    fresh folder, exactly like the manual launch does."""
    store = JobStateStore(str(tmp_path / "store"))
    for index, state in (
        (1, "SUCCESS"), (2, "SUCCESS"), (3, "CANCELLED"), (4, "BLOCKED"),
    ):
        _save_run(store, f"run_{index}", state, index=index)
    manager = FakeManager(store)
    now = time.time()
    schedule_batch_cancel(
        store.store_dir,
        "study_x",
        now - 1,
        _harvest_template(tmp_path),
        harvest_parallel=2,
    )

    process_due_batch_schedules(manager, now=now)

    assert len(manager.enqueued) == 2
    groups = [config.harvest_job_ids for _job_type, config in manager.enqueued]
    assert groups == [("run_1", "run_3"), ("run_2", "run_4")]
    assert len({config.harvest_dir for _t, config in manager.enqueued}) == 2
    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "done"
    assert len(record["harvest_job_ids"]) == 2
    assert len(record["harvest_batch_dirs"]) == 2


def test_validate_cancel_at_rejects_past_and_garbage():
    """The launch form and the board dialog share this gate."""
    now = time.time()
    future = datetime.fromtimestamp(now + 600).strftime("%Y/%m/%d %H:%M")
    assert validate_cancel_at(future, now=now) > now
    past = datetime.fromtimestamp(now - 60).strftime("%Y/%m/%d %H:%M")
    for bad in ("", past, "not-a-date"):
        try:
            validate_cancel_at(bad, now=now)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad!r} must be rejected")


def test_update_batch_cancel_moves_a_scheduled_batch(tmp_path):
    """A running batch's cancel time stays editable: the record is moved,
    every other field (harvest snapshot) survives, and the worker now fires
    at the new time."""
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "RUNNING", index=1)
    manager = FakeManager(store)
    now = time.time()
    schedule_batch_cancel(
        store.store_dir, "study_x", now + 3600, _harvest_template(tmp_path),
    )

    updated = update_batch_cancel(store.store_dir, "study_x", now + 7200)

    assert updated["cancel_at"] == now + 7200
    assert updated["status"] == "scheduled"
    assert updated["harvest_config"]["engine"] == "pi"
    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["cancel_at"] == now + 7200
    # The new time governs the poll: not yet due, then due exactly at it.
    assert process_due_batch_schedules(manager, now=now + 3600) == []
    events = process_due_batch_schedules(manager, now=now + 7300)
    assert events and manager.cancelled_batches == ["study_x"]


def test_update_and_remove_refuse_non_editable_records(tmp_path):
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "RUNNING", index=1)
    now = time.time()

    # A batch that never had a schedule cannot be "updated"; that is a
    # caller bug (TypeError), unlike the editable-state guard (ValueError).
    try:
        update_batch_cancel(store.store_dir, "study_x", now + 60)
    except TypeError:
        pass
    else:
        raise AssertionError("update without a schedule must raise")
    assert load_batch_schedules(store.store_dir) == {}

    # Once the cancel has begun, the time cannot move and the record cannot
    # be removed (the automatic harvest still has to follow it).
    schedule_batch_cancel(store.store_dir, "study_x", now - 1, {})
    # drain=True leaves the member STOPPING, so the record stays "cancelling".
    manager = FakeManager(store, drain=True)
    process_due_batch_schedules(manager, now=now)
    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "cancelling"
    try:
        update_batch_cancel(store.store_dir, "study_x", now + 600)
    except ValueError:
        pass
    else:
        raise AssertionError("update while cancelling must raise")
    try:
        remove_batch_schedule(store.store_dir, "study_x")
    except ValueError:
        pass
    else:
        raise AssertionError("remove while cancelling must raise")
    # A failed record stays removable so the file does not grow forever.
    # Persist the failed state through the store; editing the loaded copy
    # only would leave "scheduled" on disk and test the wrong branch.
    schedule_batch_cancel(store.store_dir, "study_y", now + 60, {})
    _patch_schedule(store.store_dir, "study_y", status="failed")
    assert load_batch_schedules(store.store_dir)["study_y"]["status"] == "failed"
    assert remove_batch_schedule(store.store_dir, "study_y") is True


def test_schedule_cancel_refuses_to_replace_a_cancelling_record(tmp_path):
    """An in-flight cancel owns the record: replacing it would lose the
    automatic harvest that follows the cancel."""
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "RUNNING", index=1)
    now = time.time()
    schedule_batch_cancel(store.store_dir, "study_x", now - 1, {})
    manager = FakeManager(store, drain=True)
    process_due_batch_schedules(manager, now=now)
    assert load_batch_schedules(store.store_dir)["study_x"]["status"] == "cancelling"

    try:
        schedule_batch_cancel(store.store_dir, "study_x", now + 600, {})
    except ValueError:
        pass
    else:
        raise AssertionError("replacing an in-flight cancel must raise")
    record = load_batch_schedules(store.store_dir)["study_x"]
    assert record["status"] == "cancelling"
    assert record["cancel_at"] == now - 1


def test_remove_batch_schedule_drops_a_scheduled_batch(tmp_path):
    """Remove = let the batch run on: no cancel, no automatic harvest."""
    store = JobStateStore(str(tmp_path / "store"))
    _save_run(store, "run_a", "RUNNING", index=1)
    manager = FakeManager(store)
    now = time.time()
    schedule_batch_cancel(store.store_dir, "study_x", now - 1, {})

    assert remove_batch_schedule(store.store_dir, "study_x") is True
    assert remove_batch_schedule(store.store_dir, "study_x") is False
    assert load_batch_schedules(store.store_dir) == {}
    assert process_due_batch_schedules(manager, now=now) == []
    assert manager.cancelled_batches == []
    assert manager.enqueued == []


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
