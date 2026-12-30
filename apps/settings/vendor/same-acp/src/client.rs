use crate::exec::{build_command, build_wsl_command, ExecTarget};
use crate::protocol::{
    parse_model_state, parse_session_update, AcpMcpServer, AcpModelState, AcpPermissionOption,
    InitializeResult, JsonRpcError, JsonRpcNotification, JsonRpcRequest, JsonRpcResponse,
    NewSessionResult, PromptResult, SessionUpdate,
};
use anyhow::{anyhow, Context, Result};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin};
use tokio::sync::{mpsc, oneshot, Mutex};
use tracing::{debug, warn};
use uuid::Uuid;

#[derive(Debug, Clone)]
pub struct AcpClientConfig {
    pub command: String,
    pub args: Vec<String>,
    pub env: BTreeMap<String, String>,
    pub cwd: PathBuf,
    pub auto_approve: bool,
    /// Where the agent runs (the host, or a WSL distribution).
    pub target: ExecTarget,
    /// Non-interactive auth method ids SAME may select on the agent's behalf.
    /// After `initialize`, when the agent names one of these as its default
    /// (`_meta.defaultAuthMethodId`), `authenticate` is called with it so the
    /// agent loads the credentials its own CLI login stored. Empty: never
    /// authenticate (the ACP baseline).
    pub auth_methods: Vec<String>,
    /// Sent as `_meta` on `session/new` and `session/load` (agent-specific
    /// session options, e.g. per-session plugin directories).
    pub session_meta: Option<serde_json::Map<String, Value>>,
    /// Maps an agent extension request onto SAME's explicit approval flow.
    pub extension_approval: Option<fn(&str, &Value) -> Option<ExtensionApproval>>,
}

pub struct ExtensionApproval {
    /// Parameters in the same format as session/request_permission.
    pub permission_params: Value,
    /// Converts the chosen option into the extension's wire response.
    pub response: fn(Option<&str>) -> Value,
}

/// How long `authenticate` may take before SAME gives up. A non-interactive
/// method should answer quickly; a stall usually means the agent fell back to
/// an interactive (browser) sign-in.
const AUTHENTICATE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);

#[derive(Debug, Clone)]
pub enum PermissionDecision {
    Selected { option_id: String },
    Cancelled,
}

pub struct PermissionResponder {
    tx: oneshot::Sender<PermissionDecision>,
}

impl PermissionResponder {
    /// A responder for a permission prompt raised outside ACP (e.g. by a CLI
    /// adapter), and the receiver its decision arrives on.
    pub fn new() -> (Self, oneshot::Receiver<PermissionDecision>) {
        let (tx, rx) = oneshot::channel();
        (Self { tx }, rx)
    }

    pub fn respond(self, decision: PermissionDecision) {
        let _ = self.tx.send(decision);
    }
}

pub enum AcpEvent {
    SessionUpdate {
        session_id: String,
        update: SessionUpdate,
    },
    PermissionRequest {
        request_id: String,
        session_id: String,
        tool_call_id: Option<String>,
        title: String,
        description: String,
        options: Vec<AcpPermissionOption>,
        /// The request's raw `toolCall` (its `kind`, and any diff content).
        tool_call: Value,
        responder: PermissionResponder,
        allow_automatic: bool,
    },
    StderrLine(String),
    ProcessExited(Option<i32>),
}

struct ManagedTerminal {
    output: Arc<Mutex<String>>,
    exit_code: Arc<Mutex<Option<i32>>>,
    child: Arc<Mutex<Option<Child>>>,
}

pub struct AcpClient {
    stdin: Arc<Mutex<Option<ChildStdin>>>,
    pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Result<Value>>>>>,
    next_id: AtomicU64,
    /// Active `session/load` RPCs (`request_id -> session_id`).
    /// The stdout reader removes an entry on the exact wire line of that RPC's
    /// response so history-replay `session/update` notifications for that
    /// session are dropped without affecting other sessions or subsequent turns.
    loading_sessions: Arc<std::sync::Mutex<HashMap<u64, String>>>,
    child: Arc<Mutex<Option<Child>>>,
    target: ExecTarget,
    session_meta: Option<serde_json::Map<String, Value>>,
    pub init_result: InitializeResult,
    /// The auth method SAME authenticated with after `initialize`, if any.
    pub authenticated_with: Option<String>,
}

