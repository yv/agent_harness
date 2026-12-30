//! Paths as the harness resolves them, and what is on the disk.

use std::fs;
use std::path::{Component, Path, PathBuf};

use serde::Serialize;

/// Where `~` and `scope.yaml` are.
#[derive(Clone, Debug)]
pub struct Places {
    pub home: PathBuf,
    pub scope_file: PathBuf,
}

impl Places {
    /// The same file as `user_scope_file` in the harness.
    pub fn of_user() -> Result<Places, String> {
        let home = std::env::home_dir()
            .filter(|p| p.is_absolute())
            .ok_or("The home directory is not known.")?;
        let base = std::env::var_os("XDG_CONFIG_HOME")
            .filter(|v| !v.is_empty())
            .map_or_else(|| home.join(".config"), PathBuf::from);
        Ok(Places {
            home,
            scope_file: base.join("agent-harness").join("scope.yaml"),
        })
    }

    /// The real path of an entry in the file. A relative one starts at `base`, the project.
    pub fn resolve(&self, raw: &str, base: Option<&Path>) -> Option<PathBuf> {
        let raw = raw.trim();
        let path = match raw.strip_prefix('~') {
            Some("") => self.home.clone(),
            Some(rest) => self.home.join(rest.strip_prefix('/')?),
            None => PathBuf::from(raw),
        };
        let path = if path.is_absolute() {
            path
        } else {
            base?.join(path)
        };
        Some(real_path(&path))
    }

    /// How a new entry is written: below the home directory with `~`.
    pub fn written(&self, path: &Path) -> String {
        let home = real_path(&self.home);
        match path.strip_prefix(&home) {
            Ok(rest) if rest.as_os_str().is_empty() => "~".into(),
            Ok(rest) => format!("~/{}", rest.display()),
            Err(_) => path.display().to_string(),
        }
    }
}

/// Follows the links of the part that exists, and keeps the rest.
pub fn real_path(path: &Path) -> PathBuf {
    let mut rest = Vec::new();
    let mut current = normal(path);
    loop {
        if let Ok(found) = current.canonicalize() {
            return rest.iter().rev().fold(found, |p, name| p.join(name));
        }
        let Some(name) = current.file_name().map(|n| n.to_os_string()) else {
            return normal(path);
        };
        rest.push(name);
        current.pop();
    }
}

fn normal(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for part in path.components() {
        match part {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other),
        }
    }
    out
}

#[derive(Debug, Serialize)]
pub struct Entry {
    pub name: String,
    pub path: String,
    pub is_dir: bool,
    /// A link has the access of the place it leads to, so it gets no light of its own.
    pub is_link: bool,
}

#[derive(Debug, Serialize)]
pub struct Listing {
    pub entries: Vec<Entry>,
    pub left_out: usize,
}

const MAX_ENTRIES: usize = 1000;

pub fn list_dir(path: &Path) -> Result<Listing, String> {
    let read = fs::read_dir(path).map_err(|e| format!("Cannot open {}: {e}", path.display()))?;
    let mut left_out = 0;
    let mut entries = Vec::new();
    for item in read.flatten() {
        let (Ok(kind), Some(full)) = (item.file_type(), item.path().to_str().map(String::from))
        else {
            left_out += 1; // a name that YAML could not hold
            continue;
        };
        entries.push(Entry {
            name: item.file_name().to_string_lossy().into_owned(),
            path: full,
            is_dir: kind.is_dir(),
            is_link: kind.is_symlink(),
        });
    }
    entries.sort_by_key(|e| (!e.is_dir, e.name.to_lowercase(), e.name.clone()));
    left_out += entries.len().saturating_sub(MAX_ENTRIES);
    entries.truncate(MAX_ENTRIES);
    Ok(Listing { entries, left_out })
}

/// The names in `~/.ssh/config`, to choose from. Patterns are no hosts.
pub fn ssh_config_hosts(home: &Path) -> Vec<String> {
    let text = fs::read_to_string(home.join(".ssh/config")).unwrap_or_default();
    let mut out: Vec<String> = Vec::new();
    for line in text.lines() {
        let mut words = line.split([' ', '\t', '=']).filter(|w| !w.is_empty());
        if words.next().is_some_and(|w| w.eq_ignore_ascii_case("host")) {
            for name in words.map(|w| w.trim_matches('"')) {
                if crate::model::is_ssh_host(name) && !out.iter().any(|h| h == name) {
                    out.push(name.into());
                }
            }
        }
    }
    out
}

pub fn real_folder(path: &Path) -> Result<String, String> {
    let path = real_path(path);
    if !path.is_dir() {
        return Err(format!("{} is not a folder", path.display()));
    }
    path.to_str()
        .map(String::from)
        .ok_or("The name of this folder is not valid text.".into())
}
