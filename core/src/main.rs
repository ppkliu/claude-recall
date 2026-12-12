//! recall-core：原始紀錄深度搜尋的核心，由 Python 網頁服務以子行程呼叫。
//!
//! 用法：`recall-core deep < request.json`
//! - 輸入（stdin，一個 JSON）：
//!   `{"query": "...", "limit": 100, "workers": 3,
//!     "months": [{"month": "2026-12", "targets": [{"rel": "...", "kind": "source|hot|archive", "path": "..."}]}]}`
//!   months 依「最近的月份先」排列，就是處理順序。
//! - 輸出（stdout）：每完成一個月份輸出一行 JSON，欄位與 Python 版 raw_store.deep_search 相同；
//!   時間戳記維持原始 ISO 字串，由 Python 轉成本地時間。
//!
//! 行為刻意與 Python 版一致（測試會比對兩者結果）：
//! 以 4MB 區塊找關鍵字（ASCII 不分大小寫），只解析命中的行；排除系統附件與注入的說明文字；
//! 以文字前 4000 字去重。多個月份用執行緒平行處理，沒有 GIL。

use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet, VecDeque};
use std::fs::File;
use std::hash::{Hash, Hasher};
use std::io::{self, BufReader, Read, Write};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Instant;

use flate2::read::MultiGzDecoder;
use liblzma::read::XzDecoder;
use memchr::memmem;
use regex::Regex;
use serde_json::{json, Value};

const CHUNK: usize = 4 << 20;
const MB: f64 = 1_048_576.0;
const DEDUPE_CHARS: usize = 4000;
const SNIPPET_WIDTH: usize = 80;

struct Target {
    rel: String,
    kind: String,
    path: String,
}

struct Job {
    month: String,
    targets: Vec<Target>,
}

struct Search {
    needle: String,
    finder: memmem::Finder<'static>,
    noise: Regex,
    limit: usize,
}

#[derive(Default)]
struct MonthState {
    hits: Vec<Value>,
    seen: HashSet<u64>,
    raw_lines: u64,
    bytes: u64,
}

