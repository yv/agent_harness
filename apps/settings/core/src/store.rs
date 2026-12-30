//! The file itself: read it, change the entry of one project, write it back.

use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

use serde::Serialize;
use serde_yaml_ng::Value;

use crate::edit;
use crate::model::{self, Access, Host, Lists, Project, Rule, Source};
use crate::paths::{Places, real_path};
use crate::repositories::RepositoryPolicy;

#[derive(Debug, Serialize)]
pub struct Overview {
    pub file: String,
    pub exists: bool,
    pub projects: Vec<Project>,
    /// Names what the text of the file was; a change is only written over the same text.
    pub version: String,
}

pub struct ScopeFile {
    places: Places,
}

const CHANGED: &str =
    "scope.yaml was changed by something else in the meantime. Reload to see the new state.";

impl ScopeFile {
    pub fn new(places: Places) -> ScopeFile {
        ScopeFile { places }
    }

    pub fn places(&self) -> &Places {
        &self.places
    }

    fn read(&self) -> Result<Option<String>, String> {
        match fs::read_to_string(&self.places.scope_file) {
            Ok(text) => Ok(Some(text)),
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
            Err(e) => Err(format!(
                "Cannot read {}: {e}",
                self.places.scope_file.display()
            )),
        }
    }

    pub fn overview(&self) -> Result<Overview, String> {
        let text = self.read()?;
        let data = parse(text.as_deref().unwrap_or_default())?;
        let projects = keys(&data)?
            .iter()
            .map(|key| self.project(&data, key))
            .collect::<Result<_, _>>()?;
        Ok(Overview {
            file: self.places.scope_file.display().to_string(),
            exists: text.is_some(),
            projects,
            version: text.unwrap_or_default(),
        })
    }

    fn project(&self, data: &Value, key: &str) -> Result<Project, String> {
        let path = self.places.resolve(key, None).ok_or(format!(
            "The project {key:?} has to be an absolute path or start with ~/"
        ))?;
        let own = data.get("projects").and_then(|p| p.get(key));
        let environment = own
            .and_then(|o| o.get("environment"))
            .or(data.get("environment"));
        let problem = |e| format!("scope.yaml, project {key}: {e}");
        let general = Lists::of(Some(data), &self.places, None).map_err(problem)?;
        let lists = Lists::of(own, &self.places, Some(&path)).map_err(problem)?;
        Ok(Project {
            key: key.into(),
            exists: path.is_dir(),
            container: environment.and_then(Value::as_str) == Some("container"),
            rules: model::rules(&path, &general, &lists),
            hosts: model::hosts(Some(data), own).map_err(problem)?,
            general: model::rules(&path, &general, &Lists::default()),
            general_hosts: model::hosts(Some(data), None).map_err(problem)?,
            repositories: RepositoryPolicy::from_scope(own).map_err(problem)?,
            general_repositories: RepositoryPolicy::from_scope(Some(data)).map_err(problem)?,
            path: path.to_string_lossy().into_owned(),
        })
    }

    /// Add an entry for a folder. One that is there already is returned as it is.
    pub fn add(&self, folder: &Path) -> Result<String, String> {
        let folder = real_path(folder);
        if !folder.is_dir() {
            return Err(format!("{} is not a folder", folder.display()));
        }
        if folder.to_str().is_none() {
            return Err("The name of this folder is not valid text.".into());
        }
        if folder == real_path(&self.places.home) || folder.parent().is_none() {
            return Err(
                "Choose the folder of one project, not the home directory or the whole disk."
                    .into(),
            );
        }
        let text = self.read()?.unwrap_or_default();
        let data = parse(&text)?;
        for key in keys(&data)? {
            if self.places.resolve(&key, None).as_ref() == Some(&folder) {
                return Ok(key);
            }
        }
        let key = self.places.written(&folder);
        let empty = Value::Mapping(Default::default());
        self.change(&text, &data, &[(vec!["projects", &key], Some(empty))], 0)?;
        Ok(key)
    }

