//! The chat pane: one agent per project, started on request. What it sends reaches the page as
//! `chat` events, `{ project, event }`.

use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex};

use harness_chat::{Chat, Event, Opened};
use serde::Serialize;
use tauri::{AppHandle, Emitter, State};

#[derive(Default)]
pub struct Chats(Mutex<HashMap<String, Arc<Chat>>>);

impl Chats {
    fn get(&self, project: &str) -> Result<Arc<Chat>, String> {
        self.0
            .lock()
            .unwrap()
            .get(project)
            .cloned()
            .ok_or_else(|| "No agent runs for this project. Start one.".into())
    }
}

#[derive(Clone, Serialize)]
struct Shown<'a> {
    project: &'a str,
    event: Event,
}

/// Start the agent in the project's folder; an agent that ran for it before is ended.
#[tauri::command]
pub async fn chat_start(
    app: AppHandle,
    chats: State<'_, Chats>,
    project: String,
    folder: String,
    command: String,
) -> Result<Opened, String> {
    let before = chats.0.lock().unwrap().remove(&project);
    if let Some(before) = before {
        before.stop().await;
    }
    let key = project.clone();
    let (chat, opened) = Chat::start(&command, Path::new(&folder), move |event| {
        let _ = app.emit(
            "chat",
            Shown {
                project: &key,
                event,
            },
        );
    })
    .await?;
    chats.0.lock().unwrap().insert(project, Arc::new(chat));
    Ok(opened)
}

#[tauri::command]
pub async fn chat_prompt(
    chats: State<'_, Chats>,
    project: String,
    text: String,
) -> Result<String, String> {
    let chat = chats.get(&project)?;
    chat.prompt(&text).await
}

#[tauri::command]
pub fn chat_answer(
    chats: State<'_, Chats>,
    project: String,
    id: String,
    option: Option<String>,
) -> Result<(), String> {
    chats.get(&project)?.answer(&id, option.as_deref())
}

#[tauri::command]
pub async fn chat_cancel(chats: State<'_, Chats>, project: String) -> Result<(), String> {
    let chat = chats.get(&project)?;
    chat.cancel().await
}

#[tauri::command]
pub async fn chat_mode(
    chats: State<'_, Chats>,
    project: String,
    mode: String,
) -> Result<(), String> {
    let chat = chats.get(&project)?;
    chat.set_mode(&mode).await
}

#[tauri::command]
pub async fn chat_profile(
    chats: State<'_, Chats>,
    project: String,
    profile: String,
) -> Result<Event, String> {
    let chat = chats.get(&project)?;
    chat.set_profile(&profile).await
}

#[tauri::command]
pub async fn chat_stop(chats: State<'_, Chats>, project: String) -> Result<(), String> {
    let chat = chats.0.lock().unwrap().remove(&project);
    if let Some(chat) = chat {
        chat.stop().await;
    }
    Ok(())
}