fn is_transcript_update(update: &SessionUpdate) -> bool {
    matches!(
        update,
        SessionUpdate::AgentMessageChunk { .. }
            | SessionUpdate::AgentThoughtChunk { .. }
            | SessionUpdate::ToolCall { .. }
            | SessionUpdate::ToolCallUpdate { .. }
    )
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ClientToolPolicy {
    Full,
    ReadOnly,
    NoTools,
    /// Agent Harness: no client file or terminal methods, which would run outside the agent's
    /// own sandbox; permission requests go to the user as with `Full`.
    PermissionsOnly,
}

impl AcpClient {
    pub async fn spawn(
        config: AcpClientConfig,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        let flag = Arc::new(std::sync::atomic::AtomicBool::new(config.auto_approve));
        Self::spawn_inner(config, flag, ClientToolPolicy::Full, None).await
    }

    /// Spawns an ACP client restricted to read-only workspace operations: does
    /// not advertise `writeTextFile` or `terminal`, refuses any write/terminal
    /// RPC directly (preventing unconfirmed command execution via `terminal/*`),
    /// auto-allows read/search/think and SAME MCP Gateway tools, auto-denies
    /// file edits/deletes/moves and unclassified external tools, and delegates
    /// command execution (`kind == "execute"`) to explicit single-use user
    /// confirmation via `AcpEvent::PermissionRequest`.
    pub async fn spawn_read_only(
        config: AcpClientConfig,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        let flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
        Self::spawn_inner(config, flag, ClientToolPolicy::ReadOnly, None).await
    }

    /// Spawns an ACP client with ALL client tools disabled (no `readTextFile`,
    /// `writeTextFile`, `terminal`, or permissions) and bounds `initialize`
    /// with `init_timeout`, shutting down the child cleanly if it stalls.
    pub async fn spawn_no_tools_with_timeout(
        config: AcpClientConfig,
        init_timeout: std::time::Duration,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        let flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
        Self::spawn_inner(config, flag, ClientToolPolicy::NoTools, Some(init_timeout)).await
    }

    /// Spawns an ACP client that offers the agent no client methods (`fs/*`, `terminal/*`) and
    /// refuses them if they are called; permission requests reach the user as with
    /// [`Self::spawn`]. For an agent that works in its own sandbox.
    pub async fn spawn_permissions_only(
        config: AcpClientConfig,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        let flag = Arc::new(std::sync::atomic::AtomicBool::new(config.auto_approve));
        Self::spawn_inner(config, flag, ClientToolPolicy::PermissionsOnly, None).await
    }

    /// Spawns an ACP client whose permission policy is read live from
    /// `auto_approve_flag` on every incoming `session/request_permission`.
    pub async fn spawn_with_policy(
        config: AcpClientConfig,
        auto_approve_flag: Arc<std::sync::atomic::AtomicBool>,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        Self::spawn_inner(config, auto_approve_flag, ClientToolPolicy::Full, None).await
    }

    async fn spawn_inner(
        config: AcpClientConfig,
        auto_approve_flag: Arc<std::sync::atomic::AtomicBool>,
        tool_policy: ClientToolPolicy,
        init_timeout: Option<std::time::Duration>,
    ) -> Result<(Self, mpsc::UnboundedReceiver<AcpEvent>)> {
        let mut cmd = build_command(
            &config.target,
            &config.command,
            &config.args,
            &config.cwd,
            &config.env,
        )
        .await;
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);

        let mut child = cmd.spawn().with_context(|| {
            format!(
                "Failed to spawn ACP agent '{} {}'",
                config.command,
                config.args.join(" ")
            )
        })?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| anyhow!("Failed to capture ACP stdin"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("Failed to capture ACP stdout"))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| anyhow!("Failed to capture ACP stderr"))?;

        let stdin = Arc::new(Mutex::new(Some(stdin)));
        let pending: Arc<Mutex<HashMap<u64, oneshot::Sender<Result<Value>>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let child_arc = Arc::new(Mutex::new(Some(child)));
        let loading_sessions = Arc::new(std::sync::Mutex::new(HashMap::new()));
        let (event_tx, event_rx) = mpsc::unbounded_channel();

        // Stderr reader task
        {
            let event_tx = event_tx.clone();
            tokio::spawn(async move {
                let mut reader = BufReader::new(stderr).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    let _ = event_tx.send(AcpEvent::StderrLine(line));
                }
            });
        }

        // Stdout JSON-RPC reader task
        {
            let stdin = stdin.clone();
            let pending = pending.clone();
            let terminals = terminals.clone();
            let event_tx = event_tx.clone();
            let child_arc = child_arc.clone();
            let base_cwd = config.cwd.clone();
            let target = config.target.clone();
            let auto_approve = auto_approve_flag.clone();
            let extension_approval = config.extension_approval;
            let loading_sessions = loading_sessions.clone();

            tokio::spawn(async move {
                let mut reader = BufReader::new(stdout).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    let msg: Value = match serde_json::from_str(trimmed) {
                        Ok(v) => v,
                        Err(err) => {
                            debug!("Non-JSON ACP stdout line ({err}): {trimmed}");
                            continue;
                        }
                    };

                    let has_method = msg.get("method").and_then(Value::as_str).is_some();
                    let has_id = msg.get("id").is_some() && !msg.get("id").unwrap().is_null();

                    if !has_method && has_id {
                        // Response to our request
                        if let Some(id) = msg.get("id").and_then(Value::as_u64) {
                            if let Ok(mut guard) = loading_sessions.lock() {
                                guard.remove(&id);
                            }
                            let tx = pending.lock().await.remove(&id);
                            if let Some(tx) = tx {
                                if let Some(err) = msg.get("error") {
                                    let message = err
                                        .get("message")
                                        .and_then(Value::as_str)
                                        .unwrap_or("ACP error")
                                        .to_string();
                                    let _ = tx.send(Err(anyhow!("ACP RPC error: {message}")));
                                } else {
                                    let result = msg.get("result").cloned().unwrap_or(Value::Null);
                                    let _ = tx.send(Ok(result));
                                }
                            }
                        }
                    } else if has_method && !has_id {
                        // Notification from agent
                        let method = msg.get("method").and_then(Value::as_str).unwrap_or("");
                        if method == "session/update" {
                            if let Some(params) = msg.get("params") {
                                let session_id = params
                                    .get("sessionId")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .to_string();
                                if let Some(update_val) = params.get("update") {
                                    let update = parse_session_update(update_val);
                                    let suppressing = is_transcript_update(&update)
                                        && loading_sessions.lock().is_ok_and(|guard| {
                                            guard.values().any(|sid| sid == &session_id)
                                        });
                                    if suppressing {
                                        continue;
                                    }
                                    let _ = event_tx
                                        .send(AcpEvent::SessionUpdate { session_id, update });
                                }
                            }
                        }
                    } else if has_method && has_id {
                        // Request from agent to client
                        let id = msg.get("id").cloned().unwrap_or(Value::Null);
                        let method = msg
                            .get("method")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let params = msg.get("params").cloned().unwrap_or(Value::Null);

                        let stdin = stdin.clone();
                        let terminals = terminals.clone();
                        let event_tx = event_tx.clone();
                        let base_cwd = base_cwd.clone();
                        let target = target.clone();

                        let auto_approve = auto_approve.load(Ordering::Relaxed);
                        tokio::spawn(async move {
                            let response = if let Some(approval) =
                                extension_approval.and_then(|parse| parse(&method, &params))
                            {
                                let decision = if matches!(
                                    tool_policy,
                                    ClientToolPolicy::Full | ClientToolPolicy::PermissionsOnly
                                ) {
                                    handle_permission_request(
                                        approval.permission_params,
                                        false,
                                        false,
                                        event_tx,
                                    )
                                    .await
                                    .ok()
                                } else {
                                    None
                                };
                                let selected = decision
                                    .as_ref()
                                    .and_then(|value| value.pointer("/outcome/optionId"))
                                    .and_then(Value::as_str);
                                JsonRpcResponse {
                                    jsonrpc: "2.0".into(),
                                    id,
                                    result: Some((approval.response)(selected)),
                                    error: None,
                                }
                            } else {
                                handle_agent_request(
                                    id,
                                    &method,
                                    params,
                                    &base_cwd,
                                    &target,
                                    auto_approve,
                                    tool_policy,
                                    terminals,
                                    event_tx,
                                )
                                .await
                            };
                            if let Err(err) = write_json_line(&stdin, &response).await {
                                warn!("Failed to send ACP response: {err}");
                            }
                        });
                    }
                }

                // Process stdout closed: fail any pending requests and report exit
                if let Ok(mut guard) = loading_sessions.lock() {
                    guard.clear();
                }
                let mut map = pending.lock().await;
                for (_, tx) in map.drain() {
                    let _ = tx.send(Err(anyhow!("ACP agent process exited unexpectedly")));
                }
                let exit_code = if let Some(mut c) = child_arc.lock().await.take() {
                    c.wait().await.ok().and_then(|s| s.code())
                } else {
                    None
                };
                let _ = event_tx.send(AcpEvent::ProcessExited(exit_code));
            });
        }

        let mut client = Self {
            stdin,
            pending,
            next_id: AtomicU64::new(1),
            loading_sessions,
            child: child_arc,
            target: config.target.clone(),
            session_meta: config.session_meta.clone(),
            init_result: InitializeResult {
                protocol_version: json!(1),
                agent_capabilities: Value::Null,
                agent_info: None,
                auth_methods: vec![],
                meta: Value::Null,
            },
            authenticated_with: None,
        };

        let allow_read_file = !matches!(
            tool_policy,
            ClientToolPolicy::NoTools | ClientToolPolicy::PermissionsOnly
        );
        let allow_write_and_term = tool_policy == ClientToolPolicy::Full;
        let init_fut = client.request(
            "initialize",
            json!({
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {
                        "readTextFile": allow_read_file,
                        "writeTextFile": allow_write_and_term
                    },
                    "terminal": allow_write_and_term
                },
                "clientInfo": {
                    "name": "same",
                    "title": "SAME",
                    "version": env!("CARGO_PKG_VERSION")
                }
            }),
        );
        let init_val = match init_timeout {
            Some(dur) => match tokio::time::timeout(dur, init_fut).await {
                Ok(Ok(val)) => val,
                Ok(Err(err)) => {
                    client.shutdown().await;
                    return Err(err).context("ACP initialize failed");
                }
                Err(_) => {
                    client.shutdown().await;
                    return Err(anyhow!("ACP initialize timed out after {}s", dur.as_secs()));
                }
            },
            None => match init_fut.await {
                Ok(val) => val,
                Err(err) => {
                    client.shutdown().await;
                    return Err(err).context("ACP initialize failed");
                }
            },
        };

        client.init_result = serde_json::from_value(init_val).unwrap_or(InitializeResult {
            protocol_version: json!(1),
            agent_capabilities: Value::Null,
            agent_info: None,
            auth_methods: vec![],
            meta: Value::Null,
        });

        let auth_timeout = init_timeout.map_or(AUTHENTICATE_TIMEOUT, |limit| {
            limit.min(AUTHENTICATE_TIMEOUT)
        });
        if let Some(method_id) = client
            .init_result
            .default_auth_method_id()
            .filter(|id| config.auth_methods.iter().any(|m| m == id))
            .map(str::to_string)
        {
            let auth = tokio::time::timeout(
                auth_timeout,
                client.request(
                    "authenticate",
                    json!({ "methodId": method_id, "_meta": { "headless": true } }),
                ),
            )
            .await
            .unwrap_or_else(|_| Err(anyhow!("timed out after {}s", auth_timeout.as_secs())));
            if let Err(err) = auth {
                client.shutdown().await;
                return Err(err).with_context(|| {
                    format!(
                        "ACP authenticate ('{method_id}') failed; sign in with '{} login'",
                        config.command
                    )
                });
            }
            client.authenticated_with = Some(method_id);
        }

        Ok((client, event_rx))
    }

    pub async fn request(&self, method: &str, params: Value) -> Result<Value> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        self.request_with_id(id, method, params, None).await
    }

    async fn request_with_id(
        &self,
        id: u64,
        method: &str,
        params: Value,
        loading_session: Option<String>,
    ) -> Result<Value> {
        let (tx, rx) = oneshot::channel();
        self.pending.lock().await.insert(id, tx);

        let req = JsonRpcRequest {
            jsonrpc: "2.0".to_string(),
            id: json!(id),
            method: method.to_string(),
            params: Some(params),
        };
        let mut line = serde_json::to_string(&req)?;
        line.push('\n');

        let write_res = {
            let mut stdin_guard = self.stdin.lock().await;
            if let Some(sid) = loading_session {
                if let Ok(mut guard) = self.loading_sessions.lock() {
                    guard.insert(id, sid);
                }
            }
            match stdin_guard.as_mut() {
                Some(stdin) => match stdin.write_all(line.as_bytes()).await {
                    Ok(()) => stdin.flush().await,
                    Err(err) => Err(err),
                },
                None => Err(std::io::Error::new(
                    std::io::ErrorKind::BrokenPipe,
                    "ACP stdin closed",
                )),
            }
        };
        if let Err(err) = write_res {
            self.pending.lock().await.remove(&id);
            if let Ok(mut guard) = self.loading_sessions.lock() {
                guard.remove(&id);
            }
            return Err(err.into());
        }

        rx.await
            .map_err(|_| anyhow!("ACP request '{method}' cancelled before response"))?
    }

    pub async fn notify(&self, method: &str, params: Value) -> Result<()> {
        let notif = JsonRpcNotification {
            jsonrpc: "2.0".to_string(),
            method: method.to_string(),
            params: Some(params),
        };
        write_json_line(&self.stdin, &notif).await
    }

    pub async fn new_session(&self, cwd: &Path) -> Result<NewSessionResult> {
        self.new_session_with_mcp(cwd, &[]).await
    }

    pub async fn new_session_with_mcp(
        &self,
        cwd: &Path,
        mcp_servers: &[AcpMcpServer],
    ) -> Result<NewSessionResult> {
        let val = self
            .request(
                "session/new",
                self.session_params(json!({
                    "cwd": self.target.to_target_path(cwd),
                    "mcpServers": mcp_servers
                })),
            )
            .await?;
        let mut res: NewSessionResult =
            serde_json::from_value(val.clone()).context("Invalid session/new response")?;
        res.model_state = parse_model_state(&val);
        Ok(res)
    }

    /// Resumes a session; returns its model choice and modes if the agent
    /// reports them. Transcript replay notifications emitted by the agent
    /// during `session/load` are suppressed so resumed turns do not duplicate
    /// prior replies.
    pub async fn load_session(
        &self,
        session_id: &str,
        cwd: &Path,
    ) -> Result<(Option<AcpModelState>, Option<Value>)> {
        self.load_session_with_mcp(session_id, cwd, &[]).await
    }

    pub async fn load_session_with_mcp(
        &self,
        session_id: &str,
        cwd: &Path,
        mcp_servers: &[AcpMcpServer],
    ) -> Result<(Option<AcpModelState>, Option<Value>)> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let val = self
            .request_with_id(
                id,
                "session/load",
                self.session_params(json!({
                    "sessionId": session_id,
                    "cwd": self.target.to_target_path(cwd),
                    "mcpServers": mcp_servers
                })),
                Some(session_id.to_string()),
            )
            .await?;
        Ok((parse_model_state(&val), val.get("modes").cloned()))
    }

    /// Adds the configured session `_meta` to `session/new` / `session/load`
    /// parameters.
    fn session_params(&self, mut params: Value) -> Value {
        if let (Some(meta), Some(obj)) = (&self.session_meta, params.as_object_mut()) {
            obj.insert("_meta".to_string(), Value::Object(meta.clone()));
        }
        params
    }

    /// Calls an agent extension method (`_<name>`, per the ACP extensibility
    /// rules) and returns its result.
    pub async fn ext_request(&self, name: &str, params: Value) -> Result<Value> {
        self.request(&format!("_{name}"), params).await
    }

    /// Switches the session's mode (`session/set_mode`).
    pub async fn set_mode(&self, session_id: &str, mode_id: &str) -> Result<()> {
        self.request(
            "session/set_mode",
            json!({"sessionId": session_id, "modeId": mode_id}),
        )
        .await?;
        Ok(())
    }

    /// Switches the session's model. Uses `session/set_config_option` when the
    /// agent exposes the model as a config option, else `session/set_model`.
    /// Returns the updated model state when the agent sends one back.
    pub async fn set_model(
        &self,
        session_id: &str,
        state: Option<&AcpModelState>,
        model_id: &str,
    ) -> Result<Option<AcpModelState>> {
        if let Some(config_id) = state.and_then(|s| s.config_id.as_deref()) {
            let val = self
                .request(
                    "session/set_config_option",
                    json!({
                        "sessionId": session_id,
                        "configId": config_id,
                        "value": model_id
                    }),
                )
                .await?;
            return Ok(parse_model_state(&val));
        }
        let val = self
            .request(
                "session/set_model",
                json!({
                    "sessionId": session_id,
                    "modelId": model_id
                }),
            )
            .await?;
        Ok(parse_model_state(&val))
    }

    /// Sets a session config option (e.g. the reasoning effort). Returns the
    /// updated model state when the agent sends one back.
    pub async fn set_config_option(
        &self,
        session_id: &str,
        config_id: &str,
        value: &str,
    ) -> Result<Option<AcpModelState>> {
        let val = self
            .request(
                "session/set_config_option",
                json!({
                    "sessionId": session_id,
                    "configId": config_id,
                    "value": value
                }),
            )
            .await?;
        Ok(parse_model_state(&val))
    }

    pub async fn prompt(&self, session_id: &str, text: &str) -> Result<PromptResult> {
        self.prompt_with_files(session_id, text, &[]).await
    }

    /// Sends `text` followed by one `resource_link` block per file.
    /// `files` are paths as the agent sees them; resource links are part of
    /// the baseline every ACP agent must accept.
    pub async fn prompt_with_files(
        &self,
        session_id: &str,
        text: &str,
        files: &[String],
    ) -> Result<PromptResult> {
        let mut prompt = vec![json!({
            "type": "text",
            "text": text
        })];
        for path in files {
            let name = if is_windows_path(path) {
                path.rsplit(['/', '\\']).find(|s| !s.is_empty())
            } else {
                path.rsplit('/').find(|s| !s.is_empty())
            }
            .unwrap_or(path);
            prompt.push(json!({
                "type": "resource_link",
                "uri": file_uri(path),
                "name": name,
            }));
        }
        let val = self
            .request(
                "session/prompt",
                json!({
                    "sessionId": session_id,
                    "prompt": prompt
                }),
            )
            .await?;
        Ok(serde_json::from_value(val).unwrap_or(PromptResult { stop_reason: None }))
    }

    pub async fn cancel(&self, session_id: &str) -> Result<()> {
        self.notify(
            "session/cancel",
            json!({
                "sessionId": session_id
            }),
        )
        .await
    }

    /// Closes stdin so the agent can exit on its own, then kills it if it has
    /// not after a grace period. The child stays in place meanwhile, so
    /// [`Self::kill_now`] can still reach it if this is abandoned.
    pub async fn shutdown(&self) {
        let grace = std::time::Duration::from_secs(2);
        let deadline = std::time::Instant::now() + grace;
        // Bound acquiring the stdin lock, in case a writer is blocked on a
        // full pipe.
        let _ = tokio::time::timeout(grace, async {
            drop(self.stdin.lock().await.take());
        })
        .await;
        loop {
            {
                let expired = std::time::Instant::now() >= deadline;
                // Held only by the stdout reader, which reaps the child after
                // stdout closed; retry until the deadline.
                if let Ok(mut guard) = self.child.try_lock() {
                    let Some(child) = guard.as_mut() else {
                        return;
                    };
                    if !matches!(child.try_wait(), Ok(None)) {
                        guard.take();
                        return;
                    }
                    if expired {
                        let _ = child.start_kill();
                        let _ = child.try_wait();
                        return;
                    }
                } else if expired {
                    return;
                }
            }
            tokio::time::sleep(std::time::Duration::from_millis(25)).await;
        }
    }

    /// Kills the agent process right away without waiting for it to exit.
    /// Needs no runtime. A no-op once the process has exited, or while the
    /// stdout reader holds it to collect its exit code (it already exited).
    pub fn kill_now(&self) {
        if let Ok(mut guard) = self.child.try_lock() {
            if let Some(child) = guard.as_mut() {
                if matches!(child.try_wait(), Ok(None)) {
                    let _ = child.start_kill();
                }
            }
        }
    }
}

