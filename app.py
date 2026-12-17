"""app.py — opencode Supervisor UI (NiceGUI).

Run with: python app.py   (serves http://127.0.0.1:8501)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from nicegui import app, core, ui

from services.config.settings import sanitize_proxy_env
from services.jobs.job_states import JOB_STORE_DIR
from services.jobs.state_store import validate_job_id
from services.runtime import death_capture
from services.runtime.log_paths import log_path
from services.webui import error_net, i18n, layout, startup
from services.webui.jobs import get_job_manager
from services.webui.security import LocalUIAuth, LocalUIAuthMiddleware
from services.webui.state import app_state
from supervisor.security.redaction import install_log_redaction, redact_text

# The persisted language must be active before the first page renders; the
# switcher later updates it live and reloads the browser page.
i18n.install(app_state.get("ui_lang"))

# The UI also builds openai clients (wizard, protocol builder, connectivity
# probes); a bracketed IPv6 NO_PROXY entry makes httpx2 raise on construction.
sanitize_proxy_env()

_UI_PORT = 8501


def _resolve_ui_port(default: int = _UI_PORT) -> int:
    """Listening port: SOP_APP_PORT, then .job_store/ports.json, then 8501.

    start_suprun.ps1 accepts -AppPort, writes it to ports.json and waits for
    readiness on THAT port; the guardian reads the same file. A hard-coded
    constant here made a custom -AppPort bind 8501 while both waiters polled
    the custom port - the stack never reported ready and the guardian kept
    relaunching it.
    """
    env = (os.environ.get("SOP_APP_PORT") or "").strip()
    if env.isdigit():
        return int(env)
    try:
        data = json.loads(
            (Path(JOB_STORE_DIR) / "ports.json").read_text(encoding="utf-8-sig"),
        )
        port = int(data["app"])
    except (OSError, ValueError, KeyError, TypeError):
        return default
    return port if 0 < port < 65536 else default


# Serving loop. uvicorn >= 0.36 forces ProactorEventLoop (IOCP) on Windows
# through its loop factory, ignoring the policy; `loop="none"` defers to the
# policy set below. A wedged IOCP completion port once silently stopped ALL
# socket serving (2026-11-01: accepts and receives never completed, the loop
# idled on, worker threads kept running, and nothing reached the log). The
# selector loop has no IOCP, and this app spawns no loop-level subprocesses,
# so nothing needs the proactor.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Engine.IO 4.14 turns a websocket disconnect into an empty request and then
# crashes on REQUEST_METHOD; feed back a complete, self-consistent GET environ
# so its version check rejects it cleanly (no session is created, and the
# ASGI callables are available if it decides to respond).
_original_translate_request = core.sio.eio._async["translate_request"]


async def _translate_request_without_disconnect(scope, receive, send):
    environ = await _original_translate_request(scope, receive, send)
    if environ:
        return environ
    return {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/",
        "QUERY_STRING": "",
        "RAW_URI": "/",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "asgi.receive": receive,
        "asgi.send": send,
        "asgi.scope": scope,
    }


core.sio.eio._async["translate_request"] = _translate_request_without_disconnect

# Watchdog: a dead UI used to leave no trace in the log, so "loop frozen"
# could not be told apart from "socket serving dead". The thread now probes
# loop responsiveness every 10s and keeps the ui.lock death clock; serving
# health and revival belong to the task-owned soprun_watchdog. The old
# in-process HTTP probe was redundant with it and never repaired anything -
# and every probe rendered a full page, churning one "client deleted" line
# into ui.lifecycle per probe (that churn WAS the noise floor of this log).
_watchdog: dict = {}
log = logging.getLogger("ui.watchdog")
lifecycle_log = logging.getLogger("ui.lifecycle")

# Liveness clock for the whole UI process: the watchdog thread touches it
# every 10s, so after a silent death its mtime is the exact time of death -
# the same trick as .job_store/worker.lock for the worker daemon. It is the
# only fine-grained clock for a kill that takes the cmd wrappers too (no
# exitcode sentinel). Not a *.json file: the job store globs those as jobs.
_UI_LOCK = Path(JOB_STORE_DIR) / "ui.lock"
_UI_AUTH = LocalUIAuth(
    Path(JOB_STORE_DIR) / "ui.token",
    Path(JOB_STORE_DIR) / "ui.storage_secret",
)
if app.middleware_stack is None:
    app.add_middleware(LocalUIAuthMiddleware, auth=_UI_AUTH)


@app.on_startup
def _install_forensics() -> None:
    """Arm crash capture + client lifecycle logging before any traffic.

    Every UI death so far left zero evidence (see death_capture module doc),
    so the forensics must be armed at startup, not on demand.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    install_log_redaction()
    fatal = log_path("app.fatal.log")
    death_capture.install(str(fatal))
    log.info("death capture armed (%s), pid %d", fatal, os.getpid())

    # An uncaught handler exception must reach the operator, not just stderr.
    # See services/webui/error_net.py for why NiceGUI's default is invisible.
    error_net.install()

    @app.on_connect
    def _log_connect(client) -> None:
        lifecycle_log.info(
            "client connected id=%s ip=%s tab=%s",
            client.id,
            client.ip,
            client.tab_id,
        )

    @app.on_disconnect
    def _log_disconnect(client) -> None:
        # Called on every socket loss AND on reconnects: a string of these
        # without deletes = transport flapping; a delete right after =
        # the reconnect window expired (the old silent page death).
        lifecycle_log.info("client socket lost id=%s", client.id)

    @app.on_delete
    def _log_delete(client) -> None:
        lifecycle_log.info(
            "client deleted id=%s (page gone: closed tab or reconnect window expired)",
            client.id,
        )


