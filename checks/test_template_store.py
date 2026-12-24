"""Custom workspace templates: store listing, name safety, additive seeding."""

from __future__ import annotations

from pathlib import Path

import pytest

from supervisor.core.loop_base import BaseLoop
from supervisor.utils.config import SupervisorConfig
from supervisor.workspace.template_store import (
    TEMPLATE_MANIFEST_NAME,
    list_templates,
    load_template_settings,
    resolve_template_dir,
    save_template,
    seed_workspace_from_template,
    templates_root,
)


def test_list_templates_lists_named_dirs_sorted(tmp_path):
    root = templates_root(tmp_path)
    (root / "beta").mkdir(parents=True)
    (root / "alpha").mkdir()
    (root / ".hidden").mkdir()
    (root / "notes.txt").write_text("x", encoding="utf-8")
    assert list_templates(tmp_path) == ["alpha", "beta"]
    assert list_templates(tmp_path / "missing") == []


def test_resolve_template_dir_rejects_escapes_and_missing(tmp_path):
    (templates_root(tmp_path) / "alpha").mkdir(parents=True)
    assert resolve_template_dir("alpha", cwd=tmp_path) == (
        templates_root(tmp_path) / "alpha"
    ).resolve()
    for bad in ("", "  ", ".", "..", "../alpha", "alpha/../alpha", "a/b", "missing"):
        assert resolve_template_dir(bad, cwd=tmp_path) is None, bad


def test_seed_copies_only_missing_files_and_never_overwrites(tmp_path):
    tpl = tmp_path / "tpl"
    ws = tmp_path / "ws"
    (tpl / "src").mkdir(parents=True)
    (tpl / "AGENTS.md").write_text("from template", encoding="utf-8")
    (tpl / "src" / "new.py").write_text("print('new')\n", encoding="utf-8")
    ws.mkdir()
    (ws / "AGENTS.md").write_text("keep me", encoding="utf-8")

    copied = seed_workspace_from_template(tpl, ws)

    assert copied == ["src/new.py"]
    assert (ws / "AGENTS.md").read_text(encoding="utf-8") == "keep me"
    assert (ws / "src" / "new.py").read_text(encoding="utf-8") == "print('new')\n"
    # Idempotent: a second seed finds nothing left to copy.
    assert seed_workspace_from_template(tpl, ws) == []


def test_seed_skips_runtime_paths_and_logs(tmp_path):
    tpl = tmp_path / "tpl"
    ws = tmp_path / "ws"
    (tpl / ".opencode").mkdir(parents=True)
    (tpl / ".opencode" / "opencode.json").write_text("{}", encoding="utf-8")
    (tpl / ".archive").mkdir()
    (tpl / ".archive" / "snap.txt").write_text("x", encoding="utf-8")
    (tpl / "logs").mkdir()
    (tpl / "logs" / "facts.json").write_text("{}", encoding="utf-8")
    (tpl / "TASK_STATE.md").write_text("state", encoding="utf-8")
    (tpl / "run.log").write_text("log", encoding="utf-8")
    (tpl / "notes.md").write_text("hello", encoding="utf-8")

    copied = seed_workspace_from_template(tpl, ws)

    assert copied == ["notes.md"]
    assert not (ws / ".opencode").exists()
    assert not (ws / ".archive").exists()
    assert not (ws / "logs").exists()
    assert not (ws / "TASK_STATE.md").exists()
    assert not (ws / "run.log").exists()
    assert (ws / "notes.md").read_text(encoding="utf-8") == "hello"


def test_config_template_dir_survives_state_roundtrip(tmp_path):
    config = SupervisorConfig(
        protocol_path=tmp_path / "protocol.md",
        workspace=tmp_path,
        template_dir="D:/templates/alpha",
    )
    restored = SupervisorConfig.from_state_dict(config.to_state_dict())
    assert restored.template_dir == "D:/templates/alpha"
    # Old records without the field stay loadable (default "").
    state = config.to_state_dict()
    state.pop("template_dir")
    assert SupervisorConfig.from_state_dict(state).template_dir == ""


def test_build_supervisor_config_resolves_template_from_cwd(tmp_path, monkeypatch):
    from services.config.settings import DEFAULTS
    from services.config.supervisor_config_builder import build_supervisor_config

    monkeypatch.chdir(tmp_path)
    template = tmp_path / "templates" / "alpha"
    template.mkdir(parents=True)

    state = dict(DEFAULTS)
    state["workspace_template"] = "alpha"
    cfg = build_supervisor_config(
        state, protocol_path=tmp_path / "protocol.md", workspace=tmp_path,
    )
    assert cfg.template_dir == str(template.resolve())

    state["workspace_template"] = "missing"
    cfg = build_supervisor_config(
        state, protocol_path=tmp_path / "protocol.md", workspace=tmp_path,
    )
    assert cfg.template_dir == ""


