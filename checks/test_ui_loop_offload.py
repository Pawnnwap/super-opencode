"""UI event-loop offload: the 1.5 s/2 s pollers must not block the loop.

A bare HTTP GET of the app once took 50 s while four codex jobs streamed:
the board's 1.5 s timer and the detail page's 2 s tick read job stores
synchronously ON the asyncio event loop, and under the workers' disk/GIL
pressure the loop stalled long enough for every browser websocket to die
("UI loses connection"). These tests pin the wiring that moved that work
onto worker threads (nicegui.run.io_bound) and killed the uncapped
whole-log parse per detail-page navigation.
"""
import asyncio
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _read(*parts: str) -> str:
    return (_REPO.joinpath(*parts)).read_text(encoding="utf-8")


def test_board_refresh_collects_on_a_worker_thread():
    board = _read("services", "webui", "components", "board.py")
    assert "async def refresh" in board
    assert "nicegui_run.io_bound(self._collect)" in board
    # No synchronous store walk remains in a board event handler.
    assert "def refresh_sync" not in board
    assert "async def _show_more_history" in board
    assert "self.refresh_sync()" not in board


def test_board_initialization_yields_to_the_event_loop():
    from services.webui.components.board import JobBoard

    async def scenario():
        board = JobBoard.__new__(JobBoard)
        board._collect_lock = asyncio.Lock()
        rendered = []
        board._render = lambda jobs, incomplete=0: rendered.append((jobs, incomplete))

        def slow_collect():
            time.sleep(0.2)
            return [{"id": "run_slow", "status": {"state": "RUNNING"}}], 0

        board._collect = slow_collect
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while not rendered:
                ticks += 1
                await asyncio.sleep(0.01)

        await asyncio.gather(board.initialize(), heartbeat())
        assert ticks >= 5, "initial board collection blocked the event loop"
        assert rendered[0][0][0]["id"] == "run_slow"

    asyncio.run(scenario())


def test_board_initialization_is_single_flight():
    from services.webui.components.board import JobBoard

    async def scenario():
        board = JobBoard.__new__(JobBoard)
        board._collect_lock = asyncio.Lock()
        board._render = lambda *_args: None
        calls = 0

        def slow_collect():
            nonlocal calls
            calls += 1
            time.sleep(0.1)
            return [], 0

        board._collect = slow_collect
        await asyncio.gather(board.initialize(), board.initialize())
        assert calls == 1

    asyncio.run(scenario())


def test_shell_snapshot_is_collected_off_the_event_loop():
    layout = _read("services", "webui", "layout.py")
    assert "async def render_shell" in layout
    assert "await nicegui_run.io_bound(_store_snapshot" in layout


def test_detail_tick_fetches_off_the_loop():
    screen = _read("services", "webui", "components", "live_screen.py")
    assert "async def tick" in screen
    assert "await nicegui_run.io_bound(" in screen


def test_detail_navigation_does_not_parse_whole_logs():
    # The summary-only lookup moved into the shared launcher, so both pages
    # inherit it by calling render_live_screen rather than by each repeating
    # the call (which is exactly how one page could drift to full logs).
    launch = _read("services", "webui", "launch.py")
    assert "manager.get_job_summary(job_id)" in launch
    assert ".get_job_status(" not in launch
    for page in ("run.py", "harvest.py"):
        src = _read("services", "webui", "pages", page)
        assert "render_live_screen(" in src
        # A mention in a comment is fine; a call is not.
        assert ".get_job_status(" not in src


def test_log_download_is_built_on_demand_not_per_tick():
    panel = _read("services", "webui", "components", "log_panel.py")
    # The button fetches on a worker thread; update() never builds the text.
    assert "async def _download" in panel
    assert "await nicegui_run.io_bound(self._download_text)" in panel
    update_body = panel.split("def update")[1].split("\n    def ")[0]
    assert "_download" not in update_body


