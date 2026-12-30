use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RepositoryAccess {
    Closed,
    Readonly,
    Durable,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RepositoryPolicy {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    default: Option<RepositoryAccess>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    hosts: BTreeMap<String, RepositoryHost>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct RepositoryHost {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    default: Option<RepositoryAccess>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    accounts: BTreeMap<String, RepositoryAccount>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct RepositoryAccount {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    default: Option<RepositoryAccess>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    repos: BTreeMap<String, RepositoryAccess>,
}

impl RepositoryPolicy {
    pub fn from_scope(section: Option<&serde_yaml_ng::Value>) -> Result<Option<Self>, String> {
        let Some(value) = section.and_then(|s| s.get("repositories")) else {
            return Ok(None);
        };
        let found: Option<Self> =
            serde_yaml_ng::from_value(value.clone()).map_err(|error| error.to_string())?;
        if let Some(policy) = &found {
            policy.validate()?;
        }
        Ok(found)
    }

    pub fn validate(&self) -> Result<(), String> {
        fn names<T>(
            entries: &BTreeMap<String, T>,
            valid: impl Fn(&str) -> bool,
        ) -> Result<(), String> {
            let mut seen = std::collections::BTreeSet::new();
            for name in entries.keys() {
                if !valid(name) || !seen.insert(name.to_ascii_lowercase()) {
                    return Err(format!(
                        "Invalid or duplicate repository scope name {name:?}"
                    ));
                }
            }
            Ok(())
        }
        let hostname = |name: &str| {
            let (host, valid_port) = name.split_once(':').map_or((name, true), |(host, port)| {
                (
                    host,
                    !port.is_empty() && port.bytes().all(|c| c.is_ascii_digit()),
                )
            });
            valid_port
                && !host.is_empty()
                && host
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b".-".contains(&c))
        };
        let component = |name: &str| {
            !matches!(name, "" | "." | "..")
                && name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
        };
        names(&self.hosts, hostname)?;
        for host in self.hosts.values() {
            names(&host.accounts, component)?;
            for account in host.accounts.values() {
                names(&account.repos, component)?;
            }
        }
        Ok(())
    }
}
