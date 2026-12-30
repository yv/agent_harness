//! `scope HOME FILE`: print what the settings window reads from a file, as JSON.
//! `scope HOME FILE PROJECT_JSON`: save a project first.

use scope_file::{Places, ScopeFile};

fn main() -> Result<(), String> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [home, file, rest @ ..] = args.as_slice() else {
        return Err("usage: scope HOME FILE [PROJECT_JSON]".into());
    };
    let store = ScopeFile::new(Places {
        home: home.into(),
        scope_file: file.into(),
    });
    if let [project] = rest {
        let project = serde_json::from_str(project).map_err(|e| e.to_string())?;
        store.save(&project, &store.overview()?.version)?;
    }
    println!(
        "{}",
        serde_json::to_string(&store.overview()?).map_err(|e| e.to_string())?
    );
    Ok(())
}
