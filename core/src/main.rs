//! recall-core：深度搜尋與搜尋文字庫的核心，由 Python 以子行程呼叫（stdin 一個 JSON 請求）。
//!
//! - `recall-core deep`：分段（A 提問與回答 → B 工具呼叫 → C 工具輸出與子代理）的深度搜尋，
//!   每段、每個月份輸出一行 JSON。有文字庫的對話讀文字庫，其餘掃描原始紀錄。見 search.rs。
//! - `recall-core text`：建立文字庫。`{"level": 19, "workers": 3, "jobs": [{"rel","kind","path","out"}]}`，
//!   每完成一段對話輸出一行 JSON。同一個封存檔的對話合併成一個工作，只讀一次。
//! - `recall-core window`：原始內容頁。`{"path", "line", "before", "after"}`，從文字庫讀出附近的記錄。
//! - `recall-core version`

mod codex;
mod extract;
mod scan;
mod search;
mod store;

use std::collections::HashMap;
use std::fs::File;
use std::io::{self, BufReader, Read, Write};
use std::path::Path;
use std::sync::Mutex;
use std::time::Instant;

use flate2::read::MultiGzDecoder;
use liblzma::read::XzDecoder;
use serde_json::{json, Value};

use crate::extract::noise_regex;

/// musl 內建的配置器在多執行緒下會互相等鎖，執行緒越多越慢；換掉後同一個查詢快 2–5 倍。
#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

struct BuildJob {
    rel: String,
    kind: String,
    path: String,
    out: String,
}

fn build_text(text: &str) -> Result<(), String> {
    let request: Value = serde_json::from_str(text).map_err(|e| format!("bad request: {e}"))?;
    let level = request.get("level").and_then(Value::as_i64).unwrap_or(19) as i32;
    let workers = request.get("workers").and_then(Value::as_u64).unwrap_or(3).max(1) as usize;
    let mut singles = Vec::new();
    let mut archives: HashMap<String, Vec<BuildJob>> = HashMap::new();
    for job in request.get("jobs").and_then(Value::as_array).ok_or("missing jobs")? {
        let get = |k: &str| job.get(k).and_then(Value::as_str).unwrap_or("").to_string();
        let item = BuildJob {
            rel: get("rel"),
            kind: get("kind"),
            path: get("path"),
            out: get("out"),
        };
        if item.kind == "archive" {
            archives.entry(item.path.clone()).or_default().push(item);
        } else {
            singles.push(vec![item]);
        }
    }
    let mut groups: Vec<Vec<BuildJob>> = archives.into_values().collect();
    groups.sort_by(|a, b| a[0].path.cmp(&b[0].path));
    groups.extend(singles);
    let noise = noise_regex();
    let stdout = Mutex::new(io::stdout());
    let report = |job: &BuildJob, started: Instant, result: io::Result<store::Footer>| {
        let line = match result {
            Ok(f) => json!({"rel": job.rel, "out": job.out, "ok": true, "lines": f.lines, "records": f.records,
                            "source_size": f.source_size, "seconds": started.elapsed().as_secs_f64()}),
            Err(e) => json!({"rel": job.rel, "out": job.out, "ok": false, "error": e.to_string()}),
        };
        let mut out = stdout.lock().unwrap();
        let _ = writeln!(out, "{line}");
        let _ = out.flush();
    };
    let next = std::sync::atomic::AtomicUsize::new(0);
    std::thread::scope(|scope| {
        for _ in 0..workers.min(groups.len()).max(1) {
            scope.spawn(|| loop {
                let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                let Some(group) = groups.get(i) else {
                    return;
                };
                if group[0].kind == "archive" {
                    build_archive(group, level, &noise, &report);
                } else {
                    let job = &group[0];
                    let started = Instant::now();
                    let result = File::open(&job.path).and_then(|file| {
                        let out = Path::new(&job.out);
                        if job.kind == "hot" {
                            let reader = BufReader::new(MultiGzDecoder::new(file));
                            store::build(reader, &job.rel, out, level, &noise)
                        } else {
                            store::build(BufReader::with_capacity(1 << 20, file), &job.rel, out, level, &noise)
                        }
                    });
                    report(job, started, result);
                }
            });
        }
    });
    Ok(())
}

fn build_archive(
    group: &[BuildJob],
    level: i32,
    noise: &regex::Regex,
    report: &(impl Fn(&BuildJob, Instant, io::Result<store::Footer>) + Sync),
) {
    let wanted: HashMap<&str, &BuildJob> = group.iter().map(|j| (j.rel.as_str(), j)).collect();
    let mut done = std::collections::HashSet::new();
    let result = (|| -> io::Result<()> {
        let file = BufReader::with_capacity(1 << 20, File::open(&group[0].path)?);
        let mut archive = tar::Archive::new(XzDecoder::new(file));
        for entry in archive.entries()? {
            let entry = entry?;
            let name = entry.path()?.to_string_lossy().into_owned();
            let Some(job) = wanted.get(name.as_str()) else {
                continue;
            };
            let started = Instant::now();
            let result = store::build(BufReader::new(entry), &job.rel, Path::new(&job.out), level, noise);
            done.insert(job.rel.as_str());
            report(job, started, result);
        }
        Ok(())
    })();
    for job in group.iter().filter(|j| !done.contains(j.rel.as_str())) {
        let error = match &result {
            Err(e) => io::Error::new(e.kind(), e.to_string()),
            Ok(()) => io::Error::new(io::ErrorKind::NotFound, "not in archive"),
        };
        report(job, Instant::now(), Err(error));
    }
}

fn window(text: &str) -> Result<(), String> {
    let request: Value = serde_json::from_str(text).map_err(|e| format!("bad request: {e}"))?;
    let path = request.get("path").and_then(Value::as_str).ok_or("missing path")?;
    let num = |k: &str, d: u64| request.get(k).and_then(Value::as_u64).unwrap_or(d);
    let result = store::window(path, num("line", 1).max(1), num("before", 20), num("after", 60))
        .map_err(|e| format!("{path}: {e}"))?;
    println!("{result}");
    Ok(())
}

fn main() {
    let command = std::env::args().nth(1).unwrap_or_default();
    let run: fn(&str) -> Result<(), String> = match command.as_str() {
        "deep" => search::deep,
        "text" => build_text,
        "window" => window,
        "version" => {
            println!("recall-core {}", env!("CARGO_PKG_VERSION"));
            return;
        }
        _ => {
            eprintln!("usage: recall-core deep|text|window < request.json | recall-core version");
            std::process::exit(2);
        }
    };
    let mut input = String::new();
    if let Err(e) = io::stdin().read_to_string(&mut input) {
        eprintln!("read stdin: {e}");
        std::process::exit(2);
    }
    if let Err(e) = run(&input) {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
