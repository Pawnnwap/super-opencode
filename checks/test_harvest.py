"""Harvester: selection helpers, clean folder layout, fallbacks, dispatch.

The contract under test:
- string auto-match sees id / workspace / batch / final report;
- every batch folder is fresh (two launches in one second never share one);
- every selected run leaves report.md + run.json, and a harvest.md even when
  the agent fails;
- the root INDEX.md always exists; HARVEST.md appears when a summary exists;
- a run that is no longer finished is skipped, not harvested;
- harvest jobs carry the harvester page's own engine/model, never the
  Protocol Wizard's engine/model or any judge/reasoning field;
- JobManager dispatches the "harvest" job type to HarvestLoop.
"""

from __future__ import annotations

import time
from pathlib import Path

from services.jobs import harvest as hv
from services.jobs import harvest_loop as hl
from services.jobs import job_manager as jm
from services.jobs.harvest_loop import HarvestLoop
from services.jobs.job_manager import JobManager
from services.jobs.state_store import JobStateStore
from supervisor.security.access_policy import AccessPolicy
from supervisor.utils.config import SupervisorConfig


def _run_state(workspace: Path, state: str = "SUCCESS", report: str = "") -> dict:
    return {
        "type": "run",
        "state": state,
        "config": {"workspace": str(workspace), "engine": "codex"},
        "report": report,
        "updated_at": time.time(),
    }


def _make_store(tmp_path: Path, states: dict[str, dict]) -> JobStateStore:
    store = JobStateStore(str(tmp_path / "store"))
    for job_id, state in states.items():
        store.save_job_state(job_id, state)
    return store


def _harvest_config(tmp_path: Path, job_ids: list[str], batch: Path | None = None):
    batch = batch or (tmp_path / "harvest")
    batch.mkdir(parents=True, exist_ok=True)
    return SupervisorConfig(
        protocol_path=batch / "protocol.md",
        workspace=batch,
        engine="codex",
        harvest_job_ids=tuple(job_ids),
        harvest_prompt="Extract the best arm and its evidence.",
        harvest_dir=str(batch),
        timeout=5,
    )


def _output_path(prompt: str) -> Path:
    """The output file named by the prompt's output contract."""
    lines = prompt.splitlines()
    for index, line in enumerate(lines):
        if "write" in line.lower() and "exactly" in line.lower():
            for following in lines[index + 1:]:
                if following.strip():
                    return Path(following.strip().strip("`"))
    raise AssertionError(f"prompt has no output contract:\n{prompt}")


class FakeRunner:
    """Writes the contracted markdown file (or nothing) and reports prose."""

    def __init__(self, write: bool = True, prose: str = "agent prose"):
        self.write = write
        self.prose = prose
        self.stopped = False

    def start(self, prompt: str):
        if self.write:
            target = _output_path(prompt)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# Fake harvest\n\nresult\n", encoding="utf-8")
        yield {"level": "info", "msg": "fake agent"}

    def read_prose(self) -> str:
        return self.prose

    def stop(self) -> None:
        self.stopped = True


def _patch_runner(monkeypatch, runner: FakeRunner | None = None):
    runner = runner or FakeRunner()
    monkeypatch.setattr(hl, "create_runner", lambda _config: runner)
    return runner


# --------------------------------------------------------------- helpers -- #


def test_match_searches_id_workspace_batch_and_report(tmp_path):
    state = _run_state(tmp_path / "study_climax", report="best arm: 9/10")
    state["batch_id"] = "acad1103_1r25"
    haystack = hv.search_text("run_aaaa1111", state)

    assert hv.match_query("climax", haystack)
    assert hv.match_query("9/10", haystack)
    assert hv.match_query("acad1103", haystack)
    assert hv.match_query("RUN_AAAA", haystack)
    assert hv.match_query("", haystack)
    assert not hv.match_query("definitely-absent", haystack)


def test_batch_folder_is_always_fresh(tmp_path):
    first = hv.make_batch_dir(tmp_path, now=1_700_000_000)
    second = hv.make_batch_dir(tmp_path, now=1_700_000_000)

    assert first.parent == tmp_path
    assert second.parent == tmp_path
    assert first != second
    assert first.is_dir() and second.is_dir()


def test_slug_names_the_workspace_and_job(tmp_path):
    state = _run_state(tmp_path / "study 2026/11")
    slug = hv.run_slug("run_aaaa1111", state)

    assert slug.endswith("__run_aaaa1111")
    assert "/" not in slug and " " not in slug


