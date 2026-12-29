import pytest
from fakes import FIXTURE_REPO as ROOT

from agent_harness.bundle import load_bundle
from agent_harness.tools import code_search as cs


def test_outline_python_nests_methods():
    out = cs.outline(ROOT, "pkg/cart.py")
    assert "6-15  class Cart:" in out.text
    assert "  10-11  def add(self, name, price, qty=1):" in out.text
    assert "18-22  async def checkout(cart, code=None):" in out.text
    # Only signature lines count as seen.
    assert ("pkg/cart.py", 10, 10) in out.spans


def test_outline_typescript_covers_arrow_functions():
    out = cs.outline(ROOT, "app.ts").text
    for expected in (
        "interface User",
        "class UserStore",
        "add(user: User)",
        "function findUser",
        "greet =",
    ):
        assert expected in out


def test_definitions_carry_qualified_names():
    source = (ROOT / "pkg/cart.py").read_text()
    names = [d.qualified for d in cs.definitions(source, "python")]
    assert names == ["Cart", "Cart.__init__", "Cart.add", "Cart.total", "checkout"]
    defs = cs.definitions(source, "python")
    assert cs.enclosing_definition(defs, 14, 14).qualified == "Cart.total"
    assert cs.enclosing_definition(defs, 3, 3) is None


def test_find_symbol_locates_definition_only():
    out = cs.find_symbol(ROOT, "apply_discount")
    assert out.text.splitlines() == ["pkg/pricing.py:4-8  [def] def apply_discount(amount, code):"]
    assert "No definition" in cs.find_symbol(ROOT, "does_not_exist").text


def test_find_references_separates_definition_from_uses():
    out = cs.find_references(ROOT, "apply_discount").text
    assert "Defined at:\npkg/pricing.py:4" in out
    assert "pkg/cart.py:3  [import] from pkg.pricing import apply_discount" in out
    assert "pkg/cart.py:15  [call] return apply_discount(subtotal, code)" in out
    assert "No references" in cs.find_references(ROOT, "does_not_exist").text


def test_search_pattern_finds_call_sites():
    out = cs.search_pattern(ROOT, "apply_discount($$$A)", "python")
    assert out.text == "pkg/cart.py:15-15  apply_discount(subtotal, code)"
    assert "No matches in" in cs.search_pattern(ROOT, "nothing_here($A)", "python").text


def test_search_rule_expresses_relations():
    rule = "pattern: raise $E($$$A)\ninside:\n  kind: function_definition\n  stopBy: end\n"
    out = cs.search_rule(ROOT, rule, "python")
    assert out.text == 'pkg/cart.py:21-21  raise ValueError("negative total")'
    with pytest.raises(cs.ToolInputError, match="invalid rule"):
        cs.search_rule(ROOT, "kindd: x", "python")
    with pytest.raises(cs.ToolInputError, match="YAML mapping"):
        cs.search_rule(ROOT, "just text", "python")


def test_search_text_and_read_span():
    assert "pkg/cart.py:21:" in cs.search_text(ROOT, "negative total").text
    span = cs.read_span(ROOT, "pkg/pricing.py", 4, 5)
    assert span.text.splitlines()[0] == "pkg/pricing.py:4-5"
    assert "    4  def apply_discount(amount, code):" in span.text
    assert span.spans == [("pkg/pricing.py", 4, 5)]


def test_list_dir_folds_deep_directories():
    shallow = cs.list_dir(ROOT, "", 1).text
    assert shallow.splitlines()[0] == "./  (4 files)"
    assert "pkg/  (3 files)" in shallow
    assert "  cart.py" in cs.list_dir(ROOT, "", 2).text


def test_paths_cannot_leave_workspace():
    with pytest.raises(cs.ToolInputError):
        cs.read_span(ROOT, "../../../pyproject.toml")


def test_tools_use_bundle_descriptions_and_return_errors_as_text():
    bundle = load_bundle()
    shown = []
    tools = {
        t.name: t
        for t in cs.make_code_tools(
            ROOT, cs.CODE_TOOL_NAMES, bundle.tool_descriptions, on_spans=shown.extend
        )
    }
    assert set(tools) == set(cs.CODE_TOOL_NAMES)
    assert tools["outline"].description == bundle.tool_descriptions["outline"]
    assert tools["read_span"].invoke({"path": "../x"}).startswith("Error:")
    tools["read_span"].invoke({"path": "pkg/pricing.py", "start": 1, "end": 2})
    assert shown == [("pkg/pricing.py", 1, 2)]


def test_credential_files_are_left_out_of_content_searches(tmp_path):
    (tmp_path / "a.py").write_text("API_KEY = 1\n")
    (tmp_path / "server.key").write_text("API_KEY\n")
    (tmp_path / ".env").write_text("API_KEY=hunter2\n")
    (tmp_path / ".webui_secret_key").write_text("API_KEY=webui-token\n")
    (tmp_path / ".open-webui").mkdir()
    (tmp_path / ".open-webui/conversation.json").write_text("API_KEY=private-conversation\n")
    for glob in ("", "*", ".env", "*.key"):
        text = cs.search_text(tmp_path, "API_KEY", glob=glob).text
        assert "hunter2" not in text and "server.key" not in text
        assert "webui-token" not in text and "private-conversation" not in text
    assert cs.files_mentioning(tmp_path, "API_KEY") == ["a.py"]
    for path in (".env", "server.key", ".webui_secret_key", ".open-webui/conversation.json"):
        with pytest.raises(cs.ToolInputError, match="credential file"):
            cs.read_span(tmp_path, path)
        with pytest.raises(cs.ToolInputError, match="credential file"):
            cs.search_text(tmp_path, "API", path=path)
    # Names may be shown.
    assert "server.key" in cs.list_dir(tmp_path).text
