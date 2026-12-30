//! Changes one value in a YAML text and leaves every other line as it is, with its comments.
//!
//! It knows mappings in block style, as people write settings. A value on the way that is written
//! in another style (`projects: {}`) is written anew. The caller parses the result and compares it
//! with what it wanted, so a text that this does not understand is an error and never a wrong file.

use serde_yaml_ng::{Mapping, Value};

struct Line<'a> {
    text: &'a str,
    indent: usize,
    /// Neither blank nor only a comment.
    content: bool,
}

fn lines(text: &str) -> Vec<Line<'_>> {
    text.split_inclusive('\n')
        .map(|text| {
            let bare = text.trim_start_matches(' ');
            Line {
                text,
                indent: text.len() - bare.len(),
                content: !bare.trim().is_empty() && !bare.starts_with('#'),
            }
        })
        .collect()
}

/// The key at the start of a line, and what follows its colon.
fn split_key(line: &str) -> Option<(String, &str)> {
    let line = line.trim();
    if let Some(quote) = line.chars().next().filter(|c| matches!(c, '"' | '\'')) {
        let mut end = None;
        let mut escaped = false;
        for (i, c) in line.char_indices().skip(1) {
            if escaped {
                escaped = false;
            } else if quote == '"' && c == '\\' {
                escaped = true;
            } else if c == quote {
                if quote == '\'' && line[i + 1..].starts_with('\'') {
                    escaped = true; // '' stands for one
                } else {
                    end = Some(i + 1);
                    break;
                }
            }
        }
        let (key, rest) = line.split_at(end?);
        let rest = rest.trim_start().strip_prefix(':')?;
        return Some((serde_yaml_ng::from_str(key).ok()?, rest.trim()));
    }
    let at = line
        .find(": ")
        .or_else(|| line.strip_suffix(':').map(str::len))?;
    Some((line[..at].trim().to_string(), line[at + 1..].trim()))
}

fn is_plain(text: &str) -> bool {
    const RESERVED: [&str; 9] = ["y", "n", "yes", "no", "on", "off", "true", "false", "null"];
    let first = |c: char| c.is_alphabetic() || c == '_' || c == '/';
    text.strip_prefix("~/").unwrap_or(text).starts_with(first)
        && text
            .chars()
            .all(|c| c.is_alphanumeric() || " ~/._-@+".contains(c))
        && !text.ends_with(' ')
        && !RESERVED.contains(&text.to_lowercase().as_str())
}

fn scalar(value: &Value) -> Result<String, String> {
    Ok(match value {
        Value::String(text) if is_plain(text) => text.clone(),
        // JSON is YAML too, and the quotes keep `on` and `1:20` strings.
        other => serde_json::to_string(other).map_err(|e| e.to_string())?,
    })
}

fn emit(key: &str, value: &Value, indent: usize, out: &mut String) -> Result<(), String> {
    let space = " ".repeat(indent);
    let key = scalar(&Value::String(key.into()))?;
    match value {
        Value::Mapping(map) if !map.is_empty() => {
            out.push_str(&format!("{space}{key}:\n"));
            for (name, value) in map {
                let name = name.as_str().ok_or("a key that is no text")?;
                emit(name, value, indent + 2, out)?;
            }
        }
        Value::Sequence(items)
            if !items.is_empty() && !items.iter().any(|i| i.is_mapping() || i.is_sequence()) =>
        {
            out.push_str(&format!("{space}{key}:\n"));
            for item in items {
                out.push_str(&format!("{space}  - {}\n", scalar(item)?));
            }
        }
        other => out.push_str(&format!("{space}{key}: {}\n", scalar(other)?)),
    }
    Ok(())
}

/// The value with `new` at `path`; None removes the key, and mappings that are empty then.
pub fn with(value: Option<&Value>, path: &[&str], new: Option<&Value>) -> Option<Value> {
    let Some((key, rest)) = path.split_first() else {
        return new.cloned();
    };
    let mut map = match value {
        Some(Value::Mapping(map)) => map.clone(),
        _ => Mapping::new(),
    };
    match with(map.get(*key), rest, new) {
        Some(inner) => {
            map.insert(Value::String((*key).into()), inner);
        }
        None => {
            map.shift_remove(*key);
        }
    }
    (!map.is_empty()).then_some(Value::Mapping(map))
}

/// Set the value at `path` in `text`, whose parsed form is `data`. `keep`: how many keys of the
/// path stay, as an empty mapping, if nothing is left in them.
pub fn set(
    text: &str,
    data: &Value,
    path: &[&str],
    new: Option<&Value>,
    keep: usize,
) -> Result<String, String> {
    let all = lines(text);
    let mut range = 0..all.len();
    let mut indent = 0;
    let mut current = Some(data);
    for (depth, key) in path.iter().enumerate() {
        let inner = current.and_then(|v| v.get(*key));
        let entry = find(&all, range.clone(), indent, key);
        let last = depth + 1 == path.len();
        let child = entry.as_ref().and_then(|found| {
            let (_, rest) = split_key(all[found.start].text)?;
            let first = all[found.start + 1..found.end].iter().find(|l| l.content)?;
            let block = rest.is_empty() || rest.starts_with('#');
            (block && first.indent > indent).then_some(first.indent)
        });
        let changed = with(inner, &path[depth + 1..], new);
        // Going on inside keeps the comments there; it needs something that stays.
        if let (false, Some(found), Some(child), Some(_)) = (last, &entry, child, &changed) {
            range = found.start + 1..found.end;
            indent = child;
            current = inner;
            continue;
        }
        let changed = changed.or((depth < keep).then(|| Value::Mapping(Mapping::new())));
        let mut block = String::new();
        if let Some(value) = &changed {
            emit(key, value, indent, &mut block)?;
        }
        let place = entry.unwrap_or_else(|| {
            // Behind the last line that says something, before the comments of what comes next.
            let end = range
                .clone()
                .rev()
                .find(|i| all[*i].content)
                .map_or(range.end, |i| i + 1);
            end..end
        });
        let before: String = all[..place.start].iter().map(|l| l.text).collect();
        let after: String = all[place.end..].iter().map(|l| l.text).collect();
        let gap = if !before.is_empty() && !before.ends_with('\n') && !block.is_empty() {
            "\n"
        } else {
            ""
        };
        return Ok(format!("{before}{gap}{block}{after}"));
    }
    Err("an empty path".into())
}

/// The lines of an entry: its key and everything that belongs to it.
fn find(
    all: &[Line<'_>],
    range: std::ops::Range<usize>,
    indent: usize,
    key: &str,
) -> Option<std::ops::Range<usize>> {
    let is_item = |l: &Line<'_>| l.text.trim_start().starts_with("- ") || l.text.trim() == "-";
    let start = range.clone().find(|i| {
        let line = &all[*i];
        line.content
            && line.indent == indent
            && !is_item(line)
            && split_key(line.text).is_some_and(|(found, _)| found == key)
    })?;
    let mut end = start + 1;
    for (i, line) in all.iter().enumerate().take(range.end).skip(start + 1) {
        // A list may stand as far left as its key. Comments behind the last line of the entry
        // belong to it only if they are indented like it.
        if line.content && line.indent <= indent && !is_item(line) {
            break;
        }
        if line.content || (line.indent > indent && !line.text.trim().is_empty()) {
            end = i + 1;
        }
    }
    Some(start..end)
}
