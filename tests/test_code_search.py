from pathlib import Path

import pytest

from agent_harness.tools import code_search as cs

ROOT = Path(__file__).parent / "fixtures" / "repo_py"


def test_outline_python_nests_methods():
    out = cs.outline(ROOT, "pkg/cart.py")
    assert "6-15  class Cart:" in out
    assert "  10-11  def add(self, name, price, qty=1):" in out
    assert "18-22  async def checkout(cart, code=None):" in out


def test_outline_typescript_covers_arrow_functions():
    out = cs.outline(ROOT, "app.ts")
    for expected in (
        "interface User",
        "class UserStore",
        "add(user: User)",
        "function findUser",
        "greet =",
    ):
        assert expected in out


def test_find_symbol_locates_definition_only():
    out = cs.find_symbol(ROOT, "apply_discount")
    assert out.splitlines() == ["pkg/pricing.py:4-8  [def] def apply_discount(amount, code):"]


def test_find_symbol_reports_miss():
    assert "No definition" in cs.find_symbol(ROOT, "does_not_exist")


def test_search_pattern_finds_call_sites():
    out = cs.search_pattern(ROOT, "apply_discount($$$A)", "python")
    assert out == "pkg/cart.py:15-15  apply_discount(subtotal, code)"


def test_search_pattern_no_match_explains():
    assert "No matches in" in cs.search_pattern(ROOT, "nothing_here($A)", "python")


def test_search_text_and_read_span():
    assert "pkg/cart.py:21:" in cs.search_text(ROOT, "negative total")
    span = cs.read_span(ROOT, "pkg/pricing.py", 4, 5)
    assert span.splitlines()[0] == "pkg/pricing.py:4-5"
    assert "    4  def apply_discount(amount, code):" in span


def test_paths_cannot_leave_workspace():
    with pytest.raises(cs.ToolInputError):
        cs.read_span(ROOT, "../../../pyproject.toml")


def test_tools_return_errors_as_text():
    tools = {t.name: t for t in cs.make_code_tools(ROOT)}
    assert tools["read_span"].invoke({"path": "../x"}).startswith("Error:")
    assert tools["outline"].invoke({"path": "missing.py"}).startswith("Error:")