def test_collected_runs_reads_the_per_run_folders(tmp_path):
    """The reverse link a history card shows: run id -> its harvest folder.

    Selected-but-skipped runs (a RUNNING run, a dead workspace) never got a
    folder, so they must NOT be marked; a collision-suffixed "-2" folder and a
    second harvest of the same run both still resolve.
    """
    old = tmp_path / "harvest_20261110_120000"
    new = tmp_path / "harvest_20261112_090000"
    for batch in (old, new):
        batch.mkdir()
    (old / "study_a__run_aaaa1111").mkdir()
    (old / "study_b__run_bbbb2222").mkdir()
    (new / "study_a__run_aaaa1111").mkdir()  # harvested again, later batch
    (new / "study_c__run_cccc3333-2").mkdir()  # unique_child collision suffix
    (new / "INDEX.md").write_text("# index\n", encoding="utf-8")

    found = hv.collected_runs([old, new, tmp_path / "missing"])

    assert set(found) == {"run_aaaa1111", "run_bbbb2222", "run_cccc3333"}
    assert found["run_aaaa1111"].startswith(str(new)), (
        "the later harvest batch must win"
    )


def test_collected_runs_sees_folders_a_live_harvest_adds(tmp_path):
    """No mtime cache: NTFS does not reliably bump a dir's mtime on mkdir
    (measured 2026-11-19), so the board's next tick must rescan."""
    batch = tmp_path / "harvest_20261112_090000"
    batch.mkdir()
    (batch / "study_a__run_aaaa1111").mkdir()
    assert set(hv.collected_runs([batch])) == {"run_aaaa1111"}

    (batch / "study_b__run_bbbb2222").mkdir()
    assert set(hv.collected_runs([batch])) == {"run_aaaa1111", "run_bbbb2222"}


def test_scan_reports_folders_the_mark_could_not_use(tmp_path):
    """A moved or deleted location must not read as "never collected"."""
    batch = tmp_path / "harvest_20261112_090000"
    batch.mkdir()
    (batch / "study_a__run_aaaa1111").mkdir()
    workspace = tmp_path / "study_workspace"
    workspace.mkdir()
    (workspace / "study_b__run_bbbb2222").mkdir()  # would be a false mark

    found, problems = hv.scan_harvest_dirs([batch, workspace, tmp_path / "gone"])

    assert set(found) == {"run_aaaa1111"}
    assert len(problems) == 2
    assert any("not a harvest batch folder" in problem for problem in problems)
    assert any("gone" in problem for problem in problems)


def test_same_batch_name_in_two_locations_never_flips(tmp_path):
    """Equal batch names tie-break on the full path, not the set's hash order."""
    first = tmp_path / "loc_a" / "harvest_20261112_090000"
    second = tmp_path / "loc_b" / "harvest_20261112_090000"
    for batch in (first, second):
        batch.mkdir(parents=True)
        (batch / "study_a__run_aaaa1111").mkdir()

    forward, problems = hv.scan_harvest_dirs([first, second])
    backward, _ = hv.scan_harvest_dirs([second, first])

    assert problems == []
    assert forward == backward
    assert forward["run_aaaa1111"].startswith(str(second))


def test_page_reports_harvest_folders_it_could_not_use(tmp_path):
    from types import SimpleNamespace

    from services.webui.pages.harvest import _load_runs_and_problems

    store = _make_store(
        tmp_path,
        {
            "run_aaaa1111": _run_state(tmp_path / "study_a"),
            "harvest_x": {
                "type": "harvest",
                "state": "SUCCESS",
                "config": {"harvest_dir": str(tmp_path / "harvest_20261112_090000")},
                "updated_at": time.time(),
            },
        },
    )

    runs, problems = _load_runs_and_problems(SimpleNamespace(store=store))

    assert [run["id"] for run in runs] == ["run_aaaa1111"]
    assert runs[0]["harvest_dir"] == ""
    assert problems and "harvest_20261112_090000" in problems[0]


def test_harvest_batch_dir_prefers_the_explicit_folder(tmp_path):
    """Both the run board and the harvester page mark from this one field."""
    assert hv.harvest_batch_dir(
        {"config": {"harvest_dir": "D:/batch", "workspace": "D:/other"}},
    ) == "D:/batch"
    # Records without harvest_dir ran inside their batch folder.
    assert hv.harvest_batch_dir({"config": {"workspace": "D:/batch"}}) == "D:/batch"
    assert hv.harvest_batch_dir({}) == ""


