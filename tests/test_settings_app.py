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


def test_inspect_permissions_reports_effective_scope_and_ceilings(tmp_path, monkeypatch, capsys):
    import json

    import yaml

    from agent_harness.permissions.scope_command import inspect_permissions

    ws = tmp_path / "ws"
    (ws / "private").mkdir(parents=True)
    user_file = tmp_path / "user-scope.yaml"
    user_file.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "filesystem": {"cache_mode": "workspace"},
                "network": {
                    "mode": "allowlist",
                    "hosts": ["api.example.com"],
                    "deny_hosts": ["evil.example"],
                },
                "services": {
                    "ssh": {"hosts": {"web": "write", "db": "read"}},
                    "kubernetes": {
                        "contexts": ["staging"],
                        "namespaces": ["app"],
                        "verbs": ["get"],
                    },
                    "aws": {"profiles": ["dev"], "regions": ["eu-west-1"], "verbs": ["s3:ls"]},
                },
            }
        ),
        encoding="utf-8",
    )
    gov_file = tmp_path / "gov-scope.yaml"
    gov_file.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "filesystem": {"deny_roots": [str(ws / "private")]},
                "services": {"ssh": {"hosts": {"web": "read"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HARNESS_GOVERNANCE_SCOPE", str(gov_file))
    monkeypatch.chdir(ws)

    assert inspect_permissions(user_file, None) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["environment"] == "local"
    assert report["governance_enforced"] is True
    assert report["filesystem"]["cache_mode"] == "workspace"
    assert any(
        r["path"].endswith("/private") and r["access"] == "deny"
        for r in report["filesystem"]["rules"]
    )
    assert report["ssh_hosts"] == {"web": "read"}
    assert report["network"]["mode"] == "allowlist"
    assert report["network"]["hosts"] == ["api.example.com"]
    assert report["network"]["deny_hosts"] == ["evil.example"]
    assert report["services"]["kubernetes"]["configured"] is True
    assert report["services"]["kubernetes"]["contexts"] == ["staging"]
    assert report["services"]["aws"]["configured"] is True
    assert report["services"]["aws"]["profiles"] == ["dev"]
    assert isinstance(report["toolchain_read_roots"], list)
    assert isinstance(report["protected_login_paths"], list) and report["protected_login_paths"]
