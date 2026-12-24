"""Custom workspace templates stored under ``<cwd>/templates/<name>/``.

A template is a complete bundle: a plain directory tree the operator edits
outside the app (protocol files, notes, AGENTS.md-style instructions, starter
code, ...) plus an optional ``template.json`` manifest carrying the settings
snapshot (models, engine, plan rounds, access policy, harvest settings, ...).

The Run page lists the named directories under :func:`templates_root`; a
launch records the selected template's absolute directory in
``SupervisorConfig.template_dir`` and the worker seeds its files into the run
workspace only when the run actually starts (``BaseLoop._setup_core_services``)
— never at enqueue time. Settings are loaded explicitly into the UI cache
(``app_state``) by the "Load template settings" action; the manifest itself is
never seeded into a workspace.

File seeding is additive: a file already present in the workspace is never
overwritten, so repeated runs in one workspace are idempotent and a seeded
file the agent later edited is never clobbered. Supervisor-owned run-state
paths (:data:`_SEED_SKIP_DIRS` / :data:`_SEED_SKIP_FILES`) are never seeded.
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from supervisor.core.task_state import TASK_STATE_FILENAME

logger = logging.getLogger(__name__)

TEMPLATES_DIRNAME = "templates"
# Manifest written by save_template(): the settings snapshot of the bundle.
# Skipped by seeding like the other supervisor-owned files.
TEMPLATE_MANIFEST_NAME = "template.json"

# Supervisor/run-state paths a template must never inject (same family as the
# batch replica skip list -- REPLICA_SKIP_DIRS/FILES in batch_launch.py) and
# never copy when a template is saved from a workspace.
# Directories compare case-insensitively (Windows spells MATLAB dirs in mixed
# case); file names stay exact, matching the replica rule.
_SEED_SKIP_DIRS = {
    ".opencode",
    ".archive",
    ".checkpoints",
    ".job_store",
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "node_modules",
    "logs",
    "matlab",
    "mathworks",
    "matlab settings",
}
_SEED_SKIP_FILES = {
    TASK_STATE_FILENAME,
    "summary.md",
    "failure_report.md",
    TEMPLATE_MANIFEST_NAME,
}


def _is_plain_name(text: str) -> bool:
    """True when *text* is one directory name (no separators, no dot names)."""
    if not text or text in {".", ".."}:
        return False
    try:
        return Path(text).name == text
    except (OSError, ValueError):
        return False


def _rel_skipped(rel: Path, skip_dirs: set[str]) -> bool:
    """Whether a template/workspace-relative path is runtime state."""
    if any(part.casefold() in skip_dirs for part in rel.parts[:-1]):
        return True
    name = rel.parts[-1]
    return name in _SEED_SKIP_FILES or name.lower().endswith(".log")


def templates_root(cwd: Path | None = None) -> Path:
    """The template store directory: ``<cwd>/templates`` (cwd = process cwd)."""
    base = Path(cwd) if cwd is not None else Path.cwd()
    return base / TEMPLATES_DIRNAME


def list_templates(cwd: Path | None = None) -> list[str]:
    """Named template directories under the store, sorted; [] when absent."""
    root = templates_root(cwd)
    try:
        if not root.is_dir():
            return []
        return sorted(
            entry.name
            for entry in root.iterdir()
            if entry.is_dir() and not entry.name.startswith(".")
        )
    except OSError:
        return []


def resolve_template_dir(name: str, cwd: Path | None = None) -> Path | None:
    """Absolute directory for template *name*, or None when invalid/missing.

    A name is a single directory name under the store: separators, drive
    letters and dot names are rejected so a UI value can never escape the
    store, and the resolved directory must still sit inside the store root.
    """
    text = str(name or "").strip()
    if not _is_plain_name(text):
        return None
    root = templates_root(cwd).resolve()
    try:
        candidate = (root / text).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_dir() else None


def seed_workspace_from_template(
    template_dir: str | Path,
    workspace: str | Path,
) -> list[str]:
    """Copy template files that *workspace* is missing; never overwrite.

    Returns the relative POSIX paths copied. The manifest and runtime/
    supervisor-owned dirs and files are skipped, symlinks are not followed,
    and a missing template directory is a no-op (the caller logs what it
    needs).
    """
    raw = str(template_dir or "").strip()
    if not raw:
        return []
    src_root = Path(raw)
    if not src_root.is_dir():
        return []
    dst_root = Path(workspace)
    dst_root.mkdir(parents=True, exist_ok=True)
    skip_dirs = {name.casefold() for name in _SEED_SKIP_DIRS}
    copied: list[str] = []
    for src in sorted(src_root.rglob("*")):
        if src.is_symlink() or not src.is_file():
            continue
        rel = src.relative_to(src_root)
        if _rel_skipped(rel, skip_dirs):
            continue
        dst = dst_root / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel.as_posix())
    return copied


def save_template(
    name: str,
    workspace: str | Path,
    settings: dict | None = None,
    cwd: Path | None = None,
) -> Path:
    """Bundle a workspace's files and a settings snapshot into a template.

    Copies the workspace tree minus runtime artifacts (same skip list as
    seeding), then writes ``template.json`` with the settings snapshot.
    Raises ValueError for an invalid/existing name or a missing workspace; a
    failed copy removes the partially written template directory.
    """
    text = str(name or "").strip()
    if not _is_plain_name(text):
        raise ValueError(f"invalid template name: {name!r}")
    src_root = Path(workspace)
    if not src_root.is_dir():
        raise ValueError(f"workspace not found: {workspace}")
    dest = templates_root(cwd) / text
    if dest.exists():
        raise ValueError(f"template already exists: {text}")
    try:
        dest.mkdir(parents=True)
        skip_dirs = {n.casefold() for n in _SEED_SKIP_DIRS}
        for src in sorted(src_root.rglob("*")):
            if src.is_symlink() or not src.is_file():
                continue
            rel = src.relative_to(src_root)
            if _rel_skipped(rel, skip_dirs):
                continue
            dst = dest / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        manifest = {"version": 1, "settings": dict(settings or {})}
        (dest / TEMPLATE_MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def load_template_settings(name: str, cwd: Path | None = None) -> dict:
    """The settings snapshot stored in a template; {} when none/unreadable."""
    path = resolve_template_dir(name, cwd)
    if path is None:
        return {}
    manifest = path / TEMPLATE_MANIFEST_NAME
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("Unreadable template manifest: %s", manifest, exc_info=True)
        return {}
    if not isinstance(data, dict):
        return {}
    settings = data.get("settings")
    return dict(settings) if isinstance(settings, dict) else {}


__all__ = [
    "TEMPLATES_DIRNAME",
    "TEMPLATE_MANIFEST_NAME",
    "list_templates",
    "load_template_settings",
    "resolve_template_dir",
    "save_template",
    "seed_workspace_from_template",
    "templates_root",
]
