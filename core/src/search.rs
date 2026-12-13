//! 分段的深度搜尋：依 A → B → C 的順序，每段把所有月份的工作平行處理，完成一段就輸出。
//!
//! 輸入（stdin）：
//!   `{"query", "limit", "workers", "skip_kinds": [...],
//!     "months": [{"month", "targets": [{"rel", "kind", "path", "text"?}]}]}`
//!   有 `text`（文字庫路徑）的對話讀文字庫，其餘掃描原始紀錄。months 依「最近的月份先」。
//! 輸出（stdout）：每段、每個月份一行 JSON：
//!   `{"tier", "month", "hits": [{"rel","line","ts","kind","snippet"}], "unique", ...}`
//!
//! 結果與 Python 版（raw_store.merge_tier）完全相同，測試會比對：
//! - 同一個月份內以文字前 4000 字去重，A 段優先，同段內依 (對話, 行號, 序號) 的順序保留第一筆
//! - skip_kinds（索引已列出的種類）在去重之後才排除
//! - 命中依時間由新到舊排列，只保留前 limit 筆

use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{self, BufReader, Write};
use std::os::unix::fs::MetadataExt;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::Instant;

use flate2::read::MultiGzDecoder;
use liblzma::read::XzDecoder;
use memchr::memmem;
use regex::Regex;
use serde_json::{json, Value};

use crate::extract::{dedupe_key, match_form, noise_regex, raw_form, snippet, texts_of, tier_of, TIERS};
use crate::scan::{scan_block, scan_lines};
use crate::store::{parse_record, read_footer, read_frame, Footer, Frame};

const MB: f64 = 1_048_576.0;

struct Target {
    month: usize,
    rel: String,
    kind: String,
    path: String,
    text: Option<String>,
}

#[derive(Clone)]
struct Cand {
    tier: usize,
    rel: String,
    line: u64,
    seq: u64,
    ts: String,
    kind: String,
    snippet: String,
    key: u64,
}

#[derive(Default)]
struct Found {
    cands: Vec<Cand>,
    raw_lines: u64,
    bytes: u64,
    errors: Vec<String>,
}

struct Search {
    needle: String,
    finder: memmem::Finder<'static>,
    noise: Regex,
}

impl Search {
    /// 比對一筆文字，命中時回傳候選結果。
    fn check(&self, rel: &str, line: u64, seq: u64, ts: &str, kind: &str, text: &str) -> Option<Cand> {
        let form = match_form(kind, text);
        if !form.to_lowercase().contains(&self.needle) {
            return None;
        }
        Some(Cand {
            tier: tier_of(kind, rel),
            rel: rel.to_string(),
            line,
            seq,
            ts: ts.to_string(),
            kind: kind.to_string(),
            snippet: snippet(&form, &self.needle),
            key: dedupe_key(text),
        })
    }

    /// 原始紀錄的一行（已通過位元組比對）。
    fn raw_line(&self, rel: &str, number: u64, raw: &[u8], found: &mut Found) {
        found.raw_lines += 1;
        let Ok(record) = serde_json::from_slice::<Value>(raw) else {
            return;
        };
        let ts = record.get("timestamp").and_then(Value::as_str).unwrap_or("");
        for (seq, (kind, text)) in texts_of(&record, &self.noise).into_iter().enumerate() {
            if let Some(c) = self.check(rel, number, seq as u64, ts, &kind, &text) {
                found.cands.push(c);
            }
        }
    }
}

/// 平行執行，結果依輸入順序排列。
fn run_pool<T: Sync, R: Send>(items: &[T], workers: usize, f: impl Fn(&T) -> R + Sync) -> Vec<R> {
    let next = AtomicUsize::new(0);
    let results: Mutex<Vec<Option<R>>> = Mutex::new((0..items.len()).map(|_| None).collect());
    thread::scope(|scope| {
        for _ in 0..workers.clamp(1, items.len().max(1)) {
            scope.spawn(|| loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                let Some(item) = items.get(i) else {
                    return;
                };
                let r = f(item);
                results.lock().unwrap()[i] = Some(r);
            });
        }
    });
    results.into_inner().unwrap().into_iter().map(|r| r.unwrap()).collect()
}