async fn write_json_line<T: serde::Serialize>(
    stdin: &Arc<Mutex<Option<ChildStdin>>>,
    payload: &T,
) -> Result<()> {
    let mut line = serde_json::to_string(payload)?;
    line.push('\n');
    let mut guard = stdin.lock().await;
    let stdin = guard
        .as_mut()
        .ok_or_else(|| anyhow!("ACP stdin is already closed"))?;
    stdin.write_all(line.as_bytes()).await?;
    stdin.flush().await?;
    Ok(())
}

async fn handle_agent_request(
    id: Value,
    method: &str,
    params: Value,
    base_cwd: &Path,
    target: &ExecTarget,
    auto_approve: bool,
    tool_policy: ClientToolPolicy,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
    event_tx: mpsc::UnboundedSender<AcpEvent>,
) -> JsonRpcResponse {
    let read_only = tool_policy != ClientToolPolicy::Full;
    let no_tools = tool_policy == ClientToolPolicy::NoTools;
    let permissions_only = tool_policy == ClientToolPolicy::PermissionsOnly;
    let result = match method {
        "session/request_permission" if permissions_only => {
            handle_permission_request(params, auto_approve, true, event_tx).await
        }
        _ if permissions_only => Err((
            -32601,
            format!("{method} is not offered: the agent works in its own sandbox"),
        )),
        "session/request_permission" if no_tools => Ok(json!({
            "outcome": { "outcome": "cancelled" }
        })),
        "session/request_permission" if read_only => {
            handle_read_only_permission_request(params, event_tx).await
        }
        "session/request_permission" => {
            handle_permission_request(params, auto_approve, true, event_tx).await
        }
        "fs/read_text_file" if no_tools => Err((
            -32601,
            "fs/read_text_file is disabled in tool-free mode".to_string(),
        )),
        "fs/read_text_file" => handle_read_text_file(params, base_cwd, target).await,
        "fs/write_text_file" if read_only => Err((
            -32601,
            "fs/write_text_file is disabled in read-only mode".to_string(),
        )),
        "fs/write_text_file" => handle_write_text_file(params, base_cwd, target).await,
        "terminal/create"
        | "terminal/output"
        | "terminal/wait_for_exit"
        | "terminal/kill"
        | "terminal/release"
            if read_only =>
        {
            Err((-32601, format!("{method} is disabled in read-only mode")))
        }
        "terminal/create" => handle_terminal_create(params, base_cwd, target, terminals).await,
        "terminal/output" => handle_terminal_output(params, terminals).await,
        "terminal/wait_for_exit" => handle_terminal_wait(params, terminals).await,
        "terminal/kill" => handle_terminal_kill(params, terminals).await,
        "terminal/release" => handle_terminal_release(params, terminals).await,
        _ => Err((-32601, format!("Method not supported: {method}"))),
    };

    match result {
        Ok(res) => JsonRpcResponse {
            jsonrpc: "2.0".to_string(),
            id,
            result: Some(res),
            error: None,
        },
        Err((code, message)) => JsonRpcResponse {
            jsonrpc: "2.0".to_string(),
            id,
            result: None,
            error: Some(JsonRpcError {
                code,
                message,
                data: None,
            }),
        },
    }
}

