from __future__ import annotations

import subprocess
import sys


def test_cli_package_importable():
    from app.interfaces import cli

    assert hasattr(cli, "main")


def test_cli_main_callable():
    from app.interfaces.cli import main

    assert callable(main)


def test_python_m_cli_help():
    result = subprocess.run(
        [sys.executable, "-m", "app.interfaces.cli", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert "n-agent" in result.stdout or "usage" in result.stdout.lower()


def test_cli_subcommands_help_available(monkeypatch, capsys):
    from importlib import import_module

    cli = import_module("app.interfaces.cli.main")
    # The -m smoke test covers process startup. Keep logging, warning filters
    # and plugin registry writes out of these built-in help checks.
    monkeypatch.setattr(cli, "_configure_cli_env", lambda: None)
    monkeypatch.setattr("app.main.collect_plugin_cli_commands", lambda: [])
    for cmd in (
        "provider",
        "knowledge",
        "mcp",
        "schedule",
        "sandbox",
        "memory",
        "platform",
        "doctor",
        "config",
        "logs",
        "browser-host",
    ):
        code = cli.main([cmd, "--help"])
        captured = capsys.readouterr()
        assert code == 0, f"{cmd} --help failed: {captured.err}"
        assert cmd in captured.out.lower() or "usage" in captured.out.lower()


def test_sessions_browse_flag_registered():
    result = subprocess.run(
        [sys.executable, "-m", "app.interfaces.cli", "sessions", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert "--browse" in result.stdout
