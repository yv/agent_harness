//! The chat against the real ACP server of Agent Harness, with scripted models
//! (`scripted_agent.py`). Needs `uv` and the repository's Python environment.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use harness_chat::{Chat, Event};

#[tokio::test]
async fn permissions_report_uses_the_cargo_checkout_by_default() {
    if !repository().join(".venv/bin/harness").is_file() {
        eprintln!("skipped: needs the repository's Python environment (uv sync)");
        return;
    }
    let workspace = tempfile::tempdir().unwrap();
    let scope = workspace.path().join("custom scope.yaml");
    std::fs::write(&scope, "schema: 1\nrepositories: {default: closed}\n").unwrap();
    let report = harness_chat::inspect_permissions(
        "harness acp --scope 'custom scope.yaml'",
        workspace.path(),
    )
    .await
    .expect("the checkout launcher reports repository permissions");
    assert_eq!(report["repositories"]["default"], "closed");
    assert_eq!(report["checkout_remotes"], serde_json::json!([]));
}

fn repository() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .unwrap()
}

async fn start(workspace: &Path) -> (Chat, harness_chat::Opened, Arc<Mutex<Vec<Event>>>) {
    let root = repository();
    let line = format!(
        "uv run --project '{}' python '{}'",
        root.display(),
        root.join("apps/settings/chat/tests/scripted_agent.py")
            .display()
    );
    let seen: Arc<Mutex<Vec<Event>>> = Arc::default();
    let shown = seen.clone();
    let (chat, opened) = Chat::start(&line, workspace, move |e| shown.lock().unwrap().push(e))
        .await
        .expect("the scripted agent starts");
    (chat, opened, seen)
}

/// The first question that is not answered yet.
async fn question(seen: &Mutex<Vec<Event>>, after: usize) -> (String, Vec<String>) {
    for _ in 0..200 {
        let found = seen.lock().unwrap()[after..].iter().find_map(|e| match e {
            Event::Ask { id, options, .. } => {
                Some((id.clone(), options.iter().map(|o| o.id.clone()).collect()))
            }
            _ => None,
        });
        if let Some(found) = found {
            return found;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("no question came: {:?}", seen.lock().unwrap());
}

fn reply(seen: &Mutex<Vec<Event>>, after: usize) -> String {
    seen.lock().unwrap()[after..]
        .iter()
        .filter_map(|e| match e {
            Event::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn a_session_with_the_harness() {
    if which("uv").is_none() || !repository().join(".venv").exists() {
        eprintln!("skipped: needs uv and the repository's Python environment (uv sync)");
        return;
    }
    let workspace = tempfile::tempdir().unwrap();
    let ws = workspace.path().canonicalize().unwrap();
    let (chat, opened, seen) = start(&ws).await;
    let chat = Arc::new(chat);

    assert_eq!(opened.mode.as_deref(), Some("ask"));
    let modes: Vec<_> = opened.modes.iter().map(|m| m.id.as_str()).collect();
    assert_eq!(modes, ["ask", "accept_edits", "auto"]);
    assert_eq!(opened.profile.as_deref(), Some("default"));
    assert!(opened.profiles.len() > 1);

    // The write asks first; approved, the file is there.
    let turn = tokio::spawn({
        let chat = chat.clone();
        async move { chat.prompt("hello there").await }
    });
    let (id, options) = question(&seen, 0).await;
    assert_eq!(options, ["approve", "reject", "approve_always"]);
    chat.answer(&id, Some("approve")).unwrap();
    assert_eq!(turn.await.unwrap().unwrap(), "end_turn");
    assert_eq!(
        std::fs::read_to_string(ws.join("note.txt")).unwrap(),
        "hello there"
    );
    assert!(
        reply(&seen, 0).contains("You said: hello there"),
        "{:?}",
        seen.lock().unwrap()
    );
    assert!(chat.answer(&id, Some("approve")).is_err());

    // Rejected, it stays as it was.
    let after = seen.lock().unwrap().len();
    let turn = tokio::spawn({
        let chat = chat.clone();
        async move { chat.prompt("second").await }
    });
    let (id, _) = question(&seen, after).await;
    chat.answer(&id, Some("reject")).unwrap();
    turn.await.unwrap().unwrap();
    assert_eq!(
        std::fs::read_to_string(ws.join("note.txt")).unwrap(),
        "hello there"
    );

    // In `auto` nothing is asked.
    chat.set_mode("auto").await.unwrap();
    let after = seen.lock().unwrap().len();
    chat.prompt("third").await.unwrap();
    assert_eq!(
        std::fs::read_to_string(ws.join("note.txt")).unwrap(),
        "third"
    );
    assert!(
        !seen.lock().unwrap()[after..]
            .iter()
            .any(|e| matches!(e, Event::Ask { .. }))
    );

    let other = opened.profiles[1].id.clone();
    match chat.set_profile(&other).await.unwrap() {
        Event::Profiles { current, .. } => assert_eq!(current, Some(other)),
        event => panic!("{event:?}"),
    }

    chat.stop().await;
    for _ in 0..100 {
        if seen
            .lock()
            .unwrap()
            .iter()
            .any(|e| matches!(e, Event::Ended { .. }))
        {
            return;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("the agent did not end");
}

fn which(program: &str) -> Option<PathBuf> {
    std::env::split_paths(&std::env::var_os("PATH")?)
        .map(|dir| dir.join(program))
        .find(|path| path.is_file())
}