@app.on_startup
async def _start_ui_watchdog() -> None:
    _watchdog["loop"] = asyncio.get_running_loop()
    # Claim the death clock immediately: the 10 s loop below would leave a
    # predecessor's pid in ui.lock for the whole boot window, long enough for
    # the guardian to conclude "app not running" and launch a second stack.
    _touch_ui_lock()
    threading.Thread(target=_ui_watchdog, name="ui-watchdog", daemon=True).start()
    # print, not logging: basicConfig only runs when the first job creates a
    # SupervisorLoop, so a lifespan-time INFO record would be dropped.
    print(
        "UI watchdog started (loop probe + ui.lock death clock every 10s; "
        "serving health owned by soprun_watchdog)",
        file=sys.stderr,
        flush=True,
    )


@app.on_shutdown
def _shutdown_ui() -> None:
    _watchdog.setdefault("stop", threading.Event()).set()
    app_state.flush()


def _touch_ui_lock() -> None:
    try:
        _UI_LOCK.parent.mkdir(parents=True, exist_ok=True)
        expected = f'{{"pid": {os.getpid()}}}'
        # The pid must be THIS process's, not the predecessor's. It used to be
        # written only when the file was absent, so after any restart the lock
        # kept naming a dead pid; the guardian then read app_process_alive as
        # False while the real app was still importing, and launched yet
        # another stack (2026-11-13: three "app not running" repairs in four
        # minutes, two competing UI trees). Rewrite on mismatch, keep the
        # mtime touch otherwise.
        try:
            current = _UI_LOCK.read_text(encoding="utf-8").strip()
        except OSError:
            current = ""
        if current != expected:
            _UI_LOCK.write_text(expected, encoding="utf-8")
        else:
            os.utime(_UI_LOCK)
    except OSError:
        pass  # forensics must never take the watchdog down


def _ui_watchdog() -> None:
    frozen_cycles = 0
    stop = _watchdog.setdefault("stop", threading.Event())
    while not stop.wait(10):
        _touch_ui_lock()
        loop = _watchdog.get("loop")
        if loop is None:
            continue
        done = threading.Event()
        started = time.perf_counter()
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:
            log.error("event loop is closed")
            _watchdog["loop"] = None
            continue
        responsive = done.wait(timeout=5)
        delay = time.perf_counter() - started
        if not responsive:
            frozen_cycles += 1
            log.error(
                "event loop did not process a callback within 5s - loop is frozen"
            )
            if frozen_cycles == 3:
                # 30 s without a callback: capture the blocking stacks
                # before the task-owned watchdog restarts us; stderr alone
                # never said which call wedged the loop.
                death_capture.dump_stacks(
                    "event loop frozen for ~30s - dumping all thread stacks",
                )
        else:
            frozen_cycles = 0
            if delay > 1.0:
                log.warning("event loop scheduling delay %.2fs", delay)


