use std::fs;
use std::path::{Path, PathBuf};

use scope_file::{Access, Host, Places, Project, Rule, ScopeFile, Source, ssh_config_hosts};

use Access::{Deny, Read, Write};

#[test]
fn repository_edits_preserve_other_services_and_global_defaults() {
    let home = Home::new(
        "schema: 1\nrepositories: {default: readonly}\nprojects:\n  ~/src/app:\n    services:\n      # Keep the existing service rules.\n      github: {repos: [example/app], allow_read: true}\n",
    );
    let file = home.file();
    let overview = file.overview().unwrap();
    let mut project = overview.projects[0].clone();
    let narrowed = serde_json::json!({
        "default": "closed",
        "hosts": {
            "github.com": {"accounts": {"example": {"repos": {"app": "durable"}}}},
            "forge.example": {"accounts": {"team": {"default": "readonly", "repos": {"app": "durable"}}}}
        }
    });
    project.repositories = serde_json::from_value(narrowed.clone()).unwrap();
    file.save(&project, &overview.version).unwrap();
    assert!(home.text().contains("repositories: {default: readonly}"));
    assert!(home.text().contains("# Keep the existing service rules."));
    let overview = file.overview().unwrap();
    let mut saved = overview.projects[0].clone();
    assert_eq!(serde_json::to_value(&saved.repositories).unwrap(), narrowed);
    saved.repositories = None;
    file.save(&saved, &overview.version).unwrap();
    assert!(home.project().repositories.is_none());
    assert_eq!(
        serde_json::to_value(home.project().general_repositories).unwrap(),
        serde_json::json!({"default": "readonly"})
    );
}

struct Home {
    _directory: tempfile::TempDir,
    root: PathBuf,
}

impl Home {
    fn new(text: &str) -> Home {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().canonicalize().unwrap();
        for name in [
            "src/app/private/notes",
            "src/app/vendor",
            "src/lib/docs",
            "secrets",
            ".config",
        ] {
            fs::create_dir_all(root.join(name)).unwrap();
        }
        let home = Home {
            _directory: directory,
            root,
        };
        if !text.is_empty() {
            fs::create_dir_all(home.root.join(".config/agent-harness")).unwrap();
            fs::write(home.scope(), text).unwrap();
        }
        home
    }

    fn scope(&self) -> PathBuf {
        self.root.join(".config/agent-harness/scope.yaml")
    }

    fn file(&self) -> ScopeFile {
        ScopeFile::new(Places {
            home: self.root.clone(),
            scope_file: self.scope(),
        })
    }

    fn text(&self) -> String {
        fs::read_to_string(self.scope()).unwrap()
    }

    fn project(&self) -> Project {
        self.file().overview().unwrap().projects.remove(0)
    }

    fn rule(&self, path: &str, access: Access) -> Rule {
        Rule {
            path: self.root.join(path).to_str().unwrap().into(),
            access,
            source: Source::Project,
        }
    }

    /// Set rules as the window does, and give back what is in the file then.
    fn save(&self, rules: &[(&str, Access)], hosts: &[(&str, Access)]) -> Result<Project, String> {
        let overview = self.file().overview()?;
        let mut project = overview.projects[0].clone();
        for (path, access) in rules {
            let rule = self.rule(path, *access);
            project.rules.retain(|r| r.path != rule.path);
            project.rules.push(rule);
        }
        for (name, access) in hosts {
            project.hosts.retain(|h| h.name != *name);
            project.hosts.push(Host {
                name: (*name).into(),
                access: *access,
                source: Source::Project,
            });
        }
        self.file().save(&project, &overview.version)?;
        Ok(self.project())
    }
}

fn short(home: &Home, project: &Project) -> Vec<(String, Access)> {
    let name = |p: &str| {
        Path::new(p)
            .strip_prefix(&home.root)
            .unwrap()
            .to_str()
            .unwrap()
            .to_string()
    };
    project
        .rules
        .iter()
        .map(|r| (name(&r.path), r.access))
        .collect()
}