    pub fn remove(&self, key: &str, version: &str) -> Result<(), String> {
        let (text, data) = self.same(version)?;
        self.change(&text, &data, &[(vec!["projects", key], None)], 0)
    }

    /// Write the access of one project. `version` is that of the overview it was made from.
    pub fn save(&self, project: &Project, version: &str) -> Result<(), String> {
        let (text, data) = self.same(version)?;
        let key = project.key.as_str();
        if !keys(&data)?.iter().any(|k| k == key) {
            return Err(CHANGED.into());
        }
        let known = self.project(&data, key)?;
        let less = project.rules.iter().any(|r| r.access != Access::Write);
        if known.container && less {
            return Err("This project runs in a container, which does not enforce off-limits and read-only parts yet. The harness would not start with them.".into());
        }
        if let Some(host) = project.hosts.iter().find(|h| !model::is_ssh_host(&h.name)) {
            return Err(format!("{:?} is not a host name or user@host", host.name));
        }
        let path = PathBuf::from(&known.path);
        let own = data.get("projects").and_then(|p| p.get(key));
        let general = Lists::of(Some(&data), &self.places, None)?;
        let lists = Lists::of(own, &self.places, Some(&path))?;
        let mut hosts = serde_yaml_ng::Mapping::new();
        for host in project.hosts.iter().filter(|h| h.source == Source::Project) {
            let access = match host.access {
                Access::Deny => "deny",
                Access::Read => "read",
                Access::Write => "write",
            };
            hosts.insert(host.name.clone().into(), access.into());
        }
        let hosts = (!hosts.is_empty()).then_some(Value::Mapping(hosts));
        if let Some(repositories) = &project.repositories {
            repositories.validate()?;
        }
        let repository_change = if known.repositories != project.repositories {
            let repositories = project
                .repositories
                .as_ref()
                .map(serde_yaml_ng::to_value)
                .transpose()
                .map_err(|error| error.to_string())?;
            Some((vec!["projects", key, "repositories"], repositories))
        } else {
            None
        };
        // A silent entry can begin to count next to the new ones. Then it is left out.
        for keep_silent in [true, false] {
            let mut changes = Vec::new();
            let new = model::lists(
                &path,
                &project.rules,
                &general,
                &lists,
                &self.places,
                keep_silent,
            )?;
            for (name, list) in new {
                let list =
                    list.map(|l| Value::Sequence(l.into_iter().map(Value::String).collect()));
                changes.push((vec!["projects", key, "filesystem", name], list));
            }
            let place = vec!["projects", key, "services", "ssh", "hosts"];
            changes.push((place, hosts.clone()));
            changes.extend(repository_change.clone());
            let (text, data) = apply(&text, &data, &changes, 2)?;
            // What the harness will make of the file has to be what the window shows.
            if agrees(&self.project(&data, key)?, project) {
                return self.write(&text);
            }
        }
        Err("These settings cannot be expressed in scope.yaml. Nothing was written.".into())
    }

    fn same(&self, version: &str) -> Result<(String, Value), String> {
        let text = self.read()?.unwrap_or_default();
        if text != version {
            return Err(CHANGED.into());
        }
        let data = parse(&text)?;
        Ok((text, data))
    }

    fn change(
        &self,
        text: &str,
        data: &Value,
        changes: &[Change<'_>],
        keep: usize,
    ) -> Result<(), String> {
        let (text, _) = apply(text, data, changes, keep)?;
        self.write(&text)
    }

    /// Replaces the file in one step. A link, as dotfile managers make them, stays a link.
    fn write(&self, text: &str) -> Result<(), String> {
        let target = real_path(&self.places.scope_file);
        let problem = |e: std::io::Error| format!("Cannot write {}: {e}", target.display());
        let directory = target.parent().ok_or("scope.yaml has no directory")?;
        fs::create_dir_all(directory).map_err(problem)?;
        let mut file = tempfile::NamedTempFile::new_in(directory).map_err(problem)?;
        file.write_all(text.as_bytes()).map_err(problem)?;
        if let Ok(old) = fs::metadata(&target) {
            file.as_file()
                .set_permissions(old.permissions())
                .map_err(problem)?;
        }
        file.as_file().sync_all().map_err(problem)?;
        file.persist(&target).map_err(|e| problem(e.error))?;
        Ok(())
    }
}

type Change<'a> = (Vec<&'a str>, Option<Value>);

