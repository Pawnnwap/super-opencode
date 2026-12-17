"""Concrete model ids are machine configuration, never tree literals.

A model swap must be a settings edit, not a repo change: tests that need a
sample id read it from the persisted settings store (the same file the
wizard writes), so renaming a local model never touches a tracked file.
"""

from __future__ import annotations

from services.config.settings import load_settings

MODEL_KEYS = (
    "supervisor_model",
    "supervisor_model_backup",
    "opencode_model",
    "opencode_model_backup",
    "harvest_model",
)
FALLBACK_IDS = ("model-a", "model-b", "model-c")


def configured_model_ids() -> tuple[str, ...]:
    """The model ids configured on this machine, deduped, order-preserving."""
    values = load_settings()
    ids = tuple(
        dict.fromkeys(
            value.strip()
            for key in MODEL_KEYS
            if isinstance(value := values.get(key), str) and value.strip()
        )
    )
    return ids or FALLBACK_IDS