/// How `ClientToolPolicy::ReadOnly` handles an ACP `session/request_permission`
/// request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ReadOnlyPermissionDecision {
    /// Safe read-only workspace inspection (`read`, `search`, `think`) or SAME
    /// MCP Gateway tools (`mcp_same_*`, `mcp__same__*`, `same__*`), where
    /// `same mcp serve` independently enforces `read_only`, `NativeMcpRole`, and
    /// scope and policy boundaries server-side.
    AutoAllow,
    /// Command execution (`kind == "execute"`): delegated to the user via
    /// `AcpEvent::PermissionRequest` with single-use confirmation only
    /// (`allow_always` options stripped).
    AskUser,
    /// File edits/writes/deletes/moves and unclassified external tools:
    /// automatically cancelled.
    AutoDeny,
}

fn classify_read_only_permission(params: &Value) -> ReadOnlyPermissionDecision {
    let Some(tool_call) = params.get("toolCall") else {
        return ReadOnlyPermissionDecision::AutoDeny;
    };
    let kind = tool_call.get("kind").and_then(Value::as_str).unwrap_or("");
    if matches!(kind, "read" | "search" | "think") {
        return ReadOnlyPermissionDecision::AutoAllow;
    }
    if kind == "execute" {
        return ReadOnlyPermissionDecision::AskUser;
    }
    if matches!(kind, "" | "other") {
        let title = tool_call
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let candidate = title.strip_prefix("Run ").unwrap_or(title).trim();
        let is_same_gateway_tool = |name: &str| {
            !name.is_empty()
                && !name.chars().any(char::is_whitespace)
                && (name.starts_with("mcp_same_")
                    || name.starts_with("mcp__same__")
                    || name.starts_with("same__"))
        };
        if is_same_gateway_tool(candidate) {
            return ReadOnlyPermissionDecision::AutoAllow;
        }
        if let Some(raw_name) = tool_call
            .get("toolName")
            .or_else(|| tool_call.get("name"))
            .and_then(Value::as_str)
            .map(str::trim)
        {
            if is_same_gateway_tool(raw_name) {
                return ReadOnlyPermissionDecision::AutoAllow;
            }
        }
    }
    ReadOnlyPermissionDecision::AutoDeny
}

/// Removes `allow_always` options from an ACP `session/request_permission`
/// payload so ReadOnly confirmations can only grant single-use execution
/// (`allow_once`) and never persist elevated permissions inside the agent.
fn strip_persistent_allow_options(mut params: Value) -> Value {
    if let Some(options) = params.get_mut("options").and_then(Value::as_array_mut) {
        options.retain(|opt| opt.get("kind").and_then(Value::as_str) != Some("allow_always"));
    }
    params
}