def test_harvester_selection_marks_runs_already_harvested(tmp_path):
    """The page's list carries the same reverse link the run board's cards do.

    A run with a per-run folder in any harvest batch is marked; one that was
    never collected is not, and the batch folder joins its search haystack.
    """
    from types import SimpleNamespace

    from services.webui.pages.harvest import _load_runs

    batch = tmp_path / "harvest_20261112_090000"
    batch.mkdir()
    (batch / "study_a__run_aaaa1111").mkdir()
    store = _make_store(
        tmp_path,
        {
            "run_aaaa1111": _run_state(tmp_path / "study_a"),
            "run_bbbb2222": _run_state(tmp_path / "study_b"),
            "harvest_x": {
                "type": "harvest",
                "state": "SUCCESS",
                "config": {"harvest_dir": str(batch)},
                "updated_at": time.time(),
            },
        },
    )

    runs = _load_runs(SimpleNamespace(store=store))
    marks = {run["id"]: run["harvest_dir"] for run in runs}

    assert set(marks) == {"run_aaaa1111", "run_bbbb2222"}, (
        "harvest records are batches, never selection rows"
    )
    assert marks["run_aaaa1111"].startswith(str(batch))
    assert marks["run_bbbb2222"] == ""
    harvested = next(r for r in runs if r["id"] == "run_aaaa1111")
    assert str(batch).lower() in harvested["search"]


def test_parallel_launch_enqueues_one_harvester_per_group(tmp_path, monkeypatch):
    """n parallel deals the selection over n harvest jobs, one folder each.

    The groups must be disjoint and cover the selection (every run is
    harvested exactly once), and no two harvesters may share a batch folder -
    they would overwrite each other's INDEX.md / HARVEST.md.
    """
    from types import SimpleNamespace

    from services.webui.pages import harvest as page

    monkeypatch.setattr(page, "save_and_apply_settings", lambda: None)
    monkeypatch.setattr(page, "sync_max_parallel_jobs", lambda: None)
    enqueued: list[tuple[str, object]] = []

    def enqueue_job(job_type, config):
        enqueued.append((job_type, config))
        return f"harvest_{len(enqueued):08x}"

    selected = ("run_a", "run_b", "run_c", "run_d", "run_e")
    job_ids, batches, error = page.HarvesterPanel._enqueue_batch(
        SimpleNamespace(manager=SimpleNamespace(enqueue_job=enqueue_job)),
        page._split_for_parallel(selected, 2),
        str(tmp_path),
        "focus",
    )

    assert error is None
    assert len(job_ids) == 2
    assert [tuple(config.harvest_job_ids) for _t, config in enqueued] == [
        ("run_a", "run_c", "run_e"),
        ("run_b", "run_d"),
    ]
    assert len(set(batches)) == 2, "each harvester needs its own batch folder"
    for (_job_type, config), batch in zip(enqueued, batches):
        assert Path(config.harvest_dir) == batch == Path(config.workspace)
        assert batch.is_dir()
    # More harvesters than runs is capped: an empty group cannot be harvested.
    assert page._split_for_parallel(("run_a", "run_b"), 9) == [
        ("run_a",), ("run_b",),
    ]
    assert page._split_for_parallel(("run_a", "run_b"), 1) == [("run_a", "run_b")]


def test_harvest_launch_uses_page_engine_model_not_wizard(tmp_path, monkeypatch):
    """The harvester page configures its own engine/model, not the wizard's.

    A harvest is a single agent pass per run — no supervisor/judge loop — so
    the job config carries the page's engine and model, and every judge and
    reasoning field is cleared instead of inherited from the Protocol Wizard.
    """
    from types import SimpleNamespace

    from services.webui.pages import harvest as page
    from services.webui.state import app_state

    monkeypatch.setattr(page, "save_and_apply_settings", lambda: None)
    monkeypatch.setattr(page, "sync_max_parallel_jobs", lambda: None)
    enqueued: list = []

    def enqueue_job(job_type, config):
        enqueued.append(config)
        return f"harvest_{len(enqueued):08x}"

    for key, value in {
        # Protocol Wizard values that must NOT leak into the harvest.
        "engine": "codex",
        "opencode_model": "wizard/agent-model",
        "opencode_model_backup": "wizard/backup-model",
        "supervisor_model": "wizard/judge-model",
        "supervisor_model_backup": "wizard/judge-backup",
        "supervisor_reasoning": "high",
        "agent_reasoning": "high",
        # The harvester page's own settings.
        "harvest_engine": "pi",
        "harvest_model": "prov/harvest-model",
    }.items():
        monkeypatch.setitem(app_state.values, key, value)

    job_ids, batches, error = page.HarvesterPanel._enqueue_batch(
        SimpleNamespace(manager=SimpleNamespace(enqueue_job=enqueue_job)),
        [("run_a",)],
        str(tmp_path),
        "focus",
    )

    assert error is None
    (config,) = enqueued
    assert config.engine == "pi"
    assert config.opencode_model == "prov/harvest-model"
    assert config.opencode_model_backup is None
    assert config.supervisor_model == ""
    assert not config.supervisor_model_backup
    assert config.supervisor_reasoning == ""
    assert config.agent_reasoning == ""