def test_loop_seeds_template_into_workspace(tmp_path):
    protocol = tmp_path / "protocol.md"
    protocol.write_text("# PROTOCOL\n", encoding="utf-8")
    template = tmp_path / "templates" / "alpha"
    template.mkdir(parents=True)
    (template / "AGENTS.md").write_text("instructions", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()

    loop = BaseLoop(
        SupervisorConfig(
            protocol_path=protocol,
            workspace=ws,
            template_dir=str(template),
        )
    )
    assert loop._seed_workspace_template() == ["AGENTS.md"]
    assert (ws / "AGENTS.md").read_text(encoding="utf-8") == "instructions"


def test_template_settings_excludes_secrets_and_machine_state():
    from services.config.settings import DEFAULTS, template_settings

    values = dict(DEFAULTS)
    values.update({
        "openai_key": "sk-secret",
        "codex_api_key": "cx-secret",
        "jev_decision_api_key": "jv-secret",
        "workspace": "D:/myws",
        "ui_lang": "zh",
        "workspace_template": "alpha",
        "plan_mode_rounds": 3,
        "engine": "pi",
        "harvest_prompt": "custom prompt",
        "harvest_engine": "codex",
        "harvest_parallel": 4,
    })
    out = template_settings(values)
    for skipped in ("openai_key", "codex_api_key", "jev_decision_api_key",
                    "workspace", "ui_lang", "workspace_template"):
        assert skipped not in out, skipped
    assert out["plan_mode_rounds"] == 3
    assert out["engine"] == "pi"
    assert out["harvest_prompt"] == "custom prompt"
    assert out["harvest_engine"] == "codex"
    assert out["harvest_parallel"] == 4


def test_save_template_bundles_files_and_settings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "protocol.md").write_text("# PROTOCOL\n", encoding="utf-8")
    (ws / "AGENTS.md").write_text("rules", encoding="utf-8")
    (ws / ".opencode").mkdir()
    (ws / ".opencode" / "opencode.json").write_text("{}", encoding="utf-8")
    (ws / "TASK_STATE.md").write_text("state", encoding="utf-8")
    (ws / "run.log").write_text("log", encoding="utf-8")

    dest = save_template(
        "alpha", ws, {"plan_mode_rounds": 4, "harvest_prompt": "p"},
        cwd=tmp_path,
    )

    assert dest == templates_root(tmp_path) / "alpha"
    assert (dest / "protocol.md").is_file()
    assert (dest / "AGENTS.md").read_text(encoding="utf-8") == "rules"
    assert not (dest / ".opencode").exists()
    assert not (dest / "TASK_STATE.md").exists()
    assert not (dest / "run.log").exists()
    assert (dest / TEMPLATE_MANIFEST_NAME).is_file()
    assert load_template_settings("alpha", cwd=tmp_path) == {
        "plan_mode_rounds": 4,
        "harvest_prompt": "p",
    }

    # Seeding back into a fresh workspace skips the manifest.
    ws2 = tmp_path / "ws2"
    copied = seed_workspace_from_template(dest, ws2)
    assert sorted(copied) == ["AGENTS.md", "protocol.md"]
    assert not (ws2 / TEMPLATE_MANIFEST_NAME).exists()


def test_save_template_rejects_invalid_existing_and_missing(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    save_template("alpha", ws, {}, cwd=tmp_path)
    with pytest.raises(ValueError):
        save_template("alpha", ws, {}, cwd=tmp_path)
    for bad in ("", "  ", ".", "..", "../x", "a/b"):
        with pytest.raises(ValueError):
            save_template(bad, ws, {}, cwd=tmp_path)
    with pytest.raises(ValueError):
        save_template("beta", tmp_path / "missing", {}, cwd=tmp_path)


def test_load_template_settings_without_manifest_returns_empty(tmp_path):
    (tmp_path / "templates" / "plain").mkdir(parents=True)
    assert load_template_settings("plain", cwd=tmp_path) == {}
    assert load_template_settings("missing", cwd=tmp_path) == {}
    (tmp_path / "templates" / "plain" / TEMPLATE_MANIFEST_NAME).write_text(
        "not json", encoding="utf-8",
    )
    assert load_template_settings("plain", cwd=tmp_path) == {}
