#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod chat;

use std::path::Path;

use scope_file::{Listing, Overview, Places, Project, ScopeFile};
use tauri::State;

// Commands without `async` run on the main thread, one after the other, so two changes cannot mix.

#[tauri::command]
fn overview(file: State<'_, ScopeFile>) -> Result<Overview, String> {
    file.overview()
}

#[tauri::command]
fn add_project(file: State<'_, ScopeFile>, folder: &str) -> Result<String, String> {
    file.add(Path::new(folder))
}

#[tauri::command]
fn remove_project(file: State<'_, ScopeFile>, key: &str, version: &str) -> Result<(), String> {
    file.remove(key, version)
}

#[tauri::command]
fn save_project(file: State<'_, ScopeFile>, project: Project, version: &str) -> Result<(), String> {
    file.save(&project, version)
}

/// The real path of a chosen folder, as the rules name it.
#[tauri::command]
fn real_folder(folder: &str) -> Result<String, String> {
    scope_file::real_folder(Path::new(folder))
}

#[tauri::command]
fn list_dir(path: &str) -> Result<Listing, String> {
    scope_file::list_dir(Path::new(path))
}

#[tauri::command]
fn home(file: State<'_, ScopeFile>) -> String {
    file.places().home.display().to_string()
}

#[tauri::command]
fn known_hosts(file: State<'_, ScopeFile>) -> Vec<String> {
    scope_file::ssh_config_hosts(&file.places().home)
}

#[tauri::command]
async fn inspect_permissions(
    file: State<'_, ScopeFile>,
    folder: String,
    command: String,
) -> Result<serde_json::Value, String> {
    let report = harness_chat::inspect_permissions(&command, Path::new(&folder)).await?;
    let editable = report["scope_file"].as_str().is_some_and(|path| {
        scope_file::real_path(Path::new(path)) == scope_file::real_path(&file.places().scope_file)
    });
    Ok(serde_json::json!({ "report": report, "editable": editable }))
}

#[tauri::command]
fn checkout_launcher(folder: &str) -> Result<String, String> {
    harness_chat::checkout_launcher(Path::new(folder))
}

fn main() {
    let places = Places::of_user().expect("the home directory is needed to find scope.yaml");
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(ScopeFile::new(places))
        .manage(chat::Chats::default())
        .invoke_handler(tauri::generate_handler![
            overview,
            add_project,
            remove_project,
            save_project,
            real_folder,
            list_dir,
            home,
            known_hosts,
            inspect_permissions,
            checkout_launcher,
            chat::chat_start,
            chat::chat_prompt,
            chat::chat_answer,
            chat::chat_cancel,
            chat::chat_mode,
            chat::chat_profile,
            chat::chat_stop
        ])
        .run(tauri::generate_context!())
        .expect("the window could not be opened");
}
