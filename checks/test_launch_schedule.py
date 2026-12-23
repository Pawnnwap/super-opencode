"""Scheduled task starts persisted in the job store.

Contract:
- a scheduled start is stored as a control file (never a job record), with
  settings snapshotted and secrets encrypted on disk;
- the worker poll launches the task at the due time: batches provision their
  replicas and enqueue one run each, single tasks run in the original
  workspace; a scheduled cancel attached to the same record is handed to the
  normal cancel scheduler (batch-keyed or job-keyed);
- a terminal record never re-enqueues, failures are surfaced on the record,
  and an interrupted launch is not silently retried.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from services.config.supervisor_config_builder import build_supervisor_config
from services.jobs.batch_schedule import (
    load_batch_schedules,
    process_due_batch_schedules,
)
from services.jobs.job_states import ACTIVE_JOB_STATES
from services.jobs.launch_schedule import (
    _patch_launch_schedule,
    load_launch_schedules,
    parse_launch_at,
    process_due_launch_schedules,
    remove_scheduled_launch,
    schedule_batch_launch,
    update_scheduled_launch,
    validate_launch_at,
)
from services.jobs.state_store import JobStateStore


def _make_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "study_ws"
    ws.mkdir()
    (ws / "protocol.md").write_text(
        "## INPUT\nx\n## TARGET\ny\n## RESTRICTIONS\nz",
        encoding="utf-8",
    )
    return ws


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


class RecordingManager:
    """Store-backed manager double: records enqueues and supports batch cancel."""

    def __init__(self, store_dir):
        self.store = JobStateStore(str(store_dir))
        self.enqueued: list[tuple[str, object, dict]] = []

    def enqueue_job(self, job_type, config, meta=None):
        self.enqueued.append((job_type, config, dict(meta or {})))
        job_id = f"{job_type}_{len(self.enqueued):08x}"
        self.store.save_job_state(
            job_id,
            {
                "type": job_type,
                "state": "PENDING",
                "config": {"workspace": str(config.workspace)},
                **dict(meta or {}),
            },
        )
        return job_id

    def cancel_batch(self, batch_id: str) -> list[str]:
        cancelled: list[str] = []
        for job_id in self.store.list_jobs():
            state = self.store.get_job_state(job_id) or {}
            if (
                state.get("batch_id") == batch_id
                and state.get("state") in ACTIVE_JOB_STATES
            ):
                state["state"] = "CANCELLED"
                self.store.save_job_state(job_id, state)
                cancelled.append(job_id)
        return cancelled

    def cancel_job(self, job_id: str) -> bool:
        state = self.store.get_job_state(job_id) or {}
        if state.get("state") not in ACTIVE_JOB_STATES:
            return False
        state["state"] = "CANCELLED"
        self.store.save_job_state(job_id, state)
        return True


def test_parse_and_validate_launch_at_uses_local_absolute_time():
    raw = "2026-12-18T15:30"
    expected = datetime(2026, 12, 18, 15, 30).timestamp()  # noqa: DTZ001
    assert parse_launch_at(raw) == expected
    assert parse_launch_at(raw.replace("-", "/").replace("T", " ")) == expected
    now = time.time()
    future = datetime.fromtimestamp(now + 600).strftime(  # noqa: DTZ006
        "%Y/%m/%d %H:%M",
    )
    assert validate_launch_at(future, now=now) > now
    past = datetime.fromtimestamp(now - 60).strftime(  # noqa: DTZ006
        "%Y/%m/%d %H:%M",
    )
    for bad in ("", past, "not-a-date"):
        try:
            validate_launch_at(bad, now=now)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad!r} must be rejected")


def test_schedule_launch_encrypts_settings_and_is_not_a_job(tmp_path):
    ws = _make_ws(tmp_path)
    store = JobStateStore(str(tmp_path / "store"))
    launch_at = time.time() + 3600
    record = schedule_batch_launch(
        store.store_dir,
        launch_at,
        workspace=ws,
        replicas=2,
        init_mode="copy",
        session_state=_session_state(ws),
        plan_mode_rounds=2,
        enable_occam_razor=True,
        enable_supervisor_skills=False,
        harvest_config=_harvest_template(ws),
        cancel_at=launch_at + 600,
    )

    schedules = load_launch_schedules(store.store_dir)
    assert set(schedules) == {record["schedule_id"]}
    saved = schedules[record["schedule_id"]]
    assert saved["status"] == "scheduled"
    assert saved["launch_at"] == launch_at
    assert saved["replicas"] == 2
    assert saved["plan_mode_rounds"] == 2
    assert saved["enable_occam_razor"] is True
    assert saved["enable_supervisor_skills"] is False
    assert saved["cancel_at"] == launch_at + 600
    raw = (Path(store.store_dir) / "launch_schedules.json").read_text(
        encoding="utf-8",
    )
    assert "sk-test-secret" not in raw
    # The schedule file is a control file, never listed as a job.
    assert "launch_schedules" not in store.list_jobs()
    assert store.list_jobs() == []


def test_due_batch_launch_provisions_replicas_and_attaches_cancel(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    launch_at = now + 60
    cancel_at = now + 120
    record = schedule_batch_launch(
        store_dir,
        launch_at,
        workspace=ws,
        replicas=2,
        init_mode="copy",
        session_state=_session_state(ws),
        plan_mode_rounds=3,
        harvest_config=_harvest_template(ws),
        harvest_parallel=2,
        cancel_at=cancel_at,
    )
    schedule_id = record["schedule_id"]

    assert process_due_launch_schedules(manager, now=now) == []
    assert manager.enqueued == []

    events = process_due_launch_schedules(manager, now=launch_at + 1)

    assert events
    assert len(manager.enqueued) == 2
    assert [job_type for job_type, _c, _m in manager.enqueued] == ["run", "run"]
    batch_ids = {meta["batch_id"] for _t, _c, meta in manager.enqueued}
    assert len(batch_ids) == 1
    batch_id = next(iter(batch_ids))
    for index, (_t, config, meta) in enumerate(manager.enqueued, start=1):
        assert meta["replica_index"] == index
        assert meta["replica_count"] == 2
        assert config.workspace.parent == tmp_path / "study_ws_studies"
        assert config.workspace.name.startswith(batch_id)
        assert config.plan_mode_rounds == 3
        assert config.openai_api_key == "sk-test-secret"

    saved = load_launch_schedules(store_dir)[schedule_id]
    assert saved["status"] == "done"
    assert saved["batch_id"] == batch_id
    assert saved["job_ids"] == [f"run_{i:08x}" for i in (1, 2)]
    assert saved["session_state"] == {}
    assert saved["harvest_config"] == {}

    # The cancel attached at schedule time became a normal batch schedule.
    cancel_record = load_batch_schedules(store_dir)[batch_id]
    assert cancel_record["status"] == "scheduled"
    assert cancel_record["cancel_at"] == cancel_at
    assert cancel_record["harvest_parallel"] == 2
    assert cancel_record["harvest_config"]["engine"] == "pi"

    # Completed launches never re-enqueue on later polls.
    assert process_due_launch_schedules(manager, now=launch_at + 10) == []
    assert len(manager.enqueued) == 2

    # And the normal cancel processor later cancels + harvests the batch.
    process_due_batch_schedules(manager, now=cancel_at + 1)
    assert load_batch_schedules(store_dir)[batch_id]["status"] == "done"
    assert any(job_type == "harvest" for job_type, _c, _m in manager.enqueued)


def test_due_single_task_launch_runs_in_original_workspace(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    record = schedule_batch_launch(
        store_dir,
        now - 1,
        workspace=ws,
        replicas=1,
        init_mode="copy",
        session_state=_session_state(ws),
        plan_mode_rounds=5,
        enable_occam_razor=True,
        enable_supervisor_skills=False,
    )

    events = process_due_launch_schedules(manager, now=now)

    assert events
    assert len(manager.enqueued) == 1
    job_type, config, meta = manager.enqueued[0]
    assert job_type == "run"
    assert config.workspace == ws
    assert config.plan_mode_rounds == 5
    assert config.enable_occam_razor is True
    assert config.enable_supervisor_skills is False
    assert meta == {}
    assert not (tmp_path / "study_ws_studies").exists()
    saved = load_launch_schedules(store_dir)[record["schedule_id"]]
    assert saved["status"] == "done"
    assert saved["batch_id"] == ""
    assert saved["job_ids"] == ["run_00000001"]
    assert saved["session_state"] == {}


def test_failed_launch_is_recorded_and_clears_secrets(tmp_path):
    ws = tmp_path / "no_protocol"
    ws.mkdir()
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    record = schedule_batch_launch(
        store_dir,
        now - 1,
        workspace=ws,
        replicas=1,
        session_state=_session_state(ws),
    )

    events = process_due_launch_schedules(manager, now=now)

    assert events
    assert manager.enqueued == []
    saved = load_launch_schedules(store_dir)[record["schedule_id"]]
    assert saved["status"] == "failed"
    assert "protocol" in saved["error"].lower()
    assert saved["session_state"] == {}
    assert saved["harvest_config"] == {}
    raw = (Path(store_dir) / "launch_schedules.json").read_text(encoding="utf-8")
    assert "sk-test-secret" not in raw
    assert process_due_launch_schedules(manager, now=now + 10) == []


def test_update_and_remove_refuse_locked_or_missing_records(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    record = schedule_batch_launch(
        store_dir,
        now + 60,
        workspace=ws,
        replicas=1,
        session_state=_session_state(ws),
    )
    schedule_id = record["schedule_id"]

    try:
        update_scheduled_launch(store_dir, "launch_missing", now + 600)
    except TypeError:
        pass
    else:
        raise AssertionError("update without a record must raise")

    updated = update_scheduled_launch(store_dir, schedule_id, now + 600)
    assert updated["launch_at"] == now + 600
    assert updated["status"] == "scheduled"
    assert process_due_launch_schedules(manager, now=now + 100) == []
    assert manager.enqueued == []

    moved_again = update_scheduled_launch(store_dir, schedule_id, now + 700)
    assert moved_again["launch_at"] == now + 700
    events = process_due_launch_schedules(manager, now=now + 800)
    assert events and len(manager.enqueued) == 1

    # A record already launching is locked: edit/remove refuse, and the poll
    # surfaces the interruption rather than retrying a possibly partial launch.
    record2 = schedule_batch_launch(
        store_dir,
        now + 60,
        workspace=ws,
        replicas=1,
        session_state=_session_state(ws),
    )
    second_id = record2["schedule_id"]
    _patch_launch_schedule(store_dir, second_id, status="launching")
    try:
        update_scheduled_launch(store_dir, second_id, now + 700)
    except ValueError:
        pass
    else:
        raise AssertionError("update while launching must raise")
    try:
        remove_scheduled_launch(store_dir, second_id)
    except ValueError:
        pass
    else:
        raise AssertionError("remove while launching must raise")
    events = process_due_launch_schedules(manager, now=now + 800)
    assert any("interrupted" in event for event in events)
    assert load_launch_schedules(store_dir)[second_id]["status"] == "failed"
    assert remove_scheduled_launch(store_dir, second_id) is True
    assert remove_scheduled_launch(store_dir, second_id) is False


def test_update_rejects_start_after_attached_cancel(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    now = time.time()
    record = schedule_batch_launch(
        store_dir,
        now + 60,
        workspace=ws,
        replicas=2,
        session_state=_session_state(ws),
        harvest_config=_harvest_template(ws),
        cancel_at=now + 600,
    )
    try:
        update_scheduled_launch(store_dir, record["schedule_id"], now + 600)
    except ValueError:
        pass
    else:
        raise AssertionError("start at/after the attached cancel must raise")


def test_remove_pending_launch_drops_it_before_execution(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    record = schedule_batch_launch(
        store_dir,
        now - 1,
        workspace=ws,
        replicas=1,
        session_state=_session_state(ws),
    )
    assert remove_scheduled_launch(store_dir, record["schedule_id"]) is True
    assert process_due_launch_schedules(manager, now=now) == []
    assert manager.enqueued == []


def test_scheduled_single_task_cancel_is_job_keyed(tmp_path):
    """A single task takes the same scheduled cancel + auto-harvest as a
    batch; its record lives in the shared schedule file keyed by job id."""
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    manager = RecordingManager(store_dir)
    now = time.time()
    launch_at = now + 60
    cancel_at = now + 120
    record = schedule_batch_launch(
        store_dir,
        launch_at,
        workspace=ws,
        replicas=1,
        session_state=_session_state(ws),
        harvest_config=_harvest_template(ws),
        cancel_at=cancel_at,
    )

    events = process_due_launch_schedules(manager, now=launch_at + 1)

    assert events and len(manager.enqueued) == 1
    job_id = load_launch_schedules(store_dir)[record["schedule_id"]]["job_ids"][0]
    cancel_record = load_batch_schedules(store_dir)[job_id]
    assert cancel_record["job_id"] == job_id
    assert "batch_id" not in cancel_record
    assert cancel_record["status"] == "scheduled"
    assert cancel_record["cancel_at"] == cancel_at
    assert cancel_record["harvest_config"]["engine"] == "pi"

    process_due_batch_schedules(manager, now=cancel_at + 1)
    assert load_batch_schedules(store_dir)[job_id]["status"] == "done"
    harvest = next(
        config for job_type, config, _m in manager.enqueued
        if job_type == "harvest"
    )
    assert harvest.harvest_job_ids == (job_id,)


def test_schedule_launch_validates_cancel_before_start(tmp_path):
    ws = _make_ws(tmp_path)
    store_dir = tmp_path / "store"
    now = time.time()
    try:
        schedule_batch_launch(
            store_dir,
            now + 60,
            workspace=ws,
            replicas=2,
            session_state=_session_state(ws),
            harvest_config=_harvest_template(ws),
            cancel_at=now + 30,
        )
    except ValueError as exc:
        assert "after" in str(exc)
    else:
        raise AssertionError("cancel before start must raise")
