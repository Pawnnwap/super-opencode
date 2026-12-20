"""Model ids are user configuration, never tree defaults.

A model swap must be a settings edit, not a repo change: the built-in
defaults stay empty and the ids live in the persisted settings store the
wizard writes.
"""

from __future__ import annotations

from pathlib import Path

from model_ids import MODEL_KEYS, configured_model_ids

from services.config.settings import DEFAULTS
from supervisor.utils.config import SupervisorConfig

ROOT = Path(__file__).resolve().parents[1]
# Whatever this machine's settings configure (checks/model_ids.py) - a local
# model swap must never need an edit here.
CONCRETE_IDS = configured_model_ids()


def test_settings_defaults_leave_models_unset():
    for key in MODEL_KEYS:
        assert DEFAULTS[key] == "", key


def test_supervisor_config_defaults_leave_models_unset(tmp_path):
    cfg = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=tmp_path,
    )
    assert cfg.supervisor_model == ""
    assert not cfg.supervisor_model_backup
    assert not cfg.opencode_model
    assert not cfg.opencode_model_backup


def test_code_does_not_pin_a_concrete_model_id():
    offenders = []
    for base in ("services", "supervisor"):
        for path in (ROOT / base).rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            offenders += [
                f"{path.relative_to(ROOT)}: {literal}"
                for literal in CONCRETE_IDS
                if literal in text
            ]
    assert offenders == []
