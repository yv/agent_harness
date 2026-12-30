# Configuration reference

By default, user configuration lives in `~/.config/agent-harness/`. The base directory follows `XDG_CONFIG_HOME` if set. Create or edit these files as the user running the harness.

| File | What it controls |
| --- | --- |
| `env` | Provider keys such as `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, and `EXA_API_KEY`. An exported variable takes precedence. |
| `scope.yaml` | Local or container environment, filesystem roots, network policy, and named services. See the [scope schema](permissions.md#scope-files). |
| `permissions.yaml` | Interactive users' command table and runner additions, `sensitive_columns`, policy rows, `agent_configuration`, and plugin switches. |
| `mcp.json` | MCP server definitions under `mcpServers`. Use [the MCP commands](../usage/capabilities.md#mcp-servers) to manage entries. |
| `plugins/NAME/` | User plugin declarations, examples, and compiled metadata. |
| `oauth/` and `registry-logins.json` | Stored OAuth tokens and registry login decisions, respectively. |

The bundle controls agent behavior. Choose a separate bundle with `--bundle DIR`.

| Bundle file | What it controls |
| --- | --- |
| `harness.yaml` | Orchestrator model tags, budgets, loop guard, capability settings, enabled subagents, and compaction defaults. |
| `models.yaml` | Profiles and tag values, context thresholds, and fallback prices. |
| `subagents/NAME/subagent.yaml` | Per-subagent model preferences, limits, and capability or compaction overrides. |
| `orchestrator/`, `subagents/NAME/`, `tools/`, and `compaction/` | Prompts, tool descriptions, strategies, and check-in or compaction messages. |

Repository policy tables ship in `src/agent_harness/permissions/`. They govern explicitly classified actions independently of which prompt bundle you load. The user's harness settings are protected from agent changes. `agent_configuration: ask` lets the user approve changes to some configuration files. The user's permission and scope settings, and the workspace scope file, stay protected.

Default data locations include `~/.local/state/agent-harness/` for sessions, history and handoffs, and `~/.cache/agent-harness/` for benchmark inputs. These use `XDG_STATE_HOME` and `XDG_CACHE_HOME`, respectively, when set.
