# Vendored crates

| Crate | From | Changed |
| --- | --- | --- |
| `same-acp` | [SAME](https://github.com/xsota/same) `crates/same-acp`, commit `906a4d4` (0.21.0), MIT OR Apache-2.0 | `AcpClient::spawn_permissions_only`: the agent is offered no `fs/*` or `terminal/*` methods, and they are refused if called. Those would run outside the harness's sandbox. Permission requests reach the user as before. Marked with "Agent Harness" in `src/client.rs`; `src/lib.rs` also turns off clippy for the crate. |

To take a newer version: copy the crate again, apply the change again, and run its tests (`cargo test -p same-acp`).