async fn handle_read_only_permission_request(
    params: Value,
    event_tx: mpsc::UnboundedSender<AcpEvent>,
) -> std::result::Result<Value, (i64, String)> {
    match classify_read_only_permission(&params) {
        ReadOnlyPermissionDecision::AutoAllow => {
            let options: Vec<AcpPermissionOption> = params
                .get("options")
                .cloned()
                .and_then(|v| serde_json::from_value(v).ok())
                .unwrap_or_default();
            if let Some(opt) = options.iter().find(|o| o.kind == "allow_once") {
                return Ok(json!({
                    "outcome": {
                        "outcome": "selected",
                        "optionId": opt.option_id
                    }
                }));
            }
            Ok(json!({
                "outcome": { "outcome": "cancelled" }
            }))
        }
        ReadOnlyPermissionDecision::AskUser => {
            let sanitized = strip_persistent_allow_options(params);
            handle_permission_request(sanitized, false, true, event_tx).await
        }
        ReadOnlyPermissionDecision::AutoDeny => Ok(json!({
            "outcome": { "outcome": "cancelled" }
        })),
    }
}

async fn handle_permission_request(
    params: Value,
    auto_approve: bool,
    allow_automatic: bool,
    event_tx: mpsc::UnboundedSender<AcpEvent>,
) -> std::result::Result<Value, (i64, String)> {
    let session_id = params
        .get("sessionId")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let options: Vec<AcpPermissionOption> = params
        .get("options")
        .cloned()
        .and_then(|v| serde_json::from_value(v).ok())
        .unwrap_or_default();

    if auto_approve {
        // Only auto-select a single-use grant (`allow_once`) so switching back
        // to Ask reliably restores confirmation instead of leaving a persistent
        // `allow_always` grant inside the agent.
        if let Some(opt) = options.iter().find(|o| o.kind == "allow_once") {
            return Ok(json!({
                "outcome": {
                    "outcome": "selected",
                    "optionId": opt.option_id
                }
            }));
        }
    }

    let tool_call = params.get("toolCall");
    let tool_call_id = tool_call
        .and_then(|t| t.get("toolCallId"))
        .and_then(Value::as_str)
        .map(str::to_string);
    let title = tool_call
        .and_then(|t| t.get("title"))
        .and_then(Value::as_str)
        .unwrap_or("Permission requested")
        .to_string();
    let description = tool_call
        .and_then(|t| t.get("rawInput"))
        .map(|v| {
            v.as_str()
                .map(str::to_string)
                .unwrap_or_else(|| serde_json::to_string_pretty(v).unwrap_or_default())
        })
        .unwrap_or_default();

    let (tx, rx) = oneshot::channel();
    let _ = event_tx.send(AcpEvent::PermissionRequest {
        request_id: Uuid::new_v4().to_string(),
        session_id,
        tool_call_id,
        title,
        description,
        options,
        tool_call: tool_call.cloned().unwrap_or(Value::Null),
        responder: PermissionResponder { tx },
        allow_automatic,
    });

    match rx.await {
        Ok(PermissionDecision::Selected { option_id }) => Ok(json!({
            "outcome": {
                "outcome": "selected",
                "optionId": option_id
            }
        })),
        _ => Ok(json!({
            "outcome": {
                "outcome": "cancelled"
            }
        })),
    }
}

async fn handle_read_text_file(
    params: Value,
    base_cwd: &Path,
    target: &ExecTarget,
) -> std::result::Result<Value, (i64, String)> {
    let raw_path = params
        .get("path")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing path".to_string()))?;
    let path = target.to_host_path(base_cwd, raw_path);
    let content = tokio::fs::read_to_string(&path)
        .await
        .map_err(|e| (-32000, format!("Failed to read {}: {e}", path.display())))?;

    let line_start = params.get("line").and_then(Value::as_u64).unwrap_or(1) as usize;
    let limit = params
        .get("limit")
        .and_then(Value::as_u64)
        .map(|v| v as usize);

    let sliced = if line_start > 1 || limit.is_some() {
        let lines: Vec<&str> = content.lines().collect();
        let start = line_start.saturating_sub(1).min(lines.len());
        let end = match limit {
            Some(l) => (start + l).min(lines.len()),
            None => lines.len(),
        };
        lines[start..end].join("\n")
    } else {
        content
    };

    Ok(json!({ "content": sliced }))
}

async fn handle_write_text_file(
    params: Value,
    base_cwd: &Path,
    target: &ExecTarget,
) -> std::result::Result<Value, (i64, String)> {
    let raw_path = params
        .get("path")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing path".to_string()))?;
    let content = params
        .get("content")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing content".to_string()))?;
    let path = target.to_host_path(base_cwd, raw_path);
    if let Some(parent) = path.parent() {
        let _ = tokio::fs::create_dir_all(parent).await;
    }
    tokio::fs::write(&path, content)
        .await
        .map_err(|e| (-32000, format!("Failed to write {}: {e}", path.display())))?;
    Ok(json!({}))
}

async fn handle_terminal_create(
    params: Value,
    base_cwd: &Path,
    target: &ExecTarget,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
) -> std::result::Result<Value, (i64, String)> {
    let command = params
        .get("command")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing command".to_string()))?;
    let args: Vec<String> = params
        .get("args")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let raw_cwd = params.get("cwd").and_then(Value::as_str);
    let mut env = BTreeMap::new();
    if let Some(env_arr) = params.get("env").and_then(Value::as_array) {
        for item in env_arr {
            if let (Some(k), Some(v)) = (
                item.get("name").and_then(Value::as_str),
                item.get("value").and_then(Value::as_str),
            ) {
                env.insert(k.to_string(), v.to_string());
            }
        }
    }

    // The agent speaks in its own environment's terms: in WSL the command
    // and cwd are Linux ones and must run there too.
    let mut cmd = match (target, raw_cwd) {
        (ExecTarget::Wsl { distro }, Some(cwd)) if cwd.starts_with('/') => {
            build_wsl_command(distro, command, &args, Some(cwd), &env).await
        }
        _ => {
            let cwd = raw_cwd
                .map(|p| target.to_host_path(base_cwd, p))
                .unwrap_or_else(|| base_cwd.to_path_buf());
            build_command(target, command, &args, &cwd, &env).await
        }
    };
    cmd.stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    let mut child = cmd
        .spawn()
        .map_err(|e| (-32000, format!("Failed to spawn terminal command: {e}")))?;

    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    let output = Arc::new(Mutex::new(String::new()));
    let exit_code = Arc::new(Mutex::new(None));
    let child_arc = Arc::new(Mutex::new(Some(child)));

    if let Some(out) = stdout {
        let output = output.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(out).lines();
            while let Ok(Some(line)) = reader.next_line().await {
                let mut buf = output.lock().await;
                buf.push_str(&line);
                buf.push('\n');
            }
        });
    }
    if let Some(err) = stderr {
        let output = output.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(err).lines();
            while let Ok(Some(line)) = reader.next_line().await {
                let mut buf = output.lock().await;
                buf.push_str(&line);
                buf.push('\n');
            }
        });
    }

    let term_id = Uuid::new_v4().to_string();
    terminals.lock().await.insert(
        term_id.clone(),
        ManagedTerminal {
            output,
            exit_code,
            child: child_arc,
        },
    );

    Ok(json!({ "terminalId": term_id }))
}

async fn handle_terminal_output(
    params: Value,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
) -> std::result::Result<Value, (i64, String)> {
    let term_id = params
        .get("terminalId")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing terminalId".to_string()))?;
    let map = terminals.lock().await;
    let term = map
        .get(term_id)
        .ok_or((-32000, "Unknown terminalId".to_string()))?;
    let out = term.output.lock().await.clone();
    let code = *term.exit_code.lock().await;
    let exit_status = code.map(|c| json!({ "exitCode": c }));
    Ok(json!({
        "output": out,
        "truncated": false,
        "exitStatus": exit_status
    }))
}

