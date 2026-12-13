//! 從一筆原始記錄取出要搜尋、要顯示的文字，並決定它屬於哪一段（A／B／C）。
//!
//! 與 Python 的 raw_store.texts_of / tier_of / match_form 相同，測試會比對兩邊的結果。

use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};

use regex::Regex;
use serde::Serialize;
use serde_json::{json, Value};

use crate::codex;

const DEDUPE_CHARS: usize = 4000;
const SNIPPET_WIDTH: usize = 80;

/// 搜尋與顯示的先後：A 高價值（提問、回答、思考、摘要）、B 工具呼叫、C 工具輸出與子代理。
pub const TIERS: [&str; 3] = ["A", "B", "C"];

pub fn noise_regex() -> Regex {
    let tags = [
        "system-reminder",
        "ide_opened_file",
        "ide_selection",
        "task-notification",
    ];
    let pattern = tags
        .iter()
        .map(|t| format!(r"<{t}\b[^>]*>(?s:.*?)</{t}>"))
        .collect::<Vec<_>>()
        .join("|");
    Regex::new(&pattern).expect("noise regex")
}

fn clean(noise: &Regex, text: &str) -> String {
    noise.replace_all(text, "").trim().to_string()
}

/// 與 Python `json.dumps(x, ensure_ascii=False, indent=1)` 相同的格式。
pub fn pretty1(value: &Value) -> String {
    let mut out = Vec::new();
    let formatter = serde_json::ser::PrettyFormatter::with_indent(b" ");
    let mut ser = serde_json::Serializer::with_formatter(&mut out, formatter);
    value.serialize(&mut ser).expect("serialize");
    String::from_utf8(out).expect("utf8")
}

fn is_falsy(value: &Value) -> bool {
    match value {
        Value::Null => true,
        Value::Bool(b) => !b,
        Value::Number(n) => n.as_f64() == Some(0.0),
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
    }
}

fn for_each_text(value: Option<&Value>, mut f: impl FnMut(&str)) {
    match value {
        Some(Value::String(s)) => f(s),
        Some(Value::Array(blocks)) => {
            for b in blocks {
                f(b.get("text").and_then(Value::as_str).unwrap_or(""));
            }
        }
        _ => {}
    }
}

/// 一筆原始記錄 -> [(種類, 文字)]；系統附件、注入的說明文字不回傳。與 Python 的 texts_of 相同。
pub fn texts_of(record: &Value, noise: &Regex) -> Vec<(String, String)> {
    let normalized;
    let record = if codex::is_codex(record) {
        normalized = codex::normalize(record);
        &normalized
    } else {
        record
    };
    let mut out = Vec::new();
    let kind = record.get("type").and_then(Value::as_str).unwrap_or("");
    let extra = record.get("attachment");
    let extra_type = extra.and_then(|a| a.get("type")).and_then(Value::as_str);
    if extra_type == Some("queued_command") {
        let origin = extra
            .and_then(|a| a.get("origin"))
            .and_then(|o| o.get("kind"))
            .and_then(Value::as_str);
        if origin == Some("human") {
            for_each_text(extra.and_then(|a| a.get("prompt")), |t| {
                out.push(("我（中途插話）".to_string(), clean(noise, t)));
            });
            out.retain(|(_, t)| !t.is_empty());
            return out;
        }
    }
    let is_meta = record.get("isMeta").and_then(Value::as_bool).unwrap_or(false);
    if !(kind == "user" || kind == "assistant") || is_meta {
        return out;
    }
    let summary = record.get("isCompactSummary").and_then(Value::as_bool).unwrap_or(false);
    let speaker = match (kind, summary) {
        ("user", true) => "摘要",
        ("user", false) => "我",
        _ => "AI",
    };
    let content = record.get("message").and_then(|m| m.get("content"));
    match content {
        Some(Value::String(s)) => out.push((speaker.to_string(), clean(noise, s))),
        Some(Value::Array(blocks)) => {
            for block in blocks {
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let t = block.get("text").and_then(Value::as_str).unwrap_or("");
                        out.push((speaker.to_string(), clean(noise, t)));
                    }
                    Some("tool_use") => {
                        let name = block.get("name").and_then(Value::as_str).unwrap_or("None");
                        // 與 Python 的 `block.get("input") or {}` 相同：空值都當成 {}
                        let input = block.get("input").filter(|v| !is_falsy(v)).cloned();
                        out.push((format!("⚙ {name}"), pretty1(&input.unwrap_or_else(|| json!({})))));
                    }
                    Some("tool_result") => {
                        let text = match block.get("content") {
                            Some(Value::String(s)) => s.clone(),
                            Some(Value::Array(parts)) => parts
                                .iter()
                                .map(|p| p.get("text").and_then(Value::as_str).unwrap_or(""))
                                .collect::<Vec<_>>()
                                .join("\n"),
                            _ => String::new(),
                        };
                        out.push(("輸出".to_string(), clean(noise, &text)));
                    }
                    Some("thinking") => {
                        let t = block.get("thinking").and_then(Value::as_str).unwrap_or("");
                        if !t.is_empty() {
                            out.push(("思考".to_string(), t.trim().to_string()));
                        }
                    }
                    _ => {}
                }
            }
        }
        _ => {}
    }
    out.retain(|(_, t)| !t.is_empty());
    out
}

