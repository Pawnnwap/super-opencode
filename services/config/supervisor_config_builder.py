from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from supervisor.security.access_profile import merge_profile
from supervisor.utils.config import SupervisorConfig
from supervisor.workspace.template_store import resolve_template_dir


def _resolve_template_dir(session_state: Mapping[str, Any]) -> str:
    """Absolute directory of the selected custom template, '' when none/invalid."""
    name = str(session_state.get("workspace_template", "") or "").strip()
    if not name:
        return ""
    resolved = resolve_template_dir(name)
    return str(resolved) if resolved else ""


def _resolve_log_detail(session_state: Mapping[str, Any]) -> str:
    """SOP_LOG_DETAIL env wins, then the persisted setting, then headline."""
    env = (os.environ.get("SOP_LOG_DETAIL") or "").strip().lower()
    if env in ("headline", "full"):
        return env
    value = str(session_state.get("log_detail", "headline") or "headline")
    value = value.strip().lower()
    return value if value in ("headline", "full") else "headline"


def build_supervisor_config(
    session_state: Mapping[str, Any],
    protocol_path: Path,
    workspace: Path,
    **overrides,
) -> SupervisorConfig:
    # The workspace profile (access_protection.json) is authoritative for
    # access/protection settings; settings-file values are the fallback.
    workspace = Path(workspace)
    session_state = merge_profile(session_state, workspace)
    defaults = {
        "protocol_path": protocol_path,
        "workspace": workspace,
        "template_dir": _resolve_template_dir(session_state),
        "max_retries": int(session_state["max_retries"]),
        "context_threshold": session_state["context_threshold"] / 100.0,
        "engine": session_state.get("engine", "opencode") or "opencode",
        "codex_base_url": str(session_state.get("codex_base_url", "") or "").strip(),
        "codex_api_key": str(session_state.get("codex_api_key", "") or ""),
        "opencode_model": session_state["opencode_model"] or None,
        "opencode_model_backup": session_state["opencode_model_backup"] or None,
        "opencode_executable": session_state["opencode_executable"],
        "supervisor_model": session_state["supervisor_model"] or "",
        "supervisor_model_backup": session_state["supervisor_model_backup"] or None,
        "supervisor_reasoning": str(session_state.get("supervisor_reasoning", "") or "").strip(),
        "agent_reasoning": str(session_state.get("agent_reasoning", "") or "").strip(),
        "timeout": int(session_state["timeout"]) * 60,
        "log_detail": _resolve_log_detail(session_state),
        "protected_files": tuple(session_state.get("protected_files", [])),
        "access_policy_enabled": bool(
            session_state.get("access_policy_enabled", True),
        ),
        "access_whitelist": tuple(
            str(item).strip()
            for item in (session_state.get("access_whitelist", []) or [])
            if str(item).strip()
        ),
        "access_policy_strict": bool(
            session_state.get("access_policy_strict", False),
        ),
        "max_tokens": int(session_state["max_tokens"]),
        "enable_occam_razor": bool(session_state.get("enable_occam_razor", False)),
        "enable_supervisor_skills": bool(
            session_state.get("enable_supervisor_skills", True),
        ),
        "supervisor_skills_dir": str(
            session_state.get("supervisor_skills_dir", "") or "",
        ).strip(),
        # Snapshot credentials at enqueue. Running tasks will use their own
        # captured copy instead of whatever the live UI last wrote to env.
        "openai_api_key": str(session_state.get("openai_key", "") or ""),
        "openai_base_url": str(session_state.get("base_url", "") or "").strip(),
        "enable_jev_decisions": bool(
            session_state.get("enable_jev_decisions", True),
        ),
        "jev_decision_url": str(
            session_state.get("jev_decision_url", "") or "",
        ).strip(),
        "jev_decision_api_key": str(
            session_state.get("jev_decision_api_key", "") or "",
        ),
        "jev_decision_timeout": float(
            session_state.get("jev_decision_timeout", 20) or 20,
        ),
        "jev_decision_threshold": float(
            session_state.get("jev_decision_threshold", 0.80) or 0.80,
        ),
        "jev_choice_threshold": float(
            session_state.get("jev_choice_threshold", 0.50) or 0.50,
        ),
        # Blocked rescue is on by design when jev is enabled: the UI neither
        # binds nor persists it, so the dataclass default stays authoritative.
    }
    defaults.update(overrides)
    return SupervisorConfig(**defaults)