/// The text and the data after the changes, which are checked to be the same.
fn apply(
    text: &str,
    data: &Value,
    changes: &[Change<'_>],
    keep: usize,
) -> Result<(String, Value), String> {
    let mut text = text.to_string();
    let mut data = data.clone();
    if text.trim().is_empty() {
        text = "schema: 1\n".into();
        data = parse(&text)?;
    }
    for (path, value) in changes {
        let old = path.iter().try_fold(&data, |v, key| v.get(*key));
        if old == value.as_ref() {
            continue;
        }
        let wanted = edit::with(Some(&data), path, value.as_ref()).unwrap_or(Value::Null);
        text = edit::set(&text, &data, path, value.as_ref(), keep)?;
        let found = parse(&text).map_err(|_| BY_HAND)?;
        if tidy(&found) != tidy(&wanted) {
            return Err(BY_HAND.into());
        }
        data = found;
    }
    Ok((text, data))
}

const BY_HAND: &str = "scope.yaml is written in a way that this window cannot change safely. Nothing was written; change this project in the file.";

/// Without empty mappings and nulls, which say nothing here.
fn tidy(value: &Value) -> Option<Value> {
    match value {
        Value::Null => None,
        Value::Mapping(map) => {
            let map: serde_yaml_ng::Mapping = map
                .iter()
                .filter_map(|(k, v)| Some((k.clone(), tidy(v)?)))
                .collect();
            (!map.is_empty()).then_some(Value::Mapping(map))
        }
        other => Some(other.clone()),
    }
}

/// Whether the file gives what the window shows. General settings can begin to count, for a place
/// that the project did not reach before. They are the user's own, and the window shows them next.
fn agrees(written: &Project, shown: &Project) -> bool {
    let rule = |r: &Rule| (r.path.clone(), r.access);
    let host = |h: &Host| (h.name.clone(), h.access);
    written.repositories == shown.repositories
        && shown
            .rules
            .iter()
            .all(|r| written.rules.iter().any(|w| rule(w) == rule(r)))
        && shown
            .hosts
            .iter()
            .all(|h| written.hosts.iter().any(|w| host(w) == host(h)))
        && written.rules.iter().all(|w| {
            let known = shown.rules.iter().any(|r| r.path == w.path);
            known || (w.source == Source::Default && w.access != Access::Write)
        })
        && written.hosts.iter().all(|w| {
            let known = shown.hosts.iter().any(|h| h.name == w.name);
            known || w.source == Source::Default
        })
}

fn parse(text: &str) -> Result<Value, String> {
    let data: Value = if text.trim().is_empty() {
        Value::Null
    } else {
        serde_yaml_ng::from_str(text).map_err(|e| format!("scope.yaml is not valid YAML: {e}"))?
    };
    if !data.is_mapping() && !data.is_null() {
        return Err("scope.yaml has to be a mapping".into());
    }
    if has_merge(&data) {
        // The harness follows `<<`, and this parser does not.
        return Err(
            "scope.yaml uses YAML merge keys (<<), which this window does not read.".into(),
        );
    }
    Ok(data)
}

fn has_merge(value: &Value) -> bool {
    match value {
        Value::Mapping(map) => map
            .iter()
            .any(|(k, v)| k.as_str() == Some("<<") || has_merge(v)),
        Value::Sequence(items) => items.iter().any(has_merge),
        _ => false,
    }
}

fn keys(data: &Value) -> Result<Vec<String>, String> {
    match data.get("projects") {
        None | Some(Value::Null) => Ok(vec![]),
        Some(Value::Mapping(map)) => map
            .keys()
            .map(|k| {
                k.as_str()
                    .map(String::from)
                    .ok_or("projects has a key that is no path".into())
            })
            .collect(),
        Some(_) => Err("scope.yaml: projects has to map folders to settings".into()),
    }
}