def test_report_prefers_state_then_workspace_file(tmp_path):
    workspace = tmp_path / "study"
    workspace.mkdir()
    (workspace / "blocked_report.md").write_text("from disk\n", encoding="utf-8")

    assert hv.run_report(_run_state(workspace, report="from state\n")) == "from state\n"
    assert hv.run_report(_run_state(workspace)) == "from disk\n"


def test_config_builder_and_state_round_trip_harvest_fields(tmp_path):
    from services.config.settings import DEFAULTS
    from services.config.supervisor_config_builder import build_supervisor_config

    batch = tmp_path / "harvest"
    batch.mkdir()
    config = build_supervisor_config(
        DEFAULTS,
        protocol_path=batch / "protocol.md",
        workspace=batch,
        harvest_job_ids=("run_a", "run_b"),
        harvest_prompt="focus",
        harvest_dir=str(batch),
    )
    assert config.harvest_job_ids == ("run_a", "run_b")
    assert config.harvest_prompt == "focus"
    assert config.to_state_dict()["harvest_job_ids"] == ["run_a", "run_b"]

    manager = JobManager(store_dir=str(tmp_path / "store2"), max_parallel_jobs=1)
    manager.store.save_job_state(
        "harvest_cccc3333",
        {"type": "harvest", "state": "PENDING", "config": config.to_state_dict()},
    )
    restored = manager.config_from_state("harvest_cccc3333")
    assert restored is not None
    assert restored.harvest_job_ids == ("run_a", "run_b")
    assert restored.harvest_dir == str(batch)


# ------------------------------------------------------------------ loop -- #


def test_loop_writes_clean_folders_and_batch_summary(tmp_path, monkeypatch):
    ws_a = tmp_path / "study_a"
    ws_b = tmp_path / "study_b"
    ws_a.mkdir()
    ws_b.mkdir()
    store = _make_store(
        tmp_path,
        {
            "run_aaaa1111": _run_state(ws_a, report="# A report\n"),
            "run_bbbb2222": _run_state(ws_b, "BLOCKED", report="# B report\n"),
        },
    )
    _patch_runner(monkeypatch)
    config = _harvest_config(tmp_path, ["run_aaaa1111", "run_bbbb2222"])
    batch = Path(config.harvest_dir)

    events = list(HarvestLoop(config, store=store).run_streaming())

    folders = sorted(path for path in batch.iterdir() if path.is_dir())
    assert len(folders) == 2
    for folder in folders:
        assert (folder / "report.md").is_file()
        assert (folder / "run.json").is_file()
        assert (folder / "harvest.md").read_text(encoding="utf-8").startswith(
            "# Fake harvest",
        )
    index = (batch / "INDEX.md").read_text(encoding="utf-8")
    assert "run_aaaa1111" in index and "run_bbbb2222" in index
    assert (batch / "HARVEST.md").is_file()
    assert any(event.get("level") == "report" for event in events)
    assert events[-1]["level"] == "success"


def test_single_run_copies_harvest_as_batch_summary(tmp_path, monkeypatch):
    workspace = tmp_path / "study"
    workspace.mkdir()
    store = _make_store(tmp_path, {"run_aaaa1111": _run_state(workspace)})
    _patch_runner(monkeypatch)
    config = _harvest_config(tmp_path, ["run_aaaa1111"])
    batch = Path(config.harvest_dir)

    list(HarvestLoop(config, store=store).run_streaming())

    assert (batch / "HARVEST.md").read_text(encoding="utf-8").startswith(
        "# Fake harvest",
    )


def test_agent_failure_leaves_a_fallback_note(tmp_path, monkeypatch):
    workspace = tmp_path / "study"
    workspace.mkdir()
    store = _make_store(tmp_path, {"run_aaaa1111": _run_state(workspace)})
    _patch_runner(monkeypatch, FakeRunner(write=False, prose="nothing written"))
    config = _harvest_config(tmp_path, ["run_aaaa1111"])
    batch = Path(config.harvest_dir)

    events = list(HarvestLoop(config, store=store).run_streaming())

    folder = next(path for path in batch.iterdir() if path.is_dir())
    fallback = (folder / "harvest.md").read_text(encoding="utf-8")
    assert fallback.startswith("# Harvest fallback")
    assert "nothing written" in fallback
    assert (batch / "INDEX.md").is_file()
    assert events[-1]["level"] == "error"
    assert not any(event.get("level") == "success" for event in events)


