//! What a project may reach: from the lists in the file to one rule per place, and back.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_yaml_ng::Value;

use crate::paths::Places;
use crate::repositories::RepositoryPolicy;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Access {
    Deny,
    Read,
    Write,
}

/// Which part of the file says it: the project's entry, or the settings for all projects.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Source {
    Project,
    Default,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rule {
    pub path: String,
    pub access: Access,
    pub source: Source,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Host {
    pub name: String,
    pub access: Access,
    pub source: Source,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Project {
    /// The key in the file, `~/src/app`.
    pub key: String,
    pub path: String,
    pub exists: bool,
    /// Whether its sessions run in a container, which does not enforce `deny` and `read` yet.
    pub container: bool,
    /// Rules of both sources; for the same place the one of the project counts.
    pub rules: Vec<Rule>,
    pub hosts: Vec<Host>,
    /// What the settings for all projects say, also where the project says something else.
    pub general: Vec<Rule>,
    pub general_hosts: Vec<Host>,
    #[serde(default)]
    pub repositories: Option<RepositoryPolicy>,
    #[serde(default)]
    pub general_repositories: Option<RepositoryPolicy>,
}

pub fn is_ssh_host(name: &str) -> bool {
    let (user, host) = name
        .rsplit_once('@')
        .map_or((None, name), |(u, h)| (Some(u), h));
    let word = |s: &str, more: &str| {
        s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || more.contains(c))
    };
    host.starts_with(|c: char| c.is_ascii_alphanumeric())
        && word(host, ".:-")
        && user.is_none_or(|u| !u.is_empty() && !u.starts_with('-') && word(u, ".-"))
}

/// The lists of one `filesystem` section. `None`: the key is not there.
#[derive(Default)]
pub struct Lists {
    pub read: Option<Vec<(String, PathBuf)>>,
    pub write: Option<Vec<(String, PathBuf)>>,
    pub read_only: Vec<(String, PathBuf)>,
    pub deny: Vec<(String, PathBuf)>,
}

impl Lists {
    pub fn of(
        section: Option<&Value>,
        places: &Places,
        base: Option<&Path>,
    ) -> Result<Lists, String> {
        let list = |key: &str| -> Result<Option<Vec<(String, PathBuf)>>, String> {
            match section
                .and_then(|s| s.get("filesystem"))
                .and_then(|f| f.get(key))
            {
                None => Ok(None),
                Some(Value::Null) => Ok(Some(vec![])),
                Some(Value::Sequence(items)) => items
                    .iter()
                    .map(|item| {
                        let raw = item
                            .as_str()
                            .ok_or(format!("{key} has an entry that is no path"))?;
                        let path = places.resolve(raw, base).ok_or(format!(
                            "{key}: the path {raw:?} has to be absolute or start with ~/"
                        ))?;
                        Ok((raw.to_string(), path))
                    })
                    .collect::<Result<_, String>>()
                    .map(Some),
                Some(_) => Err(format!("{key} has to be a list")),
            }
        };
        Ok(Lists {
            read: list("read_roots")?,
            write: list("write_roots")?,
            read_only: list("read_only_roots")?.unwrap_or_default(),
            deny: list("deny_roots")?.unwrap_or_default(),
        })
    }
}

/// One rule per place. As in the harness: a project's `read_roots` and `write_roots` replace the
/// general ones, the other two lists add to them, except for the places it names itself.
pub fn rules(project: &Path, general: &Lists, own: &Lists) -> Vec<Rule> {
    let own_places: Vec<&PathBuf> = own
        .read
        .iter()
        .chain(&own.write)
        .chain([&own.read_only, &own.deny])
        .flatten()
        .map(|(_, p)| p)
        .collect();
    let mut found: BTreeMap<PathBuf, (Access, Source)> = BTreeMap::new();
    let pick = |mine: &Option<Vec<(String, PathBuf)>>, theirs: &Option<Vec<(String, PathBuf)>>| {
        let source = if mine.is_some() {
            Source::Project
        } else {
            Source::Default
        };
        let list = mine
            .as_ref()
            .or(theirs.as_ref())
            .cloned()
            .unwrap_or_default();
        list.into_iter()
            .map(move |(_, p)| (p, source))
            .collect::<Vec<_>>()
    };
    let write = pick(&own.write, &general.write);
    let read = pick(&own.read, &general.read);
    for (path, source) in &write {
        found.insert(path.clone(), (Access::Write, *source));
    }
    let mut less = Vec::new();
    for (list, access) in [(0, Access::Read), (1, Access::Deny)] {
        for (lists, source) in [(general, Source::Default), (own, Source::Project)] {
            for (_, path) in if list == 0 {
                &lists.read_only
            } else {
                &lists.deny
            } {
                if source == Source::Default && own_places.contains(&path) {
                    continue;
                }
                less.push((path.clone(), access, source));
            }
        }
    }
    let granted: Vec<PathBuf> = std::iter::once(project.to_path_buf())
        .chain(write.iter().chain(&read).map(|(p, _)| p.clone()))
        .collect();
    for (path, access, source) in less {
        // `read_only_roots` gives no access of its own.
        if access == Access::Deny || granted.iter().any(|g| path.starts_with(g)) {
            found.insert(path, (access, source));
        }
    }
    let limits = found.clone();
    for (path, source) in read {
        let around = path.ancestors().find_map(|p| {
            limits
                .get(p)
                .map(|(a, _)| *a)
                .or((p == project).then_some(Access::Write))
        });
        if !limits.contains_key(&path) && matches!(around, None | Some(Access::Deny)) {
            found.insert(path, (Access::Read, source));
        }
    }
    found
        .into_iter()
        .filter(|(path, (access, _))| path != project || *access != Access::Write)
        .map(|(path, (access, source))| Rule {
            path: path.to_string_lossy().into_owned(),
            access,
            source,
        })
        .collect()
}

/// A key of `filesystem` with its new entries; None: without the key.
pub type NewList = (&'static str, Option<Vec<String>>);

/// The lists for the project's entry that give `rules`. An entry that was there keeps its spelling.
/// `keep_silent`: read roots without an effect stay, as those inside a writable place.
pub fn lists(
    project: &Path,
    rules: &[Rule],
    general: &Lists,
    own: &Lists,
    places: &Places,
    keep_silent: bool,
) -> Result<Vec<NewList>, String> {
    let mut wanted: [Vec<PathBuf>; 4] = Default::default();
    const READ: usize = 0;
    const WRITE: usize = 1;
    const READ_ONLY: usize = 2;
    const DENY: usize = 3;
    let all: Vec<(PathBuf, &Rule)> = rules.iter().map(|r| (PathBuf::from(&r.path), r)).collect();
    let read_now = own.read.as_ref().or(general.read.as_ref());
    let read_now = read_now.map_or(&[][..], Vec::as_slice);
    for (path, rule) in &all {
        if !path.is_absolute() {
            return Err(format!("{} is not an absolute path", rule.path));
        }
        if path == project && rule.access == Access::Deny {
            return Err(
                "The project itself cannot be off limits. Remove it from the list instead.".into(),
            );
        }
        let inside = path.starts_with(project)
            || all
                .iter()
                .any(|(p, r)| p != path && r.access != Access::Deny && path.starts_with(p));
        let around = path.ancestors().skip(1).find_map(|p| {
            let rule = all.iter().find(|(q, _)| q == p).map(|(_, r)| r.access);
            rule.or((p == project).then_some(Access::Write))
        });
        // A read root that is there already and has an effect.
        let stays = around != Some(Access::Write) && read_now.iter().any(|(_, p)| p == path);
        match rule.access {
            // These two lists replace the general ones, so they name all of them.
            Access::Write => wanted[WRITE].push(path.clone()),
            Access::Read if !inside || stays => wanted[READ].push(path.clone()),
            Access::Read if rule.source == Source::Project => wanted[READ_ONLY].push(path.clone()),
            Access::Deny if rule.source == Source::Project => wanted[DENY].push(path.clone()),
            _ => {}
        }
    }
    for (_, path) in read_now.iter().filter(|_| keep_silent) {
        let covered = path.starts_with(project)
            || all
                .iter()
                .any(|(p, r)| r.access == Access::Write && path.starts_with(p));
        if covered && !all.iter().any(|(p, _)| p == path) && !wanted[READ].contains(path) {
            wanted[READ].push(path.clone());
        }
    }
    let empty = Vec::new();
    let spelled = |paths: &[PathBuf], known: &[(String, PathBuf)]| -> Vec<String> {
        let old = known
            .iter()
            .filter(|(_, p)| paths.contains(p))
            .map(|(raw, _)| raw.clone());
        let new = paths
            .iter()
            .filter(|p| !known.iter().any(|(_, k)| k == *p))
            .map(|p| places.written(p));
        old.chain(new).collect()
    };
    let same = |paths: &[PathBuf], other: &[(String, PathBuf)]| {
        paths.iter().all(|p| other.iter().any(|(_, o)| o == p))
            && other.iter().all(|(_, o)| paths.contains(o))
    };
    let mut out = Vec::new();
    for (key, index, mine, theirs) in [
        ("read_roots", READ, &own.read, &general.read),
        ("write_roots", WRITE, &own.write, &general.write),
    ] {
        let theirs = theirs.as_ref().unwrap_or(&empty);
        let list = if mine.is_none() && same(&wanted[index], theirs)
            || (wanted[index].is_empty() && theirs.is_empty())
        {
            None
        } else {
            Some(spelled(&wanted[index], mine.as_ref().unwrap_or(theirs)))
        };
        out.push((key, list));
    }
    for (key, index, mine) in [
        ("read_only_roots", READ_ONLY, &own.read_only),
        ("deny_roots", DENY, &own.deny),
    ] {
        let list = spelled(&wanted[index], mine);
        out.push((key, (!list.is_empty()).then_some(list)));
    }
    Ok(out)
}

pub fn hosts(general: Option<&Value>, own: Option<&Value>) -> Result<Vec<Host>, String> {
    let mut found: BTreeMap<String, (Access, Source)> = BTreeMap::new();
    for (section, source) in [(general, Source::Default), (own, Source::Project)] {
        let hosts = section
            .and_then(|s| s.get("services"))
            .and_then(|s| s.get("ssh"))
            .and_then(|s| s.get("hosts"));
        let Some(Value::Mapping(hosts)) = hosts else {
            if hosts.is_some_and(|h| !h.is_null()) {
                return Err("services.ssh.hosts has to map names to deny, read or write".into());
            }
            continue;
        };
        for (name, access) in hosts {
            let access = match access.as_str() {
                Some("deny") => Access::Deny,
                Some("read") => Access::Read,
                Some("write") => Access::Write,
                _ => {
                    return Err(
                        "services.ssh.hosts: the access has to be deny, read or write".into(),
                    );
                }
            };
            let name = name.as_str().filter(|n| is_ssh_host(n));
            let name = name.ok_or("services.ssh.hosts has a name that is no host")?;
            found.insert(name.into(), (access, source));
        }
    }
    Ok(found
        .into_iter()
        .map(|(name, (access, source))| Host {
            name,
            access,
            source,
        })
        .collect())
}