def test_board_metrics_keys_match_store_state_vocabulary():
    board = _read("services", "webui", "components", "board.py")
    states = _read("services", "jobs", "job_states.py")
    # Store states are UPPERCASE; lowercase keys silently zeroed every count
    # and the metrics line read "0 active / 0 success" forever. The vocabulary
    # is now single-sourced, so the counts cannot drift from the store.
    assert "ACTIVE_JOB_STATES" in states and "TERMINAL_JOB_STATES" in states
    assert '"RUNNING"' in states
    assert '"RUNNING": 0' not in board  # no re-typed literal table
    assert "ACTIVE_JOB_STATES | TERMINAL_JOB_STATES" in board
    assert ".upper()" in board


def test_shell_reads_the_store_through_one_shared_snapshot():
    """render_shell walks the store three times per page render.

    A live store holds hundreds of summary files (retention prunes payloads
    only) and on 2026-11-13 that walk froze the event loop inside
    render_shell -> active_jobs -> json.load: the websocket dropped, the
    client was deleted, and the page reloaded with every panel collapsed.
    """
    src = _read("services", "webui", "layout.py")
    assert "_SNAPSHOT_TTL" in src
    assert "def _store_snapshot" in src
    # The shell reader must go through the snapshot, not the store. (The
    # second reader, _queue_counts, was removed as an orphan: active_jobs is
    # the one shared "what is active" helper.)
    body = src.split("def active_jobs")[1].split("\ndef ", 1)[0]
    assert "_store_snapshot(" in body, "active_jobs still walks the store"
    assert ".list_jobs()" not in body
    # The detail page's sibling switcher shares it too — off the event loop,
    # like the shell: a batch launch navigates straight to the detail page
    # while its own copies and record writes saturate the disk.
    screen = _read("services", "webui", "components", "live_screen.py")
    switcher = screen.split("def _render_switcher")[1].split("\n    def ", 1)[0]
    assert "io_bound(_store_snapshot" in switcher
    assert ".list_jobs()" not in switcher


def test_page_hands_off_to_connected_before_slow_setup(monkeypatch):
    """The HTTP response must leave before slow page setup starts.

    NiceGUI aborts a page builder that has not yielded within 3 s (the
    /harvest "page took longer than the response_timeout" error). app.py must
    await client.connected() right after installing the theme, so the document
    ships at once and the shell/page stream over the websocket.
    """
    import importlib
    import sys

    import nicegui.core as core
    from nicegui import ui
    from nicegui.testing.user_simulation import user_simulation

    from services.webui import i18n, layout
    from services.webui.pages import harvest

    captured = {}
    real_run = ui.run
    saved_lang = i18n.current()
    monkeypatch.setattr(ui, "run", lambda *_a, **kw: captured.update(kw))
    sys.modules.pop("app", None)
    try:
        app_mod = importlib.import_module("app")
        assert captured, "app.py did not call ui.run"
        # Importing app.py arms startup hooks (death capture, watchdog) that
        # have no business running inside a simulation.
        core.app._startup_handlers.clear()
        monkeypatch.setattr(ui, "run", real_run)
        monkeypatch.setattr(app_mod, "get_job_manager", lambda: object())
        monkeypatch.setattr(layout, "render_startup_banner", lambda: None)

        async def slow_shell(_active, _manager):
            await asyncio.sleep(1.7)
            ui.label("shell-done")

        async def slow_render(job_id=""):
            await asyncio.sleep(1.7)
            ui.label("harvest-body")

        monkeypatch.setattr(layout, "render_shell", slow_shell)
        monkeypatch.setattr(harvest, "render", slow_render)

        async def root():
            ui.page("/harvest")(app_mod.harvest_page)
            ui.label("root")

        async def scenario():
            async with user_simulation(root) as user:
                await user.open("/")
                started = time.perf_counter()
                client = await user.open("/harvest")
                elapsed = time.perf_counter() - started
                assert elapsed < 1.0, (
                    f"response waited {elapsed:.2f}s for slow page setup"
                )
                assert "--sop-accent-fill" in client.head_html, (
                    "theme CSS must be in the initial document"
                )
                await user.should_see("harvest-body", retries=80)
                await user.should_see("shell-done")

        asyncio.run(scenario())
    finally:
        sys.modules.pop("app", None)
        i18n.set_lang(saved_lang)


def _count_active(layout, manager) -> int:
    """A second consumer shape over the snapshot, like render_shell's counts."""
    return sum(
        1
        for row in layout.active_jobs(manager, "run")
        if row.get("state") == "RUNNING"
    )


