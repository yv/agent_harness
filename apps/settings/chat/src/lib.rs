//! A chat with the ACP server of Agent Harness (`harness acp`), through the ACP client of SAME
//! (`same-acp`, vendored in `vendor/`). The agent is offered no client file or terminal methods,
//! so everything it runs stays in its own sandbox. What the agent sends is turned into [`Event`]s that the window can show as
//! they are, and questions are answered by their id.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use same_acp::{
    AcpClient, AcpClientConfig, AcpEvent, AcpModelState, ExecTarget, PermissionDecision,
    PermissionResponder, SessionUpdate,
};
use serde::Serialize;
use serde_json::Value;

/// One thing to show, in the order it came.
#[derive(Debug, Clone, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Event {
    /// A piece of the agent's reply.
    Text { text: String },
    /// A piece of what the model thought.
    Thought { text: String },
    /// A tool call started, or changed. Fields that are not given stay as they were.
    Tool {
        id: String,
        title: Option<String>,
        status: Option<String>,
        input: Option<Value>,
        output: Option<Value>,
    },
    /// The agent asks before it goes on.
    Ask {
        id: String,
        title: String,
        detail: String,
        options: Vec<Choice>,
    },
    /// The plan, as a whole.
    Plan { entries: Vec<PlanEntry> },
    /// How much of the context is used, and what the session cost so far.
    Usage {
        used: Option<u64>,
        size: Option<u64>,
        cost: Option<String>,
    },
    /// The profile list or the chosen profile changed.
    Profiles {
        choices: Vec<Choice>,
        current: Option<String>,
    },
    /// The mode changed.
    Mode { current: String },
    /// A line the agent wrote to stderr.
    Log { line: String },
    /// The agent process ended.
    Ended { code: Option<i32> },
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Choice {
    pub id: String,
    pub name: String,
    pub description: String,
}

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct PlanEntry {
    pub content: String,
    pub status: String,
}

/// What a new session offers.
#[derive(Debug, Clone, Serialize)]
pub struct Opened {
    pub session_id: String,
    pub agent: String,
    pub modes: Vec<Choice>,
    pub mode: Option<String>,
    pub profiles: Vec<Choice>,
    pub profile: Option<String>,
}

/// How to start the agent: a command line, split as a shell would split simple words.
pub fn command_line(line: &str) -> Result<(String, Vec<String>), String> {
    let mut words = Vec::new();
    let mut word = String::new();
    let mut quote = None;
    let mut started = false;
    let mut chars = line.chars();
    while let Some(c) = chars.next() {
        match (quote, c) {
            (Some(q), c) if c == q => quote = None,
            (Some('"'), '\\') => word.extend(chars.next()),
            (Some(_), c) => word.push(c),
            (None, '\'' | '"') => {
                quote = Some(c);
                started = true;
            }
            (None, '\\') => {
                word.extend(chars.next());
                started = true;
            }
            (None, c) if c.is_whitespace() => {
                if started {
                    words.push(std::mem::take(&mut word));
                    started = false;
                }
            }
            (None, c) => {
                word.push(c);
                started = true;
            }
        }
    }
    if quote.is_some() {
        return Err("The command has a quote that is not closed.".into());
    }
    if started {
        words.push(word);
    }
    let mut words = words.into_iter();
    let program = words
        .next()
        .ok_or("No command is given to start the agent.")?;
    Ok((program, words.collect()))
}

fn checkout_binary(checkout: &Path) -> Option<std::path::PathBuf> {
    let checkout = checkout.canonicalize().ok()?;
    let launcher = checkout.join("bin/harness-acp");
    (launcher.is_file() && checkout.join(".venv/bin/harness").is_file()).then_some(launcher)
}

pub fn checkout_launcher(checkout: &Path) -> Result<String, String> {
    let path = checkout_binary(checkout)
        .and_then(|path| path.to_str().map(str::to_owned))
        .ok_or("Choose an Agent Harness checkout with bin/harness-acp and a Python environment set up with uv sync.")?;
    Ok(format!(
        "\"{}\"",
        path.replace('\\', "\\\\").replace('"', "\\\"")
    ))
}

