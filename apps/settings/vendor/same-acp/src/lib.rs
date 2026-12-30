// Agent Harness: upstream style is kept, so its lints are not ours to fix.
#![allow(clippy::all)]

pub mod client;
pub mod exec;
pub mod protocol;

pub use client::{AcpClient, AcpClientConfig, AcpEvent, PermissionDecision, PermissionResponder};
pub use exec::{ExecPreference, ExecTarget};
pub use protocol::*;