async fn handle_terminal_wait(
    params: Value,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
) -> std::result::Result<Value, (i64, String)> {
    let term_id = params
        .get("terminalId")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing terminalId".to_string()))?;
    let (child_arc, exit_code_arc) = {
        let map = terminals.lock().await;
        let term = map
            .get(term_id)
            .ok_or((-32000, "Unknown terminalId".to_string()))?;
        (term.child.clone(), term.exit_code.clone())
    };
    let mut guard = child_arc.lock().await;
    let code = if let Some(child) = guard.as_mut() {
        child.wait().await.ok().and_then(|s| s.code()).unwrap_or(0)
    } else {
        exit_code_arc.lock().await.unwrap_or(0)
    };
    *exit_code_arc.lock().await = Some(code);
    Ok(json!({ "exitCode": code }))
}

async fn handle_terminal_kill(
    params: Value,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
) -> std::result::Result<Value, (i64, String)> {
    let term_id = params
        .get("terminalId")
        .and_then(Value::as_str)
        .ok_or((-32602, "Missing terminalId".to_string()))?;
    let child_arc = {
        let map = terminals.lock().await;
        map.get(term_id).map(|t| t.child.clone())
    };
    if let Some(c) = child_arc {
        if let Some(mut child) = c.lock().await.take() {
            let _ = child.kill().await;
        }
    }
    Ok(json!({}))
}

async fn handle_terminal_release(
    params: Value,
    terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>>,
) -> std::result::Result<Value, (i64, String)> {
    if let Some(term_id) = params.get("terminalId").and_then(Value::as_str) {
        terminals.lock().await.remove(term_id);
    }
    Ok(json!({}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn test_mock_acp_handshake_and_streaming() -> Result<()> {
        // Minimal mock ACP server written in inline python3 / sh-free? Let's use python3 or node.
        let script = r#"
const readline = require('readline');
const rl = readline.createInterface({ input: process.stdin });
rl.on('line', (line) => {
  const msg = JSON.parse(line);
  if (msg.method === 'initialize') {
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { protocolVersion: 1, agentInfo: { name: 'mock-acp', version: '0.1.0' } }
    }));
  } else if (msg.method === 'session/new') {
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: {
        sessionId: 'sess-123',
        models: {
          currentModelId: 'm1',
          availableModels: [{ modelId: 'm1', name: 'Model 1' }, { modelId: 'm2', name: 'Model 2' }]
        }
      }
    }));
  } else if (msg.method === 'session/set_model') {
    console.log(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: {} }));
  } else if (msg.method === 'session/prompt') {
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-123',
        update: { sessionUpdate: 'agent_thought_chunk', content: { type: 'text', text: 'thinking...' } }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-123',
        update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'Hello from mock ACP!' } }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { stopReason: 'end_turn' }
    }));
  }
});
"#;
        let (client, mut rx) = AcpClient::spawn(AcpClientConfig {
            command: "node".to_string(),
            args: vec!["-e".to_string(), script.to_string()],
            env: BTreeMap::new(),
            cwd: std::env::temp_dir(),
            auto_approve: true,
            target: ExecTarget::Host,
            auth_methods: vec![],
            session_meta: None,
            extension_approval: None,
        })
        .await?;

        assert_eq!(
            client
                .init_result
                .agent_info
                .as_ref()
                .map(|i| i.name.as_str()),
            Some("mock-acp")
        );

        let sess = client.new_session(&std::env::temp_dir()).await?;
        assert_eq!(sess.session_id, "sess-123");
        let state = sess.model_state.clone().expect("models parsed");
        assert_eq!(state.current.as_deref(), Some("m1"));
        assert_eq!(state.models.len(), 2);
        client
            .set_model(&sess.session_id, Some(&state), "m2")
            .await?;

        let res = client.prompt(&sess.session_id, "Hi").await?;
        assert_eq!(res.stop_reason.as_deref(), Some("end_turn"));

        let mut saw_thought = false;
        let mut saw_text = false;
        while let Ok(ev) = rx.try_recv() {
            if let AcpEvent::SessionUpdate { update, .. } = ev {
                match update {
                    SessionUpdate::AgentThoughtChunk { text } if text == "thinking..." => {
                        saw_thought = true;
                    }
                    SessionUpdate::AgentMessageChunk { text } if text == "Hello from mock ACP!" => {
                        saw_text = true;
                    }
                    _ => {}
                }
            }
        }
        assert!(saw_thought);
        assert!(saw_text);
        client.shutdown().await;
        Ok(())
    }

    #[tokio::test]
    async fn load_session_suppresses_replayed_transcript_updates() -> Result<()> {
        if tokio::process::Command::new("node")
            .arg("--version")
            .output()
            .await
            .is_err()
        {
            return Ok(());
        }

        let script = r#"
const rl = require('readline').createInterface({ input: process.stdin });
rl.on('line', (line) => {
  if (!line.trim()) return;
  const msg = JSON.parse(line);
  if (msg.method === 'initialize') {
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { protocolVersion: 1, agentCapabilities: {}, agentInfo: { name: 'mock-acp', version: '0.1' } }
    }));
  } else if (msg.method === 'session/load') {
    // Per ACP spec, session/load replays prior turns before returning.
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-prev',
        update: { sessionUpdate: 'agent_thought_chunk', content: { type: 'text', text: 'old thought' } }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-prev',
        update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'old reply' } }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-prev',
        update: { sessionUpdate: 'tool_call', toolCallId: 'tc-old', title: 'old cmd', status: 'completed' }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-prev',
        update: { sessionUpdate: 'available_commands_update', availableCommands: [{ name: 'help', description: 'Show help' }] }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: {}
    }));
  } else if (msg.method === 'session/prompt') {
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      method: 'session/update',
      params: {
        sessionId: 'sess-prev',
        update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: 'new reply' } }
      }
    }));
    console.log(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { stopReason: 'end_turn' }
    }));
  }
});
"#;
        let (client, mut rx) = AcpClient::spawn(AcpClientConfig {
            command: "node".to_string(),
            args: vec!["-e".to_string(), script.to_string()],
            env: BTreeMap::new(),
            cwd: std::env::temp_dir(),
            auto_approve: true,
            target: ExecTarget::Host,
            auth_methods: vec![],
            session_meta: None,
            extension_approval: None,
        })
        .await?;

        client
            .load_session("sess-prev", &std::env::temp_dir())
            .await?;
        let res = client.prompt("sess-prev", "Continue").await?;
        assert_eq!(res.stop_reason.as_deref(), Some("end_turn"));

        let mut messages = Vec::new();
        let mut thoughts = Vec::new();
        let mut tools = Vec::new();
        let mut saw_commands = false;
        while let Ok(ev) = rx.try_recv() {
            if let AcpEvent::SessionUpdate { update, .. } = ev {
                match update {
                    SessionUpdate::AgentMessageChunk { text } => messages.push(text),
                    SessionUpdate::AgentThoughtChunk { text } => thoughts.push(text),
                    SessionUpdate::ToolCall { tool_call_id, .. } => tools.push(tool_call_id),
                    SessionUpdate::AvailableCommands { commands } => {
                        saw_commands = commands.iter().any(|(name, _)| name == "help");
                    }
                    _ => {}
                }
            }
        }
        assert_eq!(messages, vec!["new reply".to_string()]);
        assert!(thoughts.is_empty());
        assert!(tools.is_empty());
        assert!(saw_commands);
        client.shutdown().await;
        Ok(())
    }
}

