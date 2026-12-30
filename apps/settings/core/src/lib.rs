//! The `scope.yaml` of Agent Harness as the settings window sees it: per project, which places
//! are off limits, read-only or writable, and which SSH hosts.
//!
//! The rules are those of `agent_harness/permissions/{scope,paths}.py`. A file written here is
//! read there in `tests/test_settings_app.py`.

mod edit;
mod model;
mod paths;
mod repositories;
mod store;

pub use model::{Access, Host, Project, Rule, Source};
pub use paths::{Entry, Listing, Places, list_dir, real_folder, real_path, ssh_config_hosts};
pub use store::{Overview, ScopeFile};