/// 盡量讀滿緩衝區；回傳 0 代表檔案結束。
fn read_full<R: Read>(reader: &mut R, buf: &mut [u8]) -> io::Result<usize> {
    let mut filled = 0;
    while filled < buf.len() {
        match reader.read(&mut buf[filled..]) {
            Ok(0) => break,
            Ok(n) => filled += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(filled)
}

/// 以區塊搜尋，對每一行命中的行呼叫 on_hit(行號, 該行)。與 Python 的 matching_lines 相同。
fn scan_lines<R: Read>(
    mut reader: R,
    finder: &memmem::Finder,
    bytes: &mut u64,
    mut on_hit: impl FnMut(u64, &[u8]),
) -> io::Result<()> {
    let mut buf = vec![0u8; CHUNK];
    let mut carry: Vec<u8> = Vec::new();
    let mut base: u64 = 0;
    loop {
        let n = read_full(&mut reader, &mut buf)?;
        *bytes += n as u64;
        let eof = n == 0;
        let mut data = std::mem::take(&mut carry);
        data.extend_from_slice(&buf[..n]);
        let cut = if eof {
            if data.is_empty() {
                return Ok(());
            }
            if data.last() != Some(&b'\n') {
                data.push(b'\n');
            }
            data.len()
        } else {
            match memchr::memrchr(b'\n', &data) {
                Some(i) => i + 1,
                None => {
                    carry = data;
                    continue;
                }
            }
        };
        let (block, rest) = data.split_at(cut);
        let low = block.to_ascii_lowercase();
        let (mut pos, mut counted, mut lines) = (0usize, 0usize, 0u64);
        while let Some(offset) = finder.find(&low[pos..]) {
            let hit = pos + offset;
            let start = memchr::memrchr(b'\n', &low[..hit]).map_or(0, |i| i + 1);
            let end = hit + memchr::memchr(b'\n', &low[hit..]).unwrap_or(low.len() - hit - 1);
            lines += memchr::memchr_iter(b'\n', &block[counted..start]).count() as u64;
            counted = start;
            on_hit(base + lines + 1, &block[start..=end]);
            pos = end + 1;
        }
        base += lines + memchr::memchr_iter(b'\n', &block[counted..]).count() as u64;
        carry = rest.to_vec();
        if eof {
            return Ok(());
        }
    }
}

fn clean(noise: &Regex, text: &str) -> String {
    noise.replace_all(text, "").trim().to_string()
}

/// 一筆原始記錄 -> [(種類, 文字)]；系統附件、注入的說明文字不回傳。與 Python 的 texts_of 相同。
fn texts_of(record: &Value, noise: &Regex) -> Vec<(String, String)> {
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
    let speaker = if kind == "user" { "我" } else { "AI" };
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
                        let name = block.get("name").and_then(Value::as_str).unwrap_or("");
                        let input = block.get("input").cloned().unwrap_or_else(|| json!({}));
                        let args = serde_json::to_string_pretty(&input).unwrap_or_default();
                        out.push((format!("⚙ {name}"), args));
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

/// 命中處前後的文字，空白壓成一個空格。與 Python 的 snippet 相同（以字元計）。
fn snippet(text: &str, needle: &str) -> String {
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

fn dedupe_key(text: &str) -> u64 {
    let head: String = text.chars().take(DEDUPE_CHARS).collect();
    let mut hasher = DefaultHasher::new();
    head.hash(&mut hasher);
    hasher.finish()
}

fn handle_line(search: &Search, state: &mut MonthState, rel: &str, number: u64, raw: &[u8]) {
    state.raw_lines += 1;
    let Ok(record) = serde_json::from_slice::<Value>(raw) else {
        return;
    };
    for (kind, text) in texts_of(&record, &search.noise) {
        if !text.to_lowercase().contains(&search.needle) {
            continue;
        }
        if !state.seen.insert(dedupe_key(&text)) {
            continue;
        }
        if state.hits.len() < search.limit {
            state.hits.push(json!({
                "rel": rel,
                "line": number,
                "ts": record.get("timestamp").and_then(Value::as_str).unwrap_or(""),
                "kind": kind,
                "snippet": snippet(&text, &search.needle),
            }));
        }
    }
}

fn scan_target(search: &Search, state: &mut MonthState, target: &Target) -> io::Result<()> {
    let file = BufReader::with_capacity(1 << 20, File::open(&target.path)?);
    let mut bytes = 0;
    let result = match target.kind.as_str() {
        "hot" => scan_lines(MultiGzDecoder::new(file), &search.finder, &mut bytes, |n, l| {
            handle_line(search, state, &target.rel, n, l)
        }),
        _ => scan_lines(file, &search.finder, &mut bytes, |n, l| {
            handle_line(search, state, &target.rel, n, l)
        }),
    };
    state.bytes += bytes;
    result
}

/// 同一個月份的封存檔只讀一次，依序取出需要的成員。
fn scan_archive(search: &Search, state: &mut MonthState, path: &str, wanted: &HashSet<String>) -> io::Result<()> {
    let file = BufReader::with_capacity(1 << 20, File::open(path)?);
    let mut archive = tar::Archive::new(XzDecoder::new(file));
    for entry in archive.entries()? {
        let entry = entry?;
        let name = entry.path()?.to_string_lossy().into_owned();
        if !wanted.contains(&name) {
            continue;
        }
        let mut bytes = 0;
        scan_lines(entry, &search.finder, &mut bytes, |n, l| {
            handle_line(search, state, &name, n, l)
        })?;
        state.bytes += bytes;
    }
    Ok(())
}

fn run_month(search: &Search, job: &Job) -> Value {
    let started = Instant::now();
    let mut state = MonthState::default();
    let mut errors = Vec::new();
    let mut archives: HashMap<&str, HashSet<String>> = HashMap::new();
    for target in &job.targets {
        if target.kind == "archive" {
            archives
                .entry(target.path.as_str())
                .or_default()
                .insert(target.rel.clone());
        } else if let Err(e) = scan_target(search, &mut state, target) {
            errors.push(format!("{}: {e}", target.rel));
        }
    }
    let mut paths: Vec<_> = archives.keys().copied().collect();
    paths.sort();
    for path in paths {
        if let Err(e) = scan_archive(search, &mut state, path, &archives[path]) {
            errors.push(format!("{path}: {e}"));
        }
    }
    let unique = state.seen.len();
    json!({
        "month": job.month,
        "hits": state.hits,
        "unique": unique,
        "raw_lines": state.raw_lines,
        "sessions": job.targets.len(),
        "scanned_mb": (state.bytes as f64 / MB * 10.0).round() / 10.0,
        "seconds": (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
        "truncated": unique > search.limit,
        "errors": errors,
        "engine": "rust",
    })
}

fn noise_regex() -> Regex {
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

/// 查詢在原始 jsonl 裡的樣子：`"`、`\\`、換行等字元在 JSON 裡會被跳脫，要用跳脫後的字串比對原始位元組。
/// 與 Python 的 raw_form 相同。
fn raw_form(needle: &str) -> String {
    let quoted = serde_json::to_string(needle).unwrap_or_default();
    quoted[1..quoted.len() - 1].to_string()
}

fn parse_request(text: &str) -> Result<(Search, Vec<Job>, usize), String> {
    let request: Value = serde_json::from_str(text).map_err(|e| format!("bad request: {e}"))?;
    let query = request.get("query").and_then(Value::as_str).ok_or("missing query")?;
    if query.is_empty() {
        return Err("empty query".into());
    }
    let needle = query.to_lowercase();
    let finder = memmem::Finder::new(raw_form(&needle).as_bytes()).into_owned();
    let limit = request.get("limit").and_then(Value::as_u64).unwrap_or(100) as usize;
    let workers = request.get("workers").and_then(Value::as_u64).unwrap_or(3).max(1) as usize;
    let mut jobs = Vec::new();
    for month in request
        .get("months")
        .and_then(Value::as_array)
        .ok_or("missing months")?
    {
        let targets = month
            .get("targets")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .map(|t| Target {
                        rel: t.get("rel").and_then(Value::as_str).unwrap_or("").to_string(),
                        kind: t.get("kind").and_then(Value::as_str).unwrap_or("").to_string(),
                        path: t.get("path").and_then(Value::as_str).unwrap_or("").to_string(),
                    })
                    .collect()
            })
            .unwrap_or_default();
        jobs.push(Job {
            month: month.get("month").and_then(Value::as_str).unwrap_or("").to_string(),
            targets,
        });
    }
    let search = Search {
        needle,
        finder,
        noise: noise_regex(),
        limit,
    };
    Ok((search, jobs, workers))
}

fn deep(text: &str) -> Result<(), String> {
    let (search, jobs, workers) = parse_request(text)?;
    let search = Arc::new(search);
    let queue = Arc::new(Mutex::new(jobs.into_iter().collect::<VecDeque<_>>()));
    let stdout = Arc::new(Mutex::new(io::stdout()));
    let count = workers.min(queue.lock().unwrap().len()).max(1);
    let handles: Vec<_> = (0..count)
        .map(|_| {
            let (search, queue, stdout) = (Arc::clone(&search), Arc::clone(&queue), Arc::clone(&stdout));
            thread::spawn(move || loop {
                let Some(job) = queue.lock().unwrap().pop_front() else {
                    return;
                };
                let result = run_month(&search, &job);
                let mut out = stdout.lock().unwrap();
                let _ = writeln!(out, "{result}");
                let _ = out.flush();
            })
        })
        .collect();
    for handle in handles {
        handle.join().map_err(|_| "worker panicked".to_string())?;
    }
    Ok(())
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        Some("deep") => {
            let mut input = String::new();
            if let Err(e) = io::stdin().read_to_string(&mut input) {
                eprintln!("read stdin: {e}");
                std::process::exit(2);
            }
            if let Err(e) = deep(&input) {
                eprintln!("{e}");
                std::process::exit(1);
            }
        }
        Some("version") => println!("recall-core {}", env!("CARGO_PKG_VERSION")),
        _ => {
            eprintln!("usage: recall-core deep < request.json | recall-core version");
            std::process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lines(data: &[u8], needle: &str, chunk_hint: usize) -> Vec<(u64, Vec<u8>)> {
        // 用很小的讀取單位模擬區塊邊界：每次 read 只給 chunk_hint 個位元組
        struct Slow<'a>(&'a [u8], usize);
        impl Read for Slow<'_> {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                let n = self.1.min(buf.len()).min(self.0.len());
                buf[..n].copy_from_slice(&self.0[..n]);
                self.0 = &self.0[n..];
                Ok(n)
            }
        }
        let finder = memmem::Finder::new(needle.as_bytes()).into_owned();
        let mut out = Vec::new();
        let mut bytes = 0;
        scan_lines(Slow(data, chunk_hint), &finder, &mut bytes, |n, l| {
            out.push((n, l.to_vec()))
        })
        .unwrap();
        out
    }

    #[test]
    fn finds_lines_and_numbers() {
        let data = b"aa\nxxRAGflow\nbb\nragflowragflow\nccc\nragflow";
        let got = lines(data, "ragflow", 3);
        assert_eq!(
            got,
            vec![
                (2, b"xxRAGflow\n".to_vec()),
                (4, b"ragflowragflow\n".to_vec()),
                (6, b"ragflow\n".to_vec())
            ]
        );
    }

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
    }

    #[test]
    fn escapes_query_like_json() {
        assert_eq!(raw_form("\"error\""), "\\\"error\\\"");
        assert_eq!(raw_form("c:\\users"), "c:\\\\users");
        assert_eq!(raw_form("記憶體"), "記憶體");
        let line = serde_json::to_string(&json!({"t": "出現 \"error\" 於 C:\\Users"}))
            .unwrap()
            .to_lowercase();
        for q in ["\"error\"", "c:\\users"] {
            assert!(line.contains(&raw_form(q)), "{q}");
        }
    }

    #[test]
    fn snippet_matches_python_shape() {
        let text = format!("{}關鍵字{}", "前".repeat(100), "後".repeat(300));
        let s = snippet(&text, "關鍵字");
        assert_eq!(s.chars().count(), 80 + 3 + 160);
    }
}
