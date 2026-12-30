"""The harness reads what the settings window (`apps/settings`) writes to `scope.yaml`.

The file is one that the window's own tests compare with what they write.
"""

from pathlib import Path

from agent_harness.permissions import load_scope
from agent_harness.permissions.paths import PathAccess

WRITTEN = Path(__file__).parents[1] / "apps/settings/core/tests/written.yaml"


def test_the_harness_reads_what_the_window_set(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    app = home / "src/app"
    for name in ("src/app/private/notes", "src/app/vendor", "src/lib/docs"):
        (home / name).mkdir(parents=True)

    scope = load_scope(app, user_file=WRITTEN, governance_file=tmp_path / "none.yaml")

    rules = scope.filesystem.rules(app)
    expected = {
        "src/app/main.py": PathAccess.WRITE,
        "src/app/private/plan.md": PathAccess.NONE,
        "src/app/private/notes/n.md": PathAccess.WRITE,
        "src/app/vendor/lib.py": PathAccess.READ,
        "src/lib/lib.py": PathAccess.READ,
        "src/lib/docs/d.md": PathAccess.WRITE,
        "src/other": None,
    }
    assert {name: rules.at(str(home / name)) for name in expected} == expected
    assert dict(scope.services.ssh.hosts) == {"build-box": "read", "deploy@web": "write"}
