"""Fixtures for all tests."""

import pytest


@pytest.fixture(autouse=True)
def no_login_shell(monkeypatch):
    """Sessions in tests do not run the start files of whoever runs the tests."""
    monkeypatch.setattr("agent_harness.acp.server.terminal_path", lambda cwd, env: None)


@pytest.fixture(autouse=True)
def a_key_for_agents_that_are_not_scripted(monkeypatch):
    """A session starts only with a key for every agent, also for those a test does not use."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "not-a-key")


@pytest.fixture(autouse=True)
def no_user_capabilities(monkeypatch, tmp_path_factory):
    """Nor do they see that person's skills and MCP servers. Returns the empty home instead."""
    home = tmp_path_factory.mktemp("home")
    skills = "agent_harness.capabilities.skills.user_skills_dir"
    monkeypatch.setattr(skills, lambda: home / ".agents" / "skills")
    for module in ("mcp", "command"):
        name = f"agent_harness.capabilities.{module}.mcp_servers_file"
        monkeypatch.setattr(name, lambda: home / "mcp.json")
    monkeypatch.setattr("agent_harness.capabilities.oauth.store_dir", lambda: home / "oauth")
    return home