def test_store_snapshot_is_cached_and_scoped_per_store():
    """The snapshot is reused within the TTL and never leaks between stores."""
    from services.webui import layout

    class CountingStore:
        def __init__(self, rows):
            self.rows = rows
            self.reads = 0

        def list_jobs(self):
            return list(self.rows)

        def get_job_state(self, job_id):
            self.reads += 1
            return self.rows.get(job_id)

    class Manager:
        def __init__(self, store):
            self.store = store

    store = CountingStore({"a": {"type": "run", "state": "RUNNING"}})
    manager = Manager(store)
    layout._snapshots.clear()

    assert len(layout.active_jobs(manager)) == 1
    reads = store.reads
    assert reads == 1
    # Second read inside the TTL must not touch the store again.
    layout.active_jobs(manager)
    _count_active(layout, manager)
    assert store.reads == reads

    # A different store object is its own cache entry, never the old rows.
    other = CountingStore({"b": {"type": "run", "state": "SUCCESS"}})
    assert layout.active_jobs(Manager(other)) == []
    layout._snapshots.clear()


def test_state_cache_skips_reparsing_unchanged_files(tmp_path):
    """A full store walk after the first tick must be stats, not parses.

    Retention prunes log payloads only, so summaries accumulate forever and a
    finished job's summary is immutable. Re-reading all of them every 1.5 s
    was the disk work that froze the loop on 2026-11-13.
    """
    from services.jobs.state_store import JobStateStore

    store = JobStateStore(str(tmp_path))
    for i in range(30):
        store.save_job_state(f"run_{i:03d}", {"state": "SUCCESS", "updated_at": i})

    cache: dict = {}
    first = sum(
        1 for j in store.list_jobs()
        if store.get_job_state_cached(j, cache) is not None
    )
    assert first == 30
    assert len(cache) == 30

    # Identical stamps -> no re-parse. Rewriting one file bumps its stamp.
    import services.jobs.state_store as ss

    parses = {"n": 0}
    real_read = ss.JobStateStore._read_state_file

    def counting_read(self, path):
        parses["n"] += 1
        return real_read(self, path)

    # pylint: disable-next=protected-access
    ss.JobStateStore._read_state_file = counting_read
    try:
        for j in store.list_jobs():
            store.get_job_state_cached(j, cache)
        assert parses["n"] == 0, f"re-parsed {parses['n']} unchanged files"
        store.save_job_state("run_005", {"state": "FAILED", "updated_at": 99})
        store.get_job_state_cached("run_005", cache)
        assert parses["n"] == 0, "rewritten state should use its compact sidecar"
        assert cache["run_005"][1]["state"] == "FAILED"
    finally:
        # pylint: disable-next=protected-access
        ss.JobStateStore._read_state_file = real_read


def test_board_collect_uses_the_state_cache(tmp_path):
    """The 1.5 s board tick must not re-parse every summary."""
    import services.jobs.state_store as ss
    from services.jobs.state_store import JobStateStore
    from services.webui.components.board import JobBoard

    store = JobStateStore(str(tmp_path))
    for i in range(25):
        store.save_job_state(
            f"run_{i:03d}", {"type": "run", "state": "SUCCESS", "updated_at": i},
        )

    class Manager:
        def __init__(self, s):
            self.store = s

        def get_job_summary(self, job_id):
            return self.store.get_job_state(job_id)

    board = JobBoard.__new__(JobBoard)
    board.job_manager = Manager(store)
    board.job_type = "run"
    board._state_cache = {}

    jobs, unreadable = board._collect()
    assert len(jobs) == 25 and unreadable == 0

    parses = {"n": 0}
    real_read = ss.JobStateStore._read_state_file

    def counting_read(self, path):
        parses["n"] += 1
        return real_read(self, path)

    # pylint: disable-next=protected-access
    ss.JobStateStore._read_state_file = counting_read
    try:
        jobs, _ = board._collect()
        assert len(jobs) == 25
        assert parses["n"] == 0, (
            f"board tick re-parsed {parses['n']} unchanged summaries"
        )
    finally:
        # pylint: disable-next=protected-access
        ss.JobStateStore._read_state_file = real_read
