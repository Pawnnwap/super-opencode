"""Mutable configuration must never become shell syntax."""

from __future__ import annotations

from pathlib import Path

import pytest

from services.runtime import app_bootstrap as boot


def test_npm_registry_is_one_validated_argument():
    command = boot._npm_install_cmd("opencode-ai", "https://registry.example/path")

    assert command == [
        "npm",
        "install",
        "-g",
        "opencode-ai@latest",
        "--registry",
        "https://registry.example/path",
    ]


@pytest.mark.parametrize(
    "registry",
    [
        "https://registry.example; calc.exe",
        "https://registry.example && calc.exe",
        "https://user:pass@registry.example",
        "not-a-url",
    ],
)
def test_invalid_npm_registry_is_refused(registry):
    with pytest.raises(ValueError, match="registry"):
        boot._npm_install_cmd("opencode-ai", registry)


def test_codex_upgrade_uses_argv_without_a_shell(tmp_path, monkeypatch):
    seen = {}

    class _Proc:
        returncode = 0

        def communicate(self, timeout=None):
            return "", ""

    def _popen(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return _Proc()

    monkeypatch.setattr(boot.subprocess, "Popen", _popen)

    boot._run_codex_upgrade(
        ["npm", "install", "-g", "@openai/codex@latest"], str(tmp_path)
    )

    assert seen["command"] == ["npm", "install", "-g", "@openai/codex@latest"]
    assert seen["kwargs"]["shell"] is False


def test_launcher_runs_app_and_worker_without_the_proxy():
    source = (Path(__file__).resolve().parents[1] / "start_suprun.ps1").read_text(
        encoding="utf-8-sig",
    )

    for gone in (
        "Start-CapabilityProxy",
        "ProxyOnly",
        "ProxyPort",
        "SOP_UPSTREAM",
        "launch.pending",
        "Test-HttpUrl",
    ):
        assert gone not in source
    assert "@{ app = $AppPort }" in source
    assert "$needWorker" in source