/// 子代理對話整段算 C；否則依種類：工具呼叫 B、工具輸出 C、其餘 A。
pub fn tier_of(kind: &str, rel: &str) -> usize {
    if rel.contains("/subagents/") || kind == "輸出" {
        2
    } else if kind.starts_with("⚙ ") {
        1
    } else {
        0
    }
}

fn values_of(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::Object(map) => map.values().for_each(|v| values_of(v, out)),
        Value::Array(items) => items.iter().for_each(|v| values_of(v, out)),
        Value::String(s) => out.push(s.clone()),
        other => out.push(other.to_string()),
    }
}

/// 比對用的文字：工具呼叫只比對參數值（避免 `"timeout": 120000` 這類參數名稱的假命中）。
pub fn match_form(kind: &str, text: &str) -> String {
    if kind.starts_with("⚙ ") {
        if let Ok(value) = serde_json::from_str::<Value>(text) {
            let mut parts = Vec::new();
            values_of(&value, &mut parts);
            return parts.join(" ");
        }
    }
    text.to_string()
}

/// 命中處前後的文字，空白壓成一個空格。與 Python 的 snippet 相同（以字元計）。
pub fn snippet(text: &str, needle: &str) -> String {
    let lowered = text.to_lowercase();
    let chars: Vec<char> = text.chars().collect();
    let (start, end) = match lowered.find(needle) {
        Some(byte_at) => {
            let at = lowered[..byte_at].chars().count();
            let len = needle.chars().count();
            (at.saturating_sub(SNIPPET_WIDTH), at + len + SNIPPET_WIDTH * 2)
        }
        None => (0, SNIPPET_WIDTH * 3),
    };
    let piece: String = chars[start.min(chars.len())..end.min(chars.len())].iter().collect();
    piece.split_whitespace().collect::<Vec<_>>().join(" ")
}

pub fn dedupe_key(text: &str) -> u64 {
    let head: String = text.chars().take(DEDUPE_CHARS).collect();
    let mut hasher = DefaultHasher::new();
    head.hash(&mut hasher);
    hasher.finish()
}

/// 用來篩選原始 jsonl 的字串：查詢裡不含跳脫字元的最長一段（工具參數可能跳脫兩次），解析後再比對完整的查詢。
/// 整個查詢都是這類字元時，用跳脫後的樣子。與 Python 的 raw_form 相同。
pub fn raw_form(needle: &str) -> String {
    let mut plain = "";
    for part in needle.split(|c: char| c == '"' || c == '\\' || c.is_ascii_control()) {
        if part.chars().count() > plain.chars().count() {
            plain = part;
        }
    }
    if !plain.is_empty() {
        return plain.to_string();
    }
    let quoted = serde_json::to_string(needle).unwrap_or_default();
    quoted[1..quoted.len() - 1].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_noise_and_attachments() {
        let noise = noise_regex();
        let rec: Value = serde_json::from_str(
            r#"{"type":"user","message":{"content":"<system-reminder>x ragflow</system-reminder>真正的問題"}}"#,
        )
        .unwrap();
        assert_eq!(
            texts_of(&rec, &noise),
            vec![("我".to_string(), "真正的問題".to_string())]
        );
        let att: Value =
            serde_json::from_str(r#"{"type":"attachment","attachment":{"type":"nested_memory"}}"#).unwrap();
        assert!(texts_of(&att, &noise).is_empty());
        let summary: Value =
            serde_json::from_str(r#"{"type":"user","isCompactSummary":true,"message":{"content":"摘要內容"}}"#)
                .unwrap();
        assert_eq!(texts_of(&summary, &noise)[0].0, "摘要");
    }

    #[test]
    fn tool_calls_match_values_only() {
        let text = pretty1(&json!({"command": "ls", "timeout": 120000}));
        assert_eq!(text, "{\n \"command\": \"ls\",\n \"timeout\": 120000\n}");
        let form = match_form("⚙ Bash", &text);
        assert_eq!(form, "ls 120000");
        assert!(!form.contains("timeout"));
        assert_eq!(match_form("輸出", "timeout"), "timeout");
    }

    #[test]
    fn tiers_follow_kind_and_subagents() {
        assert_eq!(tier_of("我", "p/a.jsonl"), 0);
        assert_eq!(tier_of("摘要", "p/a.jsonl"), 0);
        assert_eq!(tier_of("⚙ Bash", "p/a.jsonl"), 1);
        assert_eq!(tier_of("輸出", "p/a.jsonl"), 2);
        assert_eq!(tier_of("AI", "p/a/subagents/agent-1.jsonl"), 2);
    }

    #[test]
    fn escapes_query_like_json() {
        assert_eq!(raw_form("\"error\" x"), "error");
        assert_eq!(raw_form("\""), "\\\"");
        assert_eq!(raw_form("c:\\users"), "users");
        assert_eq!(raw_form("記憶體"), "記憶體");
    }

    #[test]
    fn snippet_matches_python_shape() {
        let text = format!("{}關鍵字{}", "前".repeat(100), "後".repeat(300));
        assert_eq!(snippet(&text, "關鍵字").chars().count(), 80 + 3 + 160);
    }
}