#[test]
fn a_first_project_makes_the_file() {
    let home = Home::new("");
    assert!(!home.file().overview().unwrap().exists);
    let key = home.file().add(&home.root.join("src/app")).unwrap();
    assert_eq!(key, "~/src/app");
    assert_eq!(home.text(), "schema: 1\nprojects:\n  ~/src/app: {}\n");
    assert_eq!(home.file().add(&home.root.join("src/app")).unwrap(), key);
    home.save(
        &[
            ("src/app/private", Deny),
            ("src/app/private/notes", Write),
            ("src/app/vendor", Read),
            ("src/lib", Read),
            ("src/lib/docs", Write),
        ],
        &[("build-box", Read), ("deploy@web", Write)],
    )
    .unwrap();
    // `tests/test_settings_app.py` checks what the harness makes of the same file.
    assert_eq!(home.text(), include_str!("written.yaml"));
}

const BY_HAND: &str = "# my settings
schema: 1
network:
  mode: allowlist   # for docs
  hosts: [docs.example.com]
filesystem:
  read_roots: [\"~/src/lib\"]
  deny_roots:
  - ~/secrets
projects:
  # the app
  \"~/src/app\":
    filesystem:
      # generated, do not touch
      deny_roots:
        - private # plans
        - ~/src/app/gone
    services: {github: {repos: [me/app], allow_read: true}}

  # another
  ~/src/other:
    environment: container
# the end
";

#[test]
fn comments_and_other_settings_stay() {
    let home = Home::new(BY_HAND);
    let project = home
        .save(&[("src/app/vendor", Read)], &[("prod", Deny)])
        .unwrap();
    assert_eq!(
        short(&home, &project),
        [
            ("secrets".into(), Deny),
            ("src/app/gone".into(), Deny),
            ("src/app/private".into(), Deny),
            ("src/app/vendor".into(), Read),
            ("src/lib".into(), Read),
        ]
    );
    let text = home.text();
    for kept in [
        "# my settings\n",
        "  mode: allowlist   # for docs\n",
        "  # the app\n  \"~/src/app\":\n    filesystem:\n      # generated, do not touch\n",
        "        - private # plans\n        - ~/src/app/gone\n      read_only_roots:\n        - ~/src/app/vendor\n",
        "\n  # another\n  ~/src/other:\n    environment: container\n# the end\n",
        "me/app",
    ] {
        assert!(text.contains(kept), "{kept:?} is not in\n{text}");
    }
    // The general read root still applies: nothing about it was changed.
    assert_eq!(text.matches("read_roots").count(), 1);
}

#[test]
fn taking_everything_back_gives_the_file_from_before() {
    let before = BY_HAND.replace(
        "    services: {github: {repos: [me/app], allow_read: true}}\n",
        "",
    );
    let home = Home::new(&before);
    home.save(&[("src/app/vendor", Read)], &[("prod", Deny)])
        .unwrap();
    let overview = home.file().overview().unwrap();
    let mut project = overview.projects[0].clone();
    project.hosts.clear();
    project.rules.retain(|r| !r.path.ends_with("vendor"));
    home.file().save(&project, &overview.version).unwrap();
    assert_eq!(home.text(), before);
}

#[test]
fn saving_what_is_there_changes_nothing() {
    let home = Home::new(BY_HAND);
    home.save(&[], &[]).unwrap();
    assert_eq!(home.text(), BY_HAND);
}

#[test]
fn a_general_rule_is_replaced_for_one_project() {
    let home = Home::new(BY_HAND);
    let project = home
        .save(&[("secrets", Read), ("src/lib", Write)], &[])
        .unwrap();
    assert!(short(&home, &project).contains(&("secrets".into(), Read)));
    assert!(short(&home, &project).contains(&("src/lib".into(), Write)));
    assert!(home.text().contains("  deny_roots:\n  - ~/secrets\n"));
}

#[test]
fn a_general_root_is_taken_away_from_one_project() {
    let home = Home::new(BY_HAND);
    let overview = home.file().overview().unwrap();
    let mut project = overview.projects[0].clone();
    project.rules.retain(|r| !r.path.ends_with("src/lib"));
    home.file().save(&project, &overview.version).unwrap();
    assert!(home.text().contains("      read_roots: []\n"));
    assert!(
        !short(&home, &home.project())
            .iter()
            .any(|(p, _)| p == "src/lib")
    );
}

#[test]
fn a_whole_project_can_be_read_only() {
    let home = Home::new("projects: {~/src/app: }\n");
    let project = home
        .save(&[("src/app", Read), ("src/app/vendor", Write)], &[])
        .unwrap();
    assert_eq!(
        short(&home, &project),
        [("src/app".into(), Read), ("src/app/vendor".into(), Write)]
    );
    assert!(home.save(&[("src/app", Deny)], &[]).is_err());
}

#[test]
fn a_change_from_elsewhere_is_not_overwritten() {
    let home = Home::new(BY_HAND);
    let overview = home.file().overview().unwrap();
    let changed = BY_HAND.replace("# the end", "# edited");
    fs::write(home.scope(), &changed).unwrap();
    assert!(
        home.file()
            .save(&overview.projects[0], &overview.version)
            .unwrap_err()
            .contains("Reload")
    );
    assert!(home.file().remove("~/src/app", &overview.version).is_err());
    assert_eq!(home.text(), changed);
}

#[test]
fn removing_a_project_leaves_the_others() {
    let home = Home::new(BY_HAND);
    let version = home.file().overview().unwrap().version;
    home.file().remove("~/src/app", &version).unwrap();
    let text = home.text();
    assert!(!text.contains("src/app") && text.contains("  # another\n  ~/src/other:\n"));
    assert_eq!(home.file().overview().unwrap().projects.len(), 1);
}

#[test]
fn a_container_project_takes_no_closed_parts() {
    let home = Home::new("environment: container\nprojects:\n  ~/src/app: {}\n");
    assert!(home.project().container);
    assert!(
        home.save(&[("src/app/private", Deny)], &[])
            .unwrap_err()
            .contains("container")
    );
    home.save(&[("src/lib", Write)], &[]).unwrap();
}

#[test]
fn files_that_are_not_understood_stay_as_they_are() {
    for text in [
        "projects: [a]\n",
        "projects:\n  ~/src/app: {filesystem: {deny_roots: nothing}}\n",
        "projects:\n  relative/path: {}\n",
        "x: &a {b: 1}\nprojects:\n  ~/src/app:\n    <<: *a\n",
        "a: b: c\n",
        "- list\n",
    ] {
        let home = Home::new(text);
        assert!(home.file().overview().is_err(), "{text}");
        assert_eq!(home.text(), text);
    }
}

#[test]
fn an_anchor_that_would_get_lost_is_an_error() {
    let text =
        "projects:\n  ~/src/app: &x {filesystem: {deny_roots: [private]}}\n  ~/src/lib: *x\n";
    let home = Home::new(text);
    assert!(
        home.save(&[("src/app/vendor", Read)], &[])
            .unwrap_err()
            .contains("by hand")
            || home.text() == text
    );
    assert_eq!(home.text(), text);
}

#[cfg(unix)]
#[test]
fn a_linked_file_and_its_rights_stay() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let home = Home::new(BY_HAND);
    let real = home.root.join("dotfiles.yaml");
    fs::rename(home.scope(), &real).unwrap();
    symlink(&real, home.scope()).unwrap();
    fs::set_permissions(&real, fs::Permissions::from_mode(0o640)).unwrap();
    home.save(&[("src/app/vendor", Read)], &[]).unwrap();
    assert!(fs::symlink_metadata(home.scope()).unwrap().is_symlink());
    assert!(fs::read_to_string(&real).unwrap().contains("vendor"));
    assert_eq!(
        fs::metadata(&real).unwrap().permissions().mode() & 0o777,
        0o640
    );
}

#[test]
fn odd_names_are_quoted() {
    let home = Home::new("projects:\n  ~/src/app: {}\n");
    let names = [
        "src/app/a: b",
        "src/app/c #d",
        "src/app/it's \"x\"",
        "src/app/ü",
    ];
    let rules: Vec<_> = names.iter().map(|n| (*n, Deny)).collect();
    let project = home.save(&rules, &[("10.0.0.1", Read)]).unwrap();
    assert_eq!(project.rules.len(), names.len(), "{}", home.text());
    home.save(&[("src/app/more", Read)], &[("on", Read)])
        .unwrap();
    assert!(home.text().contains("\"on\": read"));
    // The harness strips the entries, so such a name would be another one there.
    assert!(home.save(&[("src/app/trailing ", Deny)], &[]).is_err());
}

#[test]
fn hosts_from_the_ssh_config() {
    let home = Home::new("");
    fs::create_dir(home.root.join(".ssh")).unwrap();
    let text =
        "Host web build-box\n  HostName 10.0.0.1\nhost=db\nHost *.internal !x *\nMatch host y\n";
    fs::write(home.root.join(".ssh/config"), text).unwrap();
    assert_eq!(ssh_config_hosts(&home.root), ["web", "build-box", "db"]);
}