fn agent_command(line: &str) -> Result<(String, Vec<String>), String> {
    let (program, args) = command_line(line)?;
    if program == "harness" && args.first().is_some_and(|arg| arg == "acp") {
        let built_in_checkout = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        if let Some(launcher) = checkout_binary(&built_in_checkout) {
            return Ok((launcher.to_string_lossy().into_owned(), args[1..].to_vec()));
        }
    }
    Ok((program, args))
}

/// Inspect the policy with the same launcher and working directory as a new chat.
pub async fn inspect_permissions(line: &str, cwd: &Path) -> Result<Value, String> {
    let (program, mut args) = agent_command(line)?;
    args.push("--inspect-permissions".into());
    let mut command =
        same_acp::exec::build_command(&ExecTarget::Host, &program, &args, cwd, &BTreeMap::new())
            .await;
    let output = tokio::time::timeout(
        Duration::from_secs(30),
        command.stdin(Stdio::null()).kill_on_drop(true).output(),
    )
    .await
    .map_err(|_| "The agent took too long to report its permissions.".to_string())?
    .map_err(|error| format!("Could not start {program}: {error}"))?;

    if !output.status.success() {
        let detail = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "The agent could not report its permissions ({}). {}",
            output.status,
            detail.trim()
        ));
    }

    serde_json::from_slice(&output.stdout)
        .map_err(|_| "The agent did not return a permissions report.".to_string())
}

/// A running agent with one session.
pub struct Chat {
    client: AcpClient,
    session_id: String,
    models: Mutex<Option<AcpModelState>>,
    questions: Arc<Mutex<HashMap<String, PermissionResponder>>>,
}

impl Chat {
    /// Start the agent in `cwd` and open a session there. `show` gets every event, also after
    /// this returns, from another thread.
    pub async fn start(
        line: &str,
        cwd: &Path,
        show: impl Fn(Event) + Send + Sync + 'static,
    ) -> Result<(Chat, Opened), String> {
        let (command, args) = agent_command(line)?;
        let config = AcpClientConfig {
            command: command.clone(),
            args,
            env: BTreeMap::new(),
            cwd: cwd.to_path_buf(),
            auto_approve: false,
            target: ExecTarget::Host,
            auth_methods: vec![],
            session_meta: None,
            extension_approval: None,
        };
        let (client, mut events) = AcpClient::spawn_permissions_only(config)
            .await
            .map_err(|e| format!("{e:#}"))?;
        let questions: Arc<Mutex<HashMap<String, PermissionResponder>>> = Arc::default();
        let waiting = questions.clone();
        tokio::spawn(async move {
            while let Some(event) = events.recv().await {
                for shown in translate(event, &waiting) {
                    show(shown);
                }
            }
        });
        let opened = match client.new_session(cwd).await {
            Ok(opened) => opened,
            Err(error) => {
                client.shutdown().await;
                return Err(format!("{error:#}"));
            }
        };
        let (modes, mode) = modes(opened.modes.as_ref());
        let (profiles, profile) = profiles(opened.model_state.as_ref());
        let agent = client
            .init_result
            .agent_info
            .as_ref()
            .map(|a| a.title.clone().unwrap_or_else(|| a.name.clone()))
            .unwrap_or(command);
        let chat = Chat {
            client,
            session_id: opened.session_id.clone(),
            models: Mutex::new(opened.model_state),
            questions,
        };
        Ok((
            chat,
            Opened {
                session_id: opened.session_id,
                agent,
                modes,
                mode,
                profiles,
                profile,
            },
        ))
    }

    /// Send a message and wait until the agent is done with it. Gives the stop reason.
    pub async fn prompt(&self, text: &str) -> Result<String, String> {
        let done = self
            .client
            .prompt(&self.session_id, text)
            .await
            .map_err(|e| format!("{e:#}"))?;
        Ok(done.stop_reason.unwrap_or_else(|| "end_turn".into()))
    }

    /// Answer a question with one of its options, or with none, which cancels it.
    pub fn answer(&self, id: &str, option: Option<&str>) -> Result<(), String> {
        let responder = self
            .questions
            .lock()
            .unwrap()
            .remove(id)
            .ok_or("This question was answered already.")?;
        responder.respond(match option {
            Some(option) => PermissionDecision::Selected {
                option_id: option.into(),
            },
            None => PermissionDecision::Cancelled,
        });
        Ok(())
    }