# Side-effect-free liveness target for the task-owned watchdog. Probing "/"
# builds a full page and registers a UI client that expires 60s later; this
# plain route answers without ever creating one.
@app.get("/healthz")
def _healthz() -> dict:
    return {"ok": True}


@app.post("/jobs/{job_id}/open-folder")
def _open_job_folder(job_id: str):
    """Reveal a job's workspace in the OS file manager (local board shortcut).

    The path comes from the job record only - never from the request - and the
    server binds 127.0.0.1, so this cannot open arbitrary locations remotely.
    """
    from fastapi.responses import JSONResponse

    try:
        validate_job_id(job_id)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid job id"}, status_code=400)
    record = get_job_manager().get_job_summary(job_id) or {}
    workspace = str((record.get("config") or {}).get("workspace") or "")
    path = Path(workspace)
    if not workspace or not path.is_dir():
        return JSONResponse(
            {"ok": False, "error": "workspace folder not found"},
            status_code=404,
        )
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as exc:
        return JSONResponse(
            {"ok": False, "error": redact_text(str(exc))}, status_code=500
        )
    return {"ok": True}


def _page(active: str, render):
    """The shared page prologue: theme, shell, startup banner, then the page.

    Three route handlers were verbatim copies of these five lines; the only
    thing that differed was which page module's render() ran.
    """

    async def handler(job_id: str = "") -> None:
        # The HTTP response must leave before any store walk or element
        # construction starts. NiceGUI aborts a page build that has not
        # yielded for 3 s with a terminal error page ("The page took longer
        # than the response_timeout..."); /harvest hit it once the
        # store held hundreds of runs, because the response waited for the
        # snapshot, the harvest-folder scan and the row widgets. Applying the
        # theme first keeps the CSS/head HTML in the initial document; then
        # `connected()` lets the shell and page stream over the websocket.
        layout.apply_theme()
        client = ui.context.client
        await client.connected()
        if client.is_deleted:
            return
        job_manager = get_job_manager()
        await layout.render_shell(active, job_manager)
        layout.render_startup_banner()
        result = render(job_id)
        if hasattr(result, "__await__"):
            await result

    return handler


wizard_page = _page(
    "wizard",
    lambda job_id: __import__(
        "services.webui.pages.wizard", fromlist=["wizard"],
    ).render(),
)
run_page = _page(
    "run",
    lambda job_id: __import__(
        "services.webui.pages.run", fromlist=["run"],
    ).render(job_id=job_id),
)
harvest_page = _page(
    "harvest",
    lambda job_id: __import__(
        "services.webui.pages.harvest", fromlist=["harvest"],
    ).render(job_id=job_id),
)

ui.page("/")(wizard_page)
ui.page("/wizard")(wizard_page)
ui.page("/run")(run_page)
ui.page("/run/{job_id}")(run_page)
ui.page("/harvest")(harvest_page)
ui.page("/harvest/{job_id}")(harvest_page)


app.on_startup(startup.launch_startup_tasks)

ui.run(
    host="127.0.0.1",
    port=_resolve_ui_port(),
    title="opencode Supervisor",
    reload=False,
    show=False,
    dark=True,
    storage_secret=_UI_AUTH.storage_secret(),
    # Quasar's own locale pack + the html lang attribute. Chinese UI => the
    # built-in framework strings (reconnect toasts) follow via NiceGUI's
    # translations; runtime switching keeps this attribute per page request.
    language="zh-CN" if app_state.get("ui_lang") == "zh" else "en-US",
    loop="none",
    # Reconnect grace. This single knob derives the engine.io keepalive
    # (ping_interval = 0.8x, ping_timeout = 0.4x of it) and how long the
    # server keeps a disconnected client before deleting it. NiceGUI's 3.0 s
    # default meant a 2 s pong delay or a 3 s socket blip - routine while
    # long jobs burst log renders into the browser - permanently deleted the
    # page client mid-task ("UI silently disconnects"). 60 s rides out such
    # blips transparently (outbox rewind covers the gap).
    reconnect_timeout=60.0,
)