fn is_windows_path(path: &str) -> bool {
    let b = path.as_bytes();
    (b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/'))
        || path.starts_with(r"\\")
}

/// A `file://` URI for an absolute Unix (`/home/x`), Windows (`C:\\x`), or
/// UNC (`\\\\server\\share\\x`) path, percent-encoding everything but
/// unreserved characters and `/`.
pub fn file_uri(path: &str) -> String {
    let encode = |s: &str, out: &mut String| {
        for b in s.bytes() {
            let c = b as char;
            if c.is_ascii_alphanumeric() || "-._~/:".contains(c) {
                out.push(c);
            } else {
                out.push_str(&format!("%{b:02X}"));
            }
        }
    };
    if let Some(unc) = path.strip_prefix(r"\\") {
        let mut out = String::from("file://");
        encode(&unc.replace('\\', "/"), &mut out);
        return out;
    }
    let mut p = if is_windows_path(path) {
        path.replace('\\', "/")
    } else {
        path.to_string()
    };
    if !p.starts_with('/') {
        p.insert(0, '/');
    }
    let mut out = String::from("file://");
    encode(&p, &mut out);
    out
}

#[cfg(test)]
mod file_uri_tests {
    use super::file_uri;

    #[test]
    fn encodes_unix_and_windows_paths() {
        assert_eq!(file_uri("/home/a b/x.png"), "file:///home/a%20b/x.png");
        assert_eq!(file_uri(r"/tmp/a\b.txt"), "file:///tmp/a%5Cb.txt");
        assert_eq!(
            file_uri(r"C:\Users\me\メモ.txt"),
            "file:///C:/Users/me/%E3%83%A1%E3%83%A2.txt"
        );
        assert_eq!(
            file_uri(r"\\server\share\a b.txt"),
            "file://server/share/a%20b.txt"
        );
    }

    #[tokio::test]
    async fn read_only_permission_allows_reads_same_mcp_asks_execute_and_denies_writes() {
        use super::{
            classify_read_only_permission, handle_agent_request, AcpEvent, ClientToolPolicy,
            ExecTarget, ManagedTerminal, PermissionDecision, ReadOnlyPermissionDecision,
        };
        use serde_json::json;
        use std::collections::HashMap;
        use std::sync::Arc;
        use tokio::sync::{mpsc, Mutex};

        let make_params = |kind: &str, title: &str| {
            json!({
                "sessionId": "sess-ro",
                "toolCall": {
                    "toolCallId": "tc-1",
                    "kind": kind,
                    "title": title,
                },
                "options": [
                    { "optionId": "allow-1", "name": "Allow once", "kind": "allow_once" },
                    { "optionId": "always-1", "name": "Always allow", "kind": "allow_always" },
                    { "optionId": "deny-1", "name": "Deny", "kind": "reject_once" }
                ]
            })
        };

        // Read-only workspace inspection and SAME MCP gateway tools are auto-allowed
        assert_eq!(
            classify_read_only_permission(&make_params("read", "File README.md")),
            ReadOnlyPermissionDecision::AutoAllow
        );
        assert_eq!(
            classify_read_only_permission(&make_params("search", "Search codebase")),
            ReadOnlyPermissionDecision::AutoAllow
        );
        assert_eq!(
            classify_read_only_permission(&make_params("think", "Plan next step")),
            ReadOnlyPermissionDecision::AutoAllow
        );
        assert_eq!(
            classify_read_only_permission(&make_params("other", "Run mcp_same_memory_list")),
            ReadOnlyPermissionDecision::AutoAllow
        );
        assert_eq!(
            classify_read_only_permission(&make_params("other", "mcp_same_example_report")),
            ReadOnlyPermissionDecision::AutoAllow
        );

        // The gateway handles authorization for both provider naming conventions.
        for (kind, title) in [
            ("other", "Run mcp_same_example_tool"),
            ("", "mcp__same__example_tool"),
        ] {
            assert_eq!(
                classify_read_only_permission(&make_params(kind, title)),
                ReadOnlyPermissionDecision::AutoAllow,
            );
        }

        // Command execution asks the user; edits/writes/deletes/moves and external tools are denied
        assert_eq!(
            classify_read_only_permission(&make_params("execute", "git status -sb")),
            ReadOnlyPermissionDecision::AskUser
        );
        for (kind, title) in [
            ("edit", "Edit README.md"),
            ("write", "Write output.txt"),
            ("delete", "Delete foo.rs"),
            ("move", "Move a.rs to b.rs"),
            ("switch_mode", "Switch to full access"),
            ("other", "Run external_write_tool"),
            ("other", "Run mcp_same_foo && rm -rf /"),
        ] {
            assert_eq!(
                classify_read_only_permission(&make_params(kind, title)),
                ReadOnlyPermissionDecision::AutoDeny,
                "ReadOnly ACP should auto-deny kind='{kind}', title='{title}'"
            );
        }

        let cwd = std::env::temp_dir();
        let terminals: Arc<Mutex<HashMap<String, ManagedTerminal>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let (event_tx, mut event_rx) = mpsc::unbounded_channel();

        // 1. Auto-allowed SAME MCP tool selects allow_once without prompting the user
        let allowed_resp = handle_agent_request(
            json!(1),
            "session/request_permission",
            make_params("other", "Run mcp_same_memory_get"),
            &cwd,
            &ExecTarget::Host,
            false,
            ClientToolPolicy::ReadOnly,
            terminals.clone(),
            event_tx.clone(),
        )
        .await;
        assert!(allowed_resp.error.is_none());
        let allowed_res = allowed_resp.result.unwrap();
        assert_eq!(allowed_res["outcome"]["outcome"], "selected");
        assert_eq!(allowed_res["outcome"]["optionId"], "allow-1");
        assert!(event_rx.try_recv().is_err());

        // 2. Edit/delete/move/external tools are auto-cancelled without prompting the user
        for (kind, title) in [
            ("edit", "Edit README.md"),
            ("delete", "Delete foo.rs"),
            ("move", "Move foo.rs"),
            ("other", "Run external_write_tool"),
        ] {
            let resp = handle_agent_request(
                json!(2),
                "session/request_permission",
                make_params(kind, title),
                &cwd,
                &ExecTarget::Host,
                false,
                ClientToolPolicy::ReadOnly,
                terminals.clone(),
                event_tx.clone(),
            )
            .await;
            assert!(resp.error.is_none());
            assert_eq!(resp.result.unwrap()["outcome"]["outcome"], "cancelled");
            assert!(event_rx.try_recv().is_err());
        }

        // 3. Execute in ReadOnly forwards PermissionRequest with allow_always stripped:
        //    3a. User selects allow_once -> selected
        let tx_allow = event_tx.clone();
        let terms_allow = terminals.clone();
        let cwd_allow = cwd.clone();
        let allow_task = tokio::spawn(async move {
            handle_agent_request(
                json!(3),
                "session/request_permission",
                make_params("execute", "python3 analyze.py"),
                &cwd_allow,
                &ExecTarget::Host,
                true, // even if auto_approve flag were true, ReadOnly must still ask
                ClientToolPolicy::ReadOnly,
                terms_allow,
                tx_allow,
            )
            .await
        });
        let ev = event_rx.recv().await.expect("expected PermissionRequest");
        match ev {
            AcpEvent::PermissionRequest {
                title,
                options,
                responder,
                ..
            } => {
                assert_eq!(title, "python3 analyze.py");
                let kinds: Vec<&str> = options.iter().map(|o| o.kind.as_str()).collect();
                assert_eq!(kinds, vec!["allow_once", "reject_once"]);
                responder.respond(PermissionDecision::Selected {
                    option_id: "allow-1".to_string(),
                });
            }
            _ => panic!("expected AcpEvent::PermissionRequest"),
        }
        let exec_allow_resp = allow_task.await.unwrap();
        assert!(exec_allow_resp.error.is_none());
        let exec_allow_res = exec_allow_resp.result.unwrap();
        assert_eq!(exec_allow_res["outcome"]["outcome"], "selected");
        assert_eq!(exec_allow_res["outcome"]["optionId"], "allow-1");

        //    3b. User cancels -> cancelled
        let tx_deny = event_tx.clone();
        let terms_deny = terminals.clone();
        let cwd_deny = cwd.clone();
        let deny_task = tokio::spawn(async move {
            handle_agent_request(
                json!(4),
                "session/request_permission",
                make_params("execute", "git status -sb"),
                &cwd_deny,
                &ExecTarget::Host,
                false,
                ClientToolPolicy::ReadOnly,
                terms_deny,
                tx_deny,
            )
            .await
        });
        let ev = event_rx.recv().await.expect("expected PermissionRequest");
        match ev {
            AcpEvent::PermissionRequest { responder, .. } => {
                responder.respond(PermissionDecision::Cancelled);
            }
            _ => panic!("expected AcpEvent::PermissionRequest"),
        }
        let exec_deny_resp = deny_task.await.unwrap();
        assert!(exec_deny_resp.error.is_none());
        assert_eq!(
            exec_deny_resp.result.unwrap()["outcome"]["outcome"],
            "cancelled"
        );

        // 4. fs/write_text_file and terminal/create remain disabled in ReadOnly
        let write_resp = handle_agent_request(
            json!(5),
            "fs/write_text_file",
            json!({ "path": "blocked.txt", "content": "nope" }),
            &cwd,
            &ExecTarget::Host,
            false,
            ClientToolPolicy::ReadOnly,
            terminals.clone(),
            event_tx.clone(),
        )
        .await;
        assert_eq!(write_resp.error.as_ref().map(|e| e.code), Some(-32601));

        let term_resp = handle_agent_request(
            json!(6),
            "terminal/create",
            json!({ "command": "echo", "args": ["hi"] }),
            &cwd,
            &ExecTarget::Host,
            false,
            ClientToolPolicy::ReadOnly,
            terminals.clone(),
            event_tx.clone(),
        )
        .await;
        assert_eq!(term_resp.error.as_ref().map(|e| e.code), Some(-32601));
        assert!(event_rx.try_recv().is_err());

        // Agent Harness: only permission requests are answered.
        for method in ["fs/read_text_file", "fs/write_text_file", "terminal/create"] {
            let res = handle_agent_request(
                json!(9),
                method,
                json!({"path": "/etc/hosts", "content": "x", "command": "true"}),
                &cwd,
                &ExecTarget::Host,
                true,
                ClientToolPolicy::PermissionsOnly,
                terminals.clone(),
                event_tx.clone(),
            )
            .await;
            assert!(res.result.is_none(), "{method} must be refused");
            assert_eq!(res.error.unwrap().code, -32601);
        }
        assert!(event_rx.try_recv().is_err());

        // 5. ClientToolPolicy::NoTools denies EVERYTHING (including execute, read, SAME MCP, fs/read)
        for (kind, title) in [
            ("execute", "git status"),
            ("read", "README.md"),
            ("other", "Run mcp_same_memory_list"),
        ] {
            let resp = handle_agent_request(
                json!(7),
                "session/request_permission",
                make_params(kind, title),
                &cwd,
                &ExecTarget::Host,
                true,
                ClientToolPolicy::NoTools,
                terminals.clone(),
                event_tx.clone(),
            )
            .await;
            assert!(resp.error.is_none());
            assert_eq!(resp.result.unwrap()["outcome"]["outcome"], "cancelled");
            assert!(event_rx.try_recv().is_err());
        }
        for method in ["fs/read_text_file", "fs/write_text_file", "terminal/create"] {
            let resp = handle_agent_request(
                json!(8),
                method,
                json!({}),
                &cwd,
                &ExecTarget::Host,
                false,
                ClientToolPolicy::NoTools,
                terminals.clone(),
                event_tx.clone(),
            )
            .await;
            assert_eq!(resp.error.as_ref().map(|e| e.code), Some(-32601));
        }
    }
}

#[cfg(test)]
mod auth_tests {
    use super::*;

    /// A Grok-style agent: names a default auth method in `initialize._meta`,
    /// requires `authenticate` before `session/new`, reads session `_meta`,
    /// and answers an `_x.ai/...` extension request.
    const AUTH_AGENT: &str = r#"
const readline = require('readline');
const rl = readline.createInterface({ input: process.stdin });
let authed = null;
const reply = (id, result) => console.log(JSON.stringify({ jsonrpc: '2.0', id, result }));
rl.on('line', (line) => {
  const msg = JSON.parse(line);
  if (msg.method === 'initialize') {
    reply(msg.id, {
      protocolVersion: 1,
      authMethods: [{ id: 'xai.api_key', name: 'xai.api_key' }, { id: 'cached_token', name: 'cached_token' }, { id: 'grok.com', name: 'Grok' }],
      _meta: { defaultAuthMethodId: process.env.DEFAULT_AUTH || null }
    });
  } else if (msg.method === 'authenticate') {
    authed = msg.params.methodId;
    reply(msg.id, {});
  } else if (msg.method === 'session/new') {
    if (!authed) {
      console.log(JSON.stringify({ jsonrpc: '2.0', id: msg.id, error: { code: -32000, message: 'Authentication required' } }));
    } else {
      reply(msg.id, { sessionId: 'auth=' + authed + ';meta=' + JSON.stringify(msg.params._meta || null) });
    }
  } else if (msg.method === '_x.ai/billing') {
    reply(msg.id, { config: { creditUsagePercent: 12.5 } });
  } else if (msg.id !== undefined) {
    console.log(JSON.stringify({ jsonrpc: '2.0', id: msg.id, error: { code: -32601, message: 'Method not found' } }));
  }
});
"#;

    async fn spawn_auth_agent(
        default_auth: &str,
        auth_methods: &[&str],
        session_meta: Option<serde_json::Map<String, Value>>,
    ) -> Result<AcpClient> {
        let mut env = BTreeMap::new();
        env.insert("DEFAULT_AUTH".to_string(), default_auth.to_string());
        let (client, _rx) = AcpClient::spawn(AcpClientConfig {
            command: "node".to_string(),
            args: vec!["-e".to_string(), AUTH_AGENT.to_string()],
            env,
            cwd: std::env::temp_dir(),
            auto_approve: false,
            target: ExecTarget::Host,
            auth_methods: auth_methods.iter().map(|s| s.to_string()).collect(),
            session_meta,
            extension_approval: None,
        })
        .await?;
        Ok(client)
    }

    #[tokio::test]
    async fn authenticates_with_allowed_default_method_and_sends_session_meta() -> Result<()> {
        if which_node().is_none() {
            return Ok(());
        }
        let mut meta = serde_json::Map::new();
        meta.insert("askUserQuestion".to_string(), json!(false));
        let client =
            spawn_auth_agent("cached_token", &["cached_token", "xai.api_key"], Some(meta)).await?;
        assert_eq!(client.authenticated_with.as_deref(), Some("cached_token"));
        assert_eq!(
            client.init_result.default_auth_method_id(),
            Some("cached_token")
        );
        let res = client.new_session(&std::env::temp_dir()).await?;
        assert_eq!(
            res.session_id,
            r#"auth=cached_token;meta={"askUserQuestion":false}"#
        );
        let billing = client.ext_request("x.ai/billing", json!({})).await?;
        assert_eq!(billing["config"]["creditUsagePercent"], json!(12.5));
        client.shutdown().await;
        Ok(())
    }

    #[tokio::test]
    async fn never_authenticates_without_allowlist_or_with_interactive_default() -> Result<()> {
        if which_node().is_none() {
            return Ok(());
        }
        // Baseline (other ACP agents): no allowlist, no authenticate call.
        let client = spawn_auth_agent("cached_token", &[], None).await?;
        assert!(client.authenticated_with.is_none());
        assert!(client.new_session(&std::env::temp_dir()).await.is_err());
        client.shutdown().await;
        // An interactive default is never selected on the user's behalf.
        let client = spawn_auth_agent("grok.com", &["cached_token", "xai.api_key"], None).await?;
        assert!(client.authenticated_with.is_none());
        client.shutdown().await;
        Ok(())
    }

    fn which_node() -> Option<()> {
        std::process::Command::new("node")
            .arg("--version")
            .output()
            .ok()
            .filter(|o| o.status.success())
            .map(|_| ())
    }
}