    /// Stop the turn that runs. Open questions are cancelled too.
    pub async fn cancel(&self) -> Result<(), String> {
        let open: Vec<_> = self.questions.lock().unwrap().drain().collect();
        for (_, responder) in open {
            responder.respond(PermissionDecision::Cancelled);
        }
        self.client
            .cancel(&self.session_id)
            .await
            .map_err(|e| format!("{e:#}"))
    }

    pub async fn set_mode(&self, mode: &str) -> Result<(), String> {
        self.client
            .set_mode(&self.session_id, mode)
            .await
            .map_err(|e| format!("{e:#}"))
    }

    /// Choose a model profile. Gives the profiles as the agent has them then.
    pub async fn set_profile(&self, profile: &str) -> Result<Event, String> {
        let before = self.models.lock().unwrap().clone();
        let after = self
            .client
            .set_model(&self.session_id, before.as_ref(), profile)
            .await
            .map_err(|e| format!("{e:#}"))?;
        let mut models = self.models.lock().unwrap();
        if let Some(after) = after {
            *models = Some(after);
        } else if let Some(state) = models.as_mut() {
            state.current = Some(profile.into());
        }
        let (choices, current) = profiles(models.as_ref());
        Ok(Event::Profiles { choices, current })
    }

    /// End the agent process.
    pub async fn stop(&self) {
        let open: Vec<_> = self.questions.lock().unwrap().drain().collect();
        for (_, responder) in open {
            responder.respond(PermissionDecision::Cancelled);
        }
        self.client.shutdown().await;
    }
}

fn text(value: Option<&Value>, key: &str) -> String {
    value
        .and_then(|v| v.get(key))
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string()
}

fn modes(modes: Option<&Value>) -> (Vec<Choice>, Option<String>) {
    let choices = modes
        .and_then(|m| m.get("availableModes"))
        .and_then(Value::as_array)
        .map(|all| {
            all.iter()
                .map(|m| Choice {
                    id: text(Some(m), "id"),
                    name: text(Some(m), "name"),
                    description: text(Some(m), "description"),
                })
                .collect()
        })
        .unwrap_or_default();
    let current = modes
        .and_then(|m| m.get("currentModeId"))
        .and_then(Value::as_str)
        .map(str::to_string);
    (choices, current)
}

fn profiles(state: Option<&AcpModelState>) -> (Vec<Choice>, Option<String>) {
    let Some(state) = state else {
        return (vec![], None);
    };
    let choices = state
        .models
        .iter()
        .map(|m| Choice {
            id: m.id.clone(),
            name: m.name.clone(),
            description: m.description.clone(),
        })
        .collect();
    (choices, state.current.clone())
}

/// What the window shows of an event from the agent. Questions are kept to be answered.
fn translate(
    event: AcpEvent,
    questions: &Mutex<HashMap<String, PermissionResponder>>,
) -> Vec<Event> {
    match event {
        AcpEvent::SessionUpdate { update, .. } => from_update(update).into_iter().collect(),
        AcpEvent::PermissionRequest {
            request_id,
            title,
            description,
            options,
            responder,
            ..
        } => {
            questions
                .lock()
                .unwrap()
                .insert(request_id.clone(), responder);
            vec![Event::Ask {
                id: request_id,
                title,
                detail: description,
                options: options
                    .into_iter()
                    .map(|o| Choice {
                        id: o.option_id,
                        name: o.name,
                        description: o.kind,
                    })
                    .collect(),
            }]
        }
        AcpEvent::StderrLine(line) => vec![Event::Log { line }],
        AcpEvent::ProcessExited(code) => {
            let open: Vec<_> = questions.lock().unwrap().drain().collect();
            drop(open);
            vec![Event::Ended { code }]
        }
    }
}