/// 沒有文字庫（或比原始檔舊）的對話：掃描原始紀錄，一次得到三段的候選結果。
enum RawJob<'a> {
    File(&'a Target),
    Archive(usize, &'a str, HashSet<&'a str>),
}

fn run_raw(search: &Search, job: &RawJob) -> (usize, Found) {
    let mut found = Found::default();
    match job {
        RawJob::File(t) => {
            let result = File::open(&t.path).and_then(|file| {
                let file = BufReader::with_capacity(1 << 20, file);
                let mut bytes = 0;
                let r = if t.kind == "hot" {
                    scan_lines(MultiGzDecoder::new(file), &search.finder, &mut bytes, |n, l| {
                        search.raw_line(&t.rel, n, l, &mut found)
                    })
                } else {
                    scan_lines(file, &search.finder, &mut bytes, |n, l| {
                        search.raw_line(&t.rel, n, l, &mut found)
                    })
                };
                found.bytes += bytes;
                r
            });
            if let Err(e) = result {
                found.errors.push(format!("{}: {e}", t.rel));
            }
            (t.month, found)
        }
        RawJob::Archive(month, path, wanted) => {
            let result = (|| -> io::Result<()> {
                let file = BufReader::with_capacity(1 << 20, File::open(path)?);
                let mut archive = tar::Archive::new(XzDecoder::new(file));
                for entry in archive.entries()? {
                    let entry = entry?;
                    let name = entry.path()?.to_string_lossy().into_owned();
                    if !wanted.contains(name.as_str()) {
                        continue;
                    }
                    let mut bytes = 0;
                    scan_lines(entry, &search.finder, &mut bytes, |n, l| {
                        search.raw_line(&name, n, l, &mut found)
                    })?;
                    found.bytes += bytes;
                }
                Ok(())
            })();
            if let Err(e) = result {
                found.errors.push(format!("{path}: {e}"));
            }
            (*month, found)
        }
    }
}

/// 一段對話的文字庫。只記目錄不留著開啟的檔案，對話再多也不會用完檔案描述元（預設上限 1024）。
struct Store<'a> {
    target: &'a Target,
    path: &'a str,
    identity: (u64, u64),
    footer: Footer,
}

/// (裝置, inode)：匯出時以改名替換整個檔案，inode 不同就表示目錄已經對不上。
fn identity(file: &File) -> io::Result<(u64, u64)> {
    let meta = file.metadata()?;
    Ok((meta.dev(), meta.ino()))
}

impl<'a> Store<'a> {
    fn open(target: &'a Target) -> Option<Self> {
        let path = target.text.as_deref()?;
        let (file, footer) = read_footer(path).ok()?;
        Some(Store {
            target,
            path,
            identity: identity(&file).ok()?,
            footer,
        })
    }

    fn reopen(&self) -> Option<File> {
        let file = File::open(self.path).ok()?;
        (identity(&file).ok()? == self.identity).then_some(file)
    }
}

/// 文字庫的一個 frame。搜尋途中文字庫被替換時，改掃這段對話的原始紀錄，只取同一段的結果
/// （同一段對話有多個 frame 時會重複，由合併時的去重處理）。
fn run_frame(search: &Search, store: &Store, tier: usize, frame: &Frame) -> Found {
    let target = store.target;
    let Some(file) = store.reopen() else {
        let job = if target.kind == "archive" {
            RawJob::Archive(target.month, &target.path, HashSet::from([target.rel.as_str()]))
        } else {
            RawJob::File(target)
        };
        let mut found = run_raw(search, &job).1;
        found.cands.retain(|c| c.tier == tier);
        return found;
    };
    let mut found = Found::default();
    match read_frame(&file, frame) {
        Ok(data) => {
            found.bytes = data.len() as u64;
            scan_block(&data, &search.finder, 0, &mut |_, raw| {
                found.raw_lines += 1;
                if let Some(r) = parse_record(raw) {
                    if let Some(c) = search.check(&target.rel, r.line, r.seq, &r.ts, &r.kind, &r.text) {
                        found.cands.push(c);
                    }
                }
            });
        }
        Err(e) => found.errors.push(format!("{}: {e}", target.rel)),
    }
    found
}

struct Request {
    search: Search,
    months: Vec<String>,
    targets: Vec<Target>,
    limit: usize,
    workers: usize,
    skip: HashSet<String>,
}

