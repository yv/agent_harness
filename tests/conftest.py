"""Fixtures for all tests."""

import pytest


@pytest.fixture(autouse=True)
def no_login_shell(monkeypatch):
    """Sessions in tests do not run the start files of whoever runs the tests."""
    monkeypatch.setattr("agent_harness.acp.server.terminal_path", lambda cwd, env: None)