def test_unfinished_run_is_skipped(tmp_path, monkeypatch):
    workspace = tmp_path / "study"
    workspace.mkdir()
    store = _make_store(
        tmp_path, {"run_aaaa1111": _run_state(workspace, state="RUNNING")},
    )
    _patch_runner(monkeypatch)
    config = _harvest_config(tmp_path, ["run_aaaa1111"])
    batch = Path(config.harvest_dir)

    events = list(HarvestLoop(config, store=store).run_streaming())

    assert not any(path.is_dir() for path in batch.iterdir())
    assert any("not finished" in event.get("msg", "") for event in events)
    assert events[-1]["level"] == "error"


def _capture_turn_configs(monkeypatch) -> list:
    """Record the per-turn configs; skip the native gate install side effects."""
    captured: list = []
    monkeypatch.setattr(
        hl, "create_runner",
        lambda config: (captured.append(config), FakeRunner())[1],
    )
    monkeypatch.setattr(
        HarvestLoop, "_install_access_guard", staticmethod(lambda *_a, **_k: None),
    )
    return captured


def test_agent_turn_writes_in_the_run_folder_only(tmp_path, monkeypatch):
    """The turn's cwd is the folder the prompt names, and the source run is
    readable through a default read-only whitelist entry (2026-11-12: the
    source workspace was the cwd, so every harvest.md write was denied)."""
    workspace = tmp_path / "study"
    workspace.mkdir()
    (workspace / "indicator.py").write_text("# arm\n", encoding="utf-8")
    store = _make_store(tmp_path, {"run_aaaa1111": _run_state(workspace)})
    captured = _capture_turn_configs(monkeypatch)
    config = _harvest_config(tmp_path, ["run_aaaa1111"])
    batch = Path(config.harvest_dir)

    list(HarvestLoop(config, store=store).run_streaming())

    folder = next(path for path in batch.iterdir() if path.is_dir())
    run_config = captured[0]
    policy = AccessPolicy.from_config(run_config)
    assert run_config.workspace == folder
    assert policy.is_writable(folder / "harvest.md")
    assert not policy.is_writable(workspace / "harvest.md")
    assert policy.is_readable(workspace / "indicator.py")


def test_batch_summary_turn_runs_in_the_harvest_folder(tmp_path, monkeypatch):
    ws_a = tmp_path / "study_a"
    ws_b = tmp_path / "study_b"
    ws_a.mkdir()
    ws_b.mkdir()
    store = _make_store(
        tmp_path,
        {
            "run_aaaa1111": _run_state(ws_a),
            "run_bbbb2222": _run_state(ws_b),
        },
    )
    captured = _capture_turn_configs(monkeypatch)
    config = _harvest_config(tmp_path, ["run_aaaa1111", "run_bbbb2222"])
    batch = Path(config.harvest_dir)

    list(HarvestLoop(config, store=store).run_streaming())

    assert len(captured) == 3  # two runs + the batch summary
    assert captured[-1].workspace == batch
    assert {str(root) for root in captured[-1].access_whitelist} >= {
        str(ws_a), str(ws_b),
    }


# -------------------------------------------------------------- dispatch -- #


class StubHarvest:
    def __init__(self, config, store=None):
        self.config = config
        self.runner = None

    def request_stop(self) -> None:
        pass

    def run_streaming(self):
        yield {"level": "info", "msg": "stub harvest"}
        yield {"level": "report", "msg": "# Stub index"}
        yield {"level": "success", "msg": "done"}


def _wait_terminal(manager, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = manager.get_job_summary(job_id) or {}
        if state.get("state") in {"SUCCESS", "FAILED", "CANCELLED", "BLOCKED"}:
            return state
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not reach a terminal state")


def test_job_manager_dispatches_harvest_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "HarvestLoop", StubHarvest)
    manager = JobManager(store_dir=str(tmp_path / "store"), max_parallel_jobs=1)
    config = _harvest_config(tmp_path, ["run_aaaa1111"])

    job_id = manager.enqueue_job("harvest", config)
    final = _wait_terminal(manager, job_id)

    assert final["type"] == "harvest"
    assert final["state"] == "SUCCESS"
    assert final["report"] == "# Stub index"
    assert final["config"]["harvest_job_ids"] == ["run_aaaa1111"]
    assert final["config"]["harvest_dir"] == config.harvest_dir
