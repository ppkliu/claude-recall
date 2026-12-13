//! Codex CLI 的記錄轉成既有格式。與 Python 的 codex.normalize 相同，測試會比對兩邊的結果。

use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Map, Value};

/// 自動放進提問的內容，不是使用者寫的。
const INJECTED: [&str; 10] = [
    "<environment_context>",
    "# AGENTS.md instructions",
    "<recommended_plugins>",
    "<turn_aborted>",
    "<permissions instructions>",
    "<user_instructions>",
    "<subagent_notification>",
    "<skill>",
    "<image name=",
    "</image>",
];
const WRAPPED: [&str; 3] = [
    "# Context from my IDE setup:",
    "# Files mentioned by the user:",
    "# Files pasted by the user:",
];
const ENCRYPTED: &str = "gAAAAA";

fn text_of<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}

pub fn is_codex(record: &Value) -> bool {
    matches!(text_of(record, "type"), "response_item" | "compacted")
}

fn prompt_text(text: &str) -> &str {
    static REQUEST: OnceLock<Regex> = OnceLock::new();
    let head = text.trim_start();
    if INJECTED.iter().any(|p| head.starts_with(p)) {
        return "";
    }
    if WRAPPED.iter().any(|p| head.starts_with(p)) {
        let request = REQUEST
            .get_or_init(|| Regex::new(r"(?m)^## My request(?: for Codex)?:[ \t]*\r?\n?").expect("request regex"));
        if let Some(found) = request.find(head) {
            let rest = head[found.end()..].trim();
            return if rest.is_empty() { text } else { rest };
        }
    }
    text
}

fn arguments(value: Option<&Value>) -> Value {
    let mut map = match value {
        Some(Value::Object(map)) => map.clone(),
        Some(Value::String(s)) => match serde_json::from_str(s) {
            Ok(Value::Object(map)) => map,
            _ => Map::from_iter([("input".to_string(), json!(s))]),
        },
        _ => Map::new(),
    };
    for item in map.values_mut() {
        if item.as_str().is_some_and(|s| s.starts_with(ENCRYPTED)) {
            *item = json!("（加密內容）");
        }
    }
    Value::Object(map)
}

fn parts(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(|b| b.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}

/// 不需要的種類回傳 Null（取不出任何文字）。時間留在原本的記錄，由呼叫端讀取。
pub fn normalize(record: &Value) -> Value {
    let Some(payload) = record.get("payload").filter(|p| p.is_object()) else {
        return Value::Null;
    };
    if text_of(record, "type") == "compacted" {
        return json!({"type": "user", "isCompactSummary": true, "message": {"content": text_of(payload, "message")}});
    }
    let role = text_of(payload, "role");
    match text_of(payload, "type") {
        "message" if role == "user" || role == "assistant" => {
            let mut blocks = Vec::new();
            for part in payload.get("content").and_then(Value::as_array).into_iter().flatten() {
                if let Some(text) = part.get("text").and_then(Value::as_str) {
                    let text = if role == "user" { prompt_text(text) } else { text };
                    blocks.push(json!({"type": "text", "text": text}));
                }
            }
            json!({"type": role, "message": {"content": blocks}})
        }
        kind @ ("function_call" | "custom_tool_call" | "web_search_call" | "tool_search_call") => {
            let value = ["arguments", "input", "action"]
                .iter()
                .find_map(|k| payload.get(*k).filter(|v| !v.is_null()));
            let name = match text_of(payload, "name") {
                "" => kind.trim_end_matches("_call"),
                name => name,
            };
            let block = json!({"type": "tool_use", "name": name, "input": arguments(value)});
            json!({"type": "assistant", "message": {"content": [block]}})
        }
        kind @ ("function_call_output" | "custom_tool_call_output" | "agent_message") => {
            let key = if kind == "agent_message" { "content" } else { "output" };
            let block = json!({"type": "tool_result", "content": parts(payload.get(key))});
            json!({"type": "user", "message": {"content": [block]}})
        }
        _ => Value::Null,
    }
}