fn parse(text: &str) -> Result<Request, String> {
    let request: Value = serde_json::from_str(text).map_err(|e| format!("bad request: {e}"))?;
    let query = request.get("query").and_then(Value::as_str).ok_or("missing query")?;
    if query.is_empty() {
        return Err("empty query".into());
    }
    let needle = query.to_lowercase();
    let finder = memmem::Finder::new(raw_form(&needle).as_bytes()).into_owned();
    let limit = request.get("limit").and_then(Value::as_u64).unwrap_or(100) as usize;
    let workers = request.get("workers").and_then(Value::as_u64).unwrap_or(3).max(1) as usize;
    let skip = request
        .get("skip_kinds")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(String::from).collect())
        .unwrap_or_default();
    let (mut months, mut targets) = (Vec::new(), Vec::new());
    for (i, month) in request
        .get("months")
        .and_then(Value::as_array)
        .ok_or("missing months")?
        .iter()
        .enumerate()
    {
        months.push(month.get("month").and_then(Value::as_str).unwrap_or("").to_string());
        for t in month.get("targets").and_then(Value::as_array).into_iter().flatten() {
            let get = |k: &str| t.get(k).and_then(Value::as_str).unwrap_or("").to_string();
            targets.push(Target {
                month: i,
                rel: get("rel"),
                kind: get("kind"),
                path: get("path"),
                text: t.get("text").and_then(Value::as_str).map(String::from),
            });
        }
    }
    let search = Search {
        needle,
        finder,
        noise: noise_regex(),
    };
    Ok(Request {
        search,
        months,
        targets,
        limit,
        workers,
        skip,
    })
}

