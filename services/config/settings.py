"""Persisted user settings for the supervisor UI (framework-free).

The settings file (~/.opencode_supervisor_settings.json) is the single source
of truth for configuration values; the web UI reads/writes it through
:mfunc:`load_settings` / :func:`save_settings` and seeds its widgets from
:data:`DEFAULTS`.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

from supervisor.security.secrets import SECRET_KEYS, decrypt_secrets, protect_secrets

_SETTINGS_FILE = Path(
    os.path.join(str(Path.home()), ".opencode_supervisor_settings.json"),
)

_PERSIST_KEYS = [
    "openai_key",
    "base_url",
    "workspace",
    "supervisor_model",
    "supervisor_reasoning",
    "agent_reasoning",
    "engine",
    "codex_base_url",
    "codex_api_key",
    "opencode_model",
    "supervisor_model_backup",
    "opencode_model_backup",
    "opencode_executable",
    "max_retries",
    "context_threshold",
    "max_tokens",
    "timeout",
    "plan_mode_rounds",
    "log_detail",
    "max_parallel_jobs",
    "max_stored_jobs",
    "judge_max_concurrency",
    "harvest_prompt",
    "harvest_dir",
    "workspace_template",
    "harvest_engine",
    "harvest_model",
    "harvest_parallel",
    "enable_occam_razor",
    "access_policy_enabled",
    "access_whitelist",
    "access_policy_strict",
    "enable_supervisor_skills",
    "supervisor_skills_dir",
    "npm_registry",
    "enable_jev_decisions",
    "jev_decision_url",
    "jev_decision_api_key",
    "jev_decision_timeout",
    "jev_decision_threshold",
    "jev_choice_threshold",
    "ui_lang",
]

# Default values for every setting the UI binds to (persisted keys above plus
# session-only values kept here so all pages share one source of defaults).
DEFAULTS: dict = {
    "openai_key": "",
    "base_url": "",
    "workspace": "",
    # Model ids are user configuration, persisted in the settings store the
    # wizard writes - never baked into the tree, so a model swap is a config
    # edit and never a repo change. Empty means "not configured yet".
    "supervisor_model": "",
    "supervisor_model_backup": "",
    "supervisor_reasoning": "",
    "agent_reasoning": "",
    "engine": "opencode",
    "codex_base_url": "",
    "codex_api_key": "",
    "opencode_model": "",
    "opencode_model_backup": "",
    "opencode_executable": "",
    "max_retries": 3,
    "context_threshold": 60,
    "max_tokens": 524288,
    "timeout": 120,
    "plan_mode_rounds": 2,
    # "headline" = one key line per event, full bodies in the job sidecar;
    # "full" = verbatim events (debugging).
    "log_detail": "headline",
    # Upper bound on concurrently RUNNING jobs; extras queue as PENDING.
    "max_parallel_jobs": 16,
    # Terminal jobs beyond this count lose their log payloads (.logs/.full)
    # on the next enqueue; state summaries stay for the board history.
    "max_stored_jobs": 50,
    # Concurrent judge HTTP calls across the whole farm. The farm is one
    # worker process, so a process-local gate is exact.
    "judge_max_concurrency": 4,
    # Workspace template name: a directory under <cwd>/templates/<name>/ whose
    # missing files are seeded into the run workspace at run start.
    "workspace_template": "",
    # Harvester: last operator prompt, output parent, and its own execution
    # engine/model (independent of the Protocol Wizard settings).
    "harvest_prompt": "",
    "harvest_dir": "",
    "harvest_engine": "opencode",
    "harvest_model": "",
    # Harvester page's parallel count; a scheduled batch cancel snapshots it.
    "harvest_parallel": 1,
    "protected_files": [],
    # Hard path policy: cwd is read/write, whitelist entries are read-only,
    # everything else is denied for every backend.
    "access_policy_enabled": True,
    "access_whitelist": [],
    "access_policy_strict": True,
    "enable_occam_razor": False,
    "enable_supervisor_skills": True,
    "supervisor_skills_dir": "",
    "npm_registry": "https://registry.npmmirror.com",
    # Structured decision service (jev): arbiter for the closing decision.
    # On by default; the URL is pre-filled with the local deployment used by
    # this machine, and an empty URL keeps the legacy heuristics.
    "enable_jev_decisions": True,
    "jev_decision_url": "http://192.168.18.65/systemone/api/v1/systemone",
    "jev_decision_api_key": "",
    "jev_decision_timeout": 20,
    "jev_decision_threshold": 0.80,
    "jev_choice_threshold": 0.50,
    # UI language: "en" (default) or "zh". Logs, paths, ids and the job-state
    # vocabulary stay English in both.
    "ui_lang": "en",
}

# Settings a template bundle leaves out: machine-local state (the workspace
# path), UI preferences, the template selector itself, and credentials —
# templates live in the repo cwd, where secrets must never be written.
TEMPLATE_SKIP_KEYS = frozenset(
    {"workspace", "ui_lang", "workspace_template", *SECRET_KEYS},
)


def template_settings(values: dict) -> dict:
    """The settings subset stored inside a template bundle."""
    return {
        key: values[key]
        for key in DEFAULTS
        if key not in TEMPLATE_SKIP_KEYS and key in values
    }


def load_settings() -> dict:
    """Load persisted settings from disk. Returns {} if file missing or corrupt."""
    if not _SETTINGS_FILE.exists():
        return {}
    try:
        return decrypt_secrets(
            json.loads(_SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        )
    except Exception as exc:  # noqa: BLE001 - corrupt settings fall back to defaults
        # Loud, not silent: a quiet fallback plus any later flush is exactly
        # a settings reset, and this runs before logging is configured, so
        # print to stderr like the app.py forensics lines.
        print(
            f"[settings] {_SETTINGS_FILE} unreadable "
            f"({type(exc).__name__}: {exc}) - falling back to defaults",
            file=sys.stderr,
            flush=True,
        )
    return {}


def save_settings(values: dict) -> None:
    """Write the persisted subset of ``values`` to disk."""
    data = {k: values.get(k, "") for k in _PERSIST_KEYS}
    data = protect_secrets(data)
    tmp = _SETTINGS_FILE.with_name(f".{_SETTINGS_FILE.name}.{uuid.uuid4().hex}.tmp")
    try:
        _SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _SETTINGS_FILE)
    except Exception:  # noqa: BLE001, S110 - persistence is best-effort (e.g. read-only home)
        pass
    finally:
        tmp.unlink(missing_ok=True)


def apply_api_config(values: dict) -> None:
    """Push API key and optional base URL into the environment for the SDK."""
    os.environ["OPENAI_API_KEY"] = values.get("openai_key") or "none"
    base_url = (values.get("base_url") or "").strip()
    if base_url:
        os.environ["OPENAI_BASE_URL"] = base_url
    elif "OPENAI_BASE_URL" in os.environ:
        del os.environ["OPENAI_BASE_URL"]


def sanitize_proxy_env() -> None:
    """Normalize bracketed IPv6 entries in NO_PROXY.

    httpx2 2.13.0 (pulled in by openai) turns every NO_PROXY entry into a
    URLPattern mount. A bracketed entry such as ``[::1]`` is not recognized as
    an IPv6 host, so it takes the wildcard branch (``all://*[::1]``) and URL
    parsing raises ``InvalidURL: Invalid port: ':1]'`` while the first client
    is constructed - every job fails instantly at startup. Brackets are
    optional in NO_PROXY; strip them once per process, before any client
    exists, keeping subnets (``[::1]/128``) intact.
    """
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        entries: list[str] = []
        changed = False
        for part in raw.split(","):
            host = part.strip()
            if not host:
                continue
            addr, sep, subnet = host.partition("/")
            if addr.startswith("[") and addr.endswith("]"):
                addr = addr[1:-1]
                host = addr + sep + subnet
                changed = True
            entries.append(host)
        if changed:
            os.environ[key] = ",".join(entries)
