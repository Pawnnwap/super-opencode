"""Per-model thinking levels, read from each engine's own model metadata.

The wizard's thinking controls must offer only levels the selected model
really accepts. Sources follow the model lists themselves:

- codex: the CLI's raw model catalog (``codex debug models``), whose entries
  carry ``supported_reasoning_levels`` / ``default_reasoning_level``.
- pi: the ``thinking`` column of ``pi --list-models``.
- judge: optional capability fields on the endpoint's ``/models`` entries
  (codex-shaped lists, ``supported_parameters``-style metadata), parsed by
  :func:`levels_from_entries`; the caller caches that per endpoint.
- opencode: per-model ``variants`` from the resolved config, read by
  :func:`supervisor.runners.opencode_support.catalog.declared_variants`
  (the wizard keeps using that existing path).

Every probe is best-effort and cached. ``None`` means "no metadata" and the
caller keeps its existing default (the static effort ladder, or no levels for
opencode models that declare none).
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from functools import lru_cache

logger = logging.getLogger(__name__)

_PROBE_TIMEOUT = 20.0

# Cheapest first; unknown names sort after the known ladder (by name).
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# Capability keys seen on OpenAI-compatible /models entries and codex-shaped
# catalogs. The first non-empty list wins.
_LEVEL_KEYS = (
    "supported_reasoning_levels",
    "supported_reasoning_efforts",
    "reasoning_levels",
    "reasoning_efforts",
    "thinking_levels",
    "thinking_efforts",
)


def _rank(effort: str) -> int:
    key = (effort or "").strip().lower()
    if key in _EFFORT_ORDER:
        return _EFFORT_ORDER.index(key)
    return len(_EFFORT_ORDER)


def ordered_levels(levels) -> tuple[str, ...]:
    """De-duplicated levels, cheapest first, unknown names last."""
    seen: dict[str, None] = {}
    for raw in levels:
        name = str(raw or "").strip()
        if name:
            seen.setdefault(name, None)
    return tuple(sorted(seen, key=lambda name: (_rank(name), name.lower())))


def _levels_from_value(value) -> list[str]:
    """Effort names from a string, a list, or ``{effort|level|name|id}`` dicts."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        for key in ("effort", "level", "name", "id"):
            name = value.get(key)
            if isinstance(name, str) and name.strip():
                return [name]
        return []
    if isinstance(value, (list, tuple)):
        levels: list[str] = []
        for item in value:
            levels.extend(_levels_from_value(item))
        return levels
    return []


def levels_from_entry(entry) -> tuple[str, ...]:
    """Thinking levels declared by one ``/models`` entry (() when absent)."""
    if not isinstance(entry, dict):
        return ()
    sources = [entry]
    capabilities = entry.get("capabilities")
    if isinstance(capabilities, dict):
        sources.append(capabilities)
    for source in sources:
        for key in _LEVEL_KEYS:
            levels = _levels_from_value(source.get(key))
            if levels:
                return ordered_levels(levels)
        # A bare list named "reasoning" is unambiguous; a string/dict there is
        # a provider flag, not a level ladder.
        reasoning = source.get("reasoning")
        if isinstance(reasoning, (list, tuple)):
            levels = _levels_from_value(reasoning)
            if levels:
                return ordered_levels(levels)
    return ()


def levels_from_entries(entries) -> dict[str, list[str]]:
    """``{model id: levels}`` for the entries that declare levels."""
    found: dict[str, list[str]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("id") or "").strip()
        if not model:
            continue
        levels = levels_from_entry(entry)
        if levels:
            found[model] = list(levels)
    return found


# -- pi ------------------------------------------------------------------ #


def parse_pi_table(text: str) -> dict[str, bool | None]:
    """``{provider/model: thinking}`` from ``pi --list-models`` (None=unknown).

    Columns: provider, model, context, max-out, thinking, images. Model ids
    contain no spaces, so whitespace splitting is exact.
    """
    table: dict[str, bool | None] = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0].lower() == "provider":
            continue
        ref = f"{parts[0]}/{parts[1]}"
        thinking: bool | None = None
        if len(parts) >= 5:
            flag = parts[4].strip().lower()
            if flag in ("yes", "true", "y"):
                thinking = True
            elif flag in ("no", "false", "n"):
                thinking = False
        table[ref.lower()] = thinking
    return table


@lru_cache(maxsize=8)
def _pi_table(exe: str) -> dict[str, bool | None] | None:
    try:
        proc = subprocess.run(
            [exe, "--list-models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT,
            check=False,
            shell=(
                sys.platform == "win32"
                and exe.lower().endswith((".cmd", ".bat", ".ps1"))
            ),
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("pi --list-models probe failed for %r", exe, exc_info=True)
        return None
    if proc.returncode != 0:
        return None
    table = parse_pi_table(proc.stdout)
    return table or None


def pi_model_thinking(exe: str, model: str) -> bool | None:
    """Whether `model` supports thinking, or None when the list cannot say."""
    model = (model or "").strip()
    if not model or not exe:
        return None
    table = _pi_table(exe)
    if not table:
        return None
    key = model.lower()
    if key in table:
        return table[key]
    tail = key.rsplit("/", 1)[-1]
    if tail in table:
        return table[tail]
    matches = {
        value
        for ref, value in table.items()
        if ref.endswith("/" + tail) and value is not None
    }
    if len(matches) == 1:
        return matches.pop()
    return None


# -- codex --------------------------------------------------------------- #


def parse_codex_catalog(doc) -> dict[str, tuple[str, ...]]:
    """``{slug: levels}`` from ``codex debug models`` output."""
    models = doc.get("models") if isinstance(doc, dict) else doc
    catalog: dict[str, tuple[str, ...]] = {}
    for model in models or []:
        if not isinstance(model, dict):
            continue
        slug = str(model.get("slug") or "").strip()
        if not slug:
            continue
        levels = _levels_from_value(model.get("supported_reasoning_levels"))
        default = str(model.get("default_reasoning_level") or "").strip()
        if default:
            levels.append(default)
        if levels:
            catalog[slug.lower()] = ordered_levels(levels)
    return catalog


@lru_cache(maxsize=8)
def _codex_catalog(exe: str) -> dict[str, tuple[str, ...]] | None:
    try:
        proc = subprocess.run(
            [exe, "debug", "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT,
            check=False,
            shell=(
                sys.platform == "win32"
                and exe.lower().endswith((".cmd", ".bat", ".ps1"))
            ),
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("codex debug models probe failed for %r", exe, exc_info=True)
        return None
    if proc.returncode != 0:
        return None
    try:
        doc = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        logger.debug("codex debug models output is not JSON")
        return None
    catalog = parse_codex_catalog(doc)
    return catalog or None


def codex_thinking_levels(exe: str, model: str) -> tuple[str, ...] | None:
    """Levels the codex catalog declares for `model`, or None when unknown."""
    model = (model or "").strip()
    if not model or not exe:
        return None
    catalog = _codex_catalog(exe)
    if not catalog:
        return None
    key = model.lower()
    if key in catalog:
        return catalog[key]
    # Endpoint listings may carry a provider prefix; catalogs use bare slugs.
    return catalog.get(key.rsplit("/", 1)[-1])


def clear_cache() -> None:
    """Drop cached CLI probes (Refresh buttons and tests)."""
    _pi_table.cache_clear()
    _codex_catalog.cache_clear()


__all__ = [
    "clear_cache",
    "codex_thinking_levels",
    "levels_from_entries",
    "levels_from_entry",
    "ordered_levels",
    "parse_codex_catalog",
    "parse_pi_table",
    "pi_model_thinking",
]