pub fn deep(text: &str) -> Result<(), String> {
    let Request {
        search,
        months,
        targets,
        limit,
        workers,
        skip,
    } = parse(text)?;
    let started = Instant::now();
    let mut seen: Vec<HashSet<u64>> = vec![HashSet::new(); months.len()];
    let mut sessions = vec![(0usize, 0usize); months.len()]; // (全部, 讀文字庫)

    // 文字庫：先讀目錄；讀不到就改掃原始紀錄
    let mut stores = Vec::new();
    let mut raw_targets = Vec::new();
    for t in &targets {
        sessions[t.month].0 += 1;
        match Store::open(t) {
            Some(store) => {
                sessions[t.month].1 += 1;
                stores.push(store);
            }
            None => raw_targets.push(t),
        }
    }

    // 原始紀錄：每個檔案一個工作，同一個封存檔合併成一個工作（只讀一次）
    let mut jobs: Vec<RawJob> = Vec::new();
    let mut archives: HashMap<(usize, &str), HashSet<&str>> = HashMap::new();
    for t in raw_targets {
        if t.kind == "archive" {
            archives
                .entry((t.month, t.path.as_str()))
                .or_default()
                .insert(t.rel.as_str());
        } else {
            jobs.push(RawJob::File(t));
        }
    }
    let mut keys: Vec<_> = archives.keys().copied().collect();
    keys.sort();
    for key in keys {
        let wanted = archives.remove(&key).unwrap();
        jobs.push(RawJob::Archive(key.0, key.1, wanted));
    }
    let mut pending: Vec<Found> = (0..months.len()).map(|_| Found::default()).collect();
    for (month, found) in run_pool(&jobs, workers, |job| run_raw(&search, job)) {
        let slot = &mut pending[month];
        slot.cands.extend(found.cands);
        slot.raw_lines += found.raw_lines;
        slot.bytes += found.bytes;
        slot.errors.extend(found.errors);
    }

    let mut out = io::stdout().lock();
    for (tier, name) in TIERS.iter().enumerate() {
        let tier_started = Instant::now();
        let work: Vec<(&Store, &Frame)> = stores
            .iter()
            .flat_map(|s| s.footer.tiers.get(tier).into_iter().flatten().map(move |f| (s, f)))
            .collect();
        let results = run_pool(&work, workers, |(store, frame)| {
            (store.target.month, run_frame(&search, store, tier, frame))
        });
        let mut by_month: Vec<Found> = (0..months.len()).map(|_| Found::default()).collect();
        for (month, found) in results {
            let slot = &mut by_month[month];
            slot.cands.extend(found.cands);
            slot.raw_lines += found.raw_lines;
            slot.bytes += found.bytes;
            slot.errors.extend(found.errors);
        }
        for (m, slot) in by_month.iter_mut().enumerate() {
            // 原始紀錄掃描的統計算在 A 段；候選結果依段分配
            let raw = &mut pending[m];
            slot.cands.extend(raw.cands.iter().filter(|c| c.tier == tier).cloned());
            if tier == 0 {
                slot.raw_lines += raw.raw_lines;
                slot.bytes += raw.bytes;
                slot.errors.append(&mut raw.errors);
            }
            let event = merge(
                slot,
                &mut seen[m],
                &skip,
                limit,
                name,
                &months[m],
                sessions[m],
                &tier_started,
            );
            writeln!(out, "{event}").map_err(|e| e.to_string())?;
        }
        out.flush().map_err(|e| e.to_string())?;
    }
    eprintln!("deep search {:.2}s", started.elapsed().as_secs_f64());
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn merge(
    slot: &mut Found,
    seen: &mut HashSet<u64>,
    skip: &HashSet<String>,
    limit: usize,
    tier: &str,
    month: &str,
    sessions: (usize, usize),
    started: &Instant,
) -> Value {
    slot.cands
        .sort_by(|a, b| (&a.rel, a.line, a.seq).cmp(&(&b.rel, b.line, b.seq)));
    let mut hits: Vec<&Cand> = slot
        .cands
        .iter()
        .filter(|c| seen.insert(c.key))
        // C 段的提問與回答來自子代理，索引沒有收，不能略過
        .filter(|c| tier == "C" || !skip.contains(&c.kind))
        .collect();
    let unique = hits.len();
    hits.sort_by(|a, b| b.ts.cmp(&a.ts)); // 穩定排序：同一時間維持 (對話, 行號, 序號) 的順序
    hits.truncate(limit);
    json!({
        "tier": tier,
        "month": month,
        "hits": hits.iter().map(|c| json!({"rel": c.rel, "line": c.line, "ts": c.ts, "kind": c.kind, "snippet": c.snippet})).collect::<Vec<_>>(),
        "unique": unique,
        "raw_lines": slot.raw_lines,
        "sessions": sessions.0,
        "store_sessions": sessions.1,
        "scanned_mb": (slot.bytes as f64 / MB * 10.0).round() / 10.0,
        "seconds": (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
        "truncated": unique > limit,
        "errors": slot.errors,
        "engine": "rust",
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::build;

    /// 搜尋途中文字庫被替換時，改讀原始紀錄，結果不變。
    #[test]
    fn replaced_store_falls_back_to_raw() {
        let dir = std::env::temp_dir().join(format!("recall-search-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (raw, text) = (dir.join("s.jsonl"), dir.join("s.jsonl.rtx"));
        let data = concat!(
            r#"{"type":"user","timestamp":"t1","message":{"content":"zeta 問題"}}"#,
            "\n",
            r#"{"type":"user","timestamp":"t2","message":{"content":[{"type":"tool_result","content":"zeta 輸出"}]}}"#,
            "\n"
        );
        std::fs::write(&raw, data).unwrap();
        build(data.as_bytes(), "p/s.jsonl", &text, 3, &noise_regex()).unwrap();
        let request = json!({"query": "zeta", "months": [{"month": "m", "targets": [{
            "rel": "p/s.jsonl", "kind": "source", "path": raw.to_str(), "text": text.to_str()}]}]});
        let request = parse(&request.to_string()).unwrap();
        let store = Store::open(&request.targets[0]).unwrap();
        let run = |tier: usize| {
            let found = run_frame(&request.search, &store, tier, &store.footer.tiers[tier][0]);
            assert!(found.errors.is_empty());
            found
                .cands
                .iter()
                .map(|c| (c.line, c.kind.clone(), c.snippet.clone()))
                .collect::<Vec<_>>()
        };
        let before = (run(0), run(2));
        assert_eq!((before.0.len(), before.1.len()), (1, 1));
        std::fs::write(dir.join("new"), "壞掉的新檔").unwrap();
        std::fs::rename(dir.join("new"), &text).unwrap();
        assert!(store.reopen().is_none());
        assert_eq!((run(0), run(2)), before);
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
