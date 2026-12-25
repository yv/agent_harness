"""The project's `AGENTS.md` in the orchestrator's system prompt."""

from fakes import ScriptedModel
from langchain_core.messages import AIMessage

from agent_harness.bundle import load_bundle
from agent_harness.models import ModelSet
from agent_harness.permissions import default_policy
from agent_harness.runtime import HarnessContext, build_orchestrator
from agent_harness.runtime.instructions import MAX_CHARS, find_instructions, project_instructions


def gate(cwd):
    return default_policy().orchestrator_gate("ask", cwd)


def repository(tmp_path):
    root = tmp_path / "repo"
    inner = root / "packages" / "app"
    inner.mkdir(parents=True)
    (root / ".git").mkdir()
    return root, inner


def test_files_from_the_repository_root_down_to_the_workspace(tmp_path):
    root, inner = repository(tmp_path)
    (tmp_path / "AGENTS.md").write_text("outside the repository")
    (root / "AGENTS.md").write_text("Use tabs.")
    (inner / "AGENTS.md").write_text("Use spaces. {{files}} {{cwd}}")
    found = find_instructions(inner, gate(inner))
    assert [text for _, text in found] == ["Use tabs.", "Use spaces. {{files}} {{cwd}}"]
    section = project_instructions("Rules:\n{{files}}", inner, gate(inner))
    assert section.startswith(f'Rules:\n<project_instructions path="{root / "AGENTS.md"}">')
    assert section.count("Use tabs.") == 1


def test_claude_md_is_read_only_where_there_is_no_agents_md(tmp_path):
    root, inner = repository(tmp_path)
    (root / "CLAUDE.md").write_text("root, Claude")
    (inner / "CLAUDE.md").write_text("inner, Claude")
    assert [t for _, t in find_instructions(inner, gate(inner))] == [
        "root, Claude",
        "inner, Claude",
    ]
    (inner / "AGENTS.md").write_text("inner, agents")
    assert [t for _, t in find_instructions(inner, gate(inner))] == [
        "root, Claude",
        "inner, agents",
    ]


def test_links_to_other_places_and_credentials_are_not_followed(tmp_path):
    root, inner = repository(tmp_path)
    (tmp_path / "notes").write_text("private")
    (root / "AGENTS.md").symlink_to(tmp_path / "notes")
    (root / ".env").write_text("TOKEN=x")
    (inner / "AGENTS.md").symlink_to(root / ".env")
    assert find_instructions(inner, gate(inner)) == []


def test_the_outer_file_is_cut_first(tmp_path):
    root, inner = repository(tmp_path)
    (root / "AGENTS.md").write_text("o" * MAX_CHARS)
    (inner / "AGENTS.md").write_text("i" * 1000)
    section = project_instructions("{{files}}", inner, gate(inner))
    assert "i" * 1000 in section
    assert "o" * (MAX_CHARS - 1000) in section and "o" * (MAX_CHARS - 999) not in section
    assert f"Read the rest in `{root / 'AGENTS.md'}`" in section


async def test_the_orchestrator_gets_them_and_a_project_without_any_changes_nothing(tmp_path):
    root, _ = repository(tmp_path)
    bundle = load_bundle()

    async def system_prompt() -> str:
        model = ScriptedModel(replies=[AIMessage(content="Hello.")])
        models = ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model})
        ctx = HarnessContext(
            bundle=bundle, models=models, cwd=root, handoff_dir=tmp_path / "handoffs"
        )
        await build_orchestrator(ctx).ainvoke({"messages": [("user", "hi")]})
        return model.seen[0][0].text

    assert "Project instructions" not in await system_prompt()
    (root / "AGENTS.md").write_text("Run `make check` before you finish.")
    prompt = await system_prompt()
    assert "## Project instructions" in prompt and "Run `make check`" in prompt