fn from_update(update: SessionUpdate) -> Option<Event> {
    Some(match update {
        SessionUpdate::AgentMessageChunk { text } => Event::Text { text },
        SessionUpdate::AgentThoughtChunk { text } => Event::Thought { text },
        SessionUpdate::ToolCall {
            tool_call_id,
            title,
            status,
            raw_input,
            ..
        } => Event::Tool {
            id: tool_call_id,
            title: Some(title),
            status: Some(status),
            input: raw_input,
            output: None,
        },
        SessionUpdate::ToolCallUpdate {
            tool_call_id,
            title,
            status,
            raw_input,
            raw_output,
            ..
        } => Event::Tool {
            id: tool_call_id,
            title,
            status,
            input: raw_input,
            output: raw_output,
        },
        SessionUpdate::ModelState(state) => {
            let (choices, current) = profiles(Some(&state));
            Event::Profiles { choices, current }
        }
        SessionUpdate::AvailableCommands { .. } => return None,
        SessionUpdate::Other(raw) => return from_raw(&raw),
    })
}

/// The updates that `same-acp` leaves as they came.
fn from_raw(raw: &Value) -> Option<Event> {
    let number = |key: &str| raw.get(key).and_then(Value::as_u64);
    match raw.get("sessionUpdate").and_then(Value::as_str)? {
        "plan" => Some(Event::Plan {
            entries: raw
                .get("entries")
                .and_then(Value::as_array)
                .map(|all| {
                    all.iter()
                        .map(|e| PlanEntry {
                            content: text(Some(e), "content"),
                            status: text(Some(e), "status"),
                        })
                        .collect()
                })
                .unwrap_or_default(),
        }),
        "usage_update" => Some(Event::Usage {
            used: number("used"),
            size: number("size"),
            cost: raw.get("cost").and_then(|c| {
                let amount = c.get("amount").and_then(Value::as_f64)?;
                let currency = c.get("currency").and_then(Value::as_str).unwrap_or("USD");
                Some(format!("{amount:.2} {currency}"))
            }),
        }),
        "current_mode_update" => Some(Event::Mode {
            current: raw.get("currentModeId").and_then(Value::as_str)?.into(),
        }),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_command_line_is_split_into_words() {
        assert_eq!(
            command_line("harness acp").unwrap(),
            ("harness".into(), vec!["acp".into()])
        );
        assert_eq!(
            command_line(r#"uv run --project "/my dir" harness acp --scope 'a b.yaml'"#).unwrap(),
            (
                "uv".into(),
                [
                    "run",
                    "--project",
                    "/my dir",
                    "harness",
                    "acp",
                    "--scope",
                    "a b.yaml"
                ]
                .map(String::from)
                .to_vec()
            )
        );
        assert_eq!(
            command_line(r"a\ b ''").unwrap(),
            ("a b".into(), vec!["".into()])
        );
        assert!(command_line("  ").is_err());
        assert!(command_line("harness 'acp").is_err());
    }

    #[test]
    fn plans_usage_and_modes_come_from_raw_updates() {
        let plan = json!({"sessionUpdate": "plan", "entries": [
            {"content": "Read", "status": "completed", "priority": "medium"},
            {"content": "Write", "status": "pending", "priority": "medium"}]});
        assert_eq!(
            from_raw(&plan),
            Some(Event::Plan {
                entries: vec![
                    PlanEntry {
                        content: "Read".into(),
                        status: "completed".into()
                    },
                    PlanEntry {
                        content: "Write".into(),
                        status: "pending".into()
                    },
                ]
            })
        );
        let usage = json!({"sessionUpdate": "usage_update", "used": 1200, "size": 200000,
            "cost": {"amount": 0.0213, "currency": "USD"}});
        assert_eq!(
            from_raw(&usage),
            Some(Event::Usage {
                used: Some(1200),
                size: Some(200000),
                cost: Some("0.02 USD".into())
            })
        );
        let mode = json!({"sessionUpdate": "current_mode_update", "currentModeId": "auto"});
        assert_eq!(
            from_raw(&mode),
            Some(Event::Mode {
                current: "auto".into()
            })
        );
        assert_eq!(from_raw(&json!({"sessionUpdate": "something_new"})), None);
    }

    #[test]
    fn events_are_tagged_by_kind() {
        let event = Event::Text { text: "hi".into() };
        assert_eq!(
            serde_json::to_value(event).unwrap(),
            json!({"kind": "text", "text": "hi"})
        );
    }
}
