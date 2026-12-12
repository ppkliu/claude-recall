//! 搜尋文字庫：每段對話一個 `.rtx` 檔，只存過濾後的文字，可隨時從備份重建。
//!
//! 檔案格式：
//! - 本體：多個獨立的 zstd frame。每個 frame 只放同一段（A／B／C）的記錄，約 1MB（壓縮前）。
//!   每行一筆 JSON 陣列 `[行號, 同一筆記錄內的序號, 時間, 種類, 文字]`，行號是原始 jsonl 的行號。
//! - 檔尾：目錄（JSON）＋ 8 位元組目錄長度（little-endian）＋ 8 位元組 `RCTXEND1`。
//!   Python 不需要 zstd 也能讀目錄，判斷文字庫是否比原始檔舊。

use std::fs::{self, File};
use std::io::{self, BufRead, BufWriter, Seek, SeekFrom, Write};
use std::os::unix::fs::FileExt;
use std::path::Path;

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::extract::{texts_of, tier_of};

pub const MAGIC: &[u8; 8] = b"RCTXEND1";
pub const VERSION: u64 = 1;
const FRAME: usize = 1 << 20;

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Frame {
    pub offset: u64,
    pub length: u64,
    pub first: u64,
    pub last: u64,
    pub raw: u64,
}

#[derive(Serialize, Deserialize, Debug)]
pub struct Footer {
    pub version: u64,
    pub rel: String,
    pub source_size: u64,
    pub lines: u64,
    pub records: u64,
    pub level: i32,
    pub tiers: Vec<Vec<Frame>>,
}

/// 一筆存進文字庫的記錄。
pub struct Record {
    pub line: u64,
    pub seq: u64,
    pub ts: String,
    pub kind: String,
    pub text: String,
}

pub fn parse_record(raw: &[u8]) -> Option<Record> {
    let value: Value = serde_json::from_slice(raw).ok()?;
    let items = value.as_array()?;
    Some(Record {
        line: items.first()?.as_u64()?,
        seq: items.get(1)?.as_u64()?,
        ts: items.get(2)?.as_str()?.to_string(),
        kind: items.get(3)?.as_str()?.to_string(),
        text: items.get(4)?.as_str()?.to_string(),
    })
}

struct Builder<W: Write> {
    out: W,
    offset: u64,
    level: i32,
    records: u64,
    bufs: [Vec<u8>; 3],
    bounds: [(u64, u64); 3],
    frames: [Vec<Frame>; 3],
}

impl<W: Write> Builder<W> {
    fn new(out: W, level: i32) -> Self {
        Builder {
            out,
            offset: 0,
            level,
            records: 0,
            bufs: Default::default(),
            bounds: [(0, 0); 3],
            frames: Default::default(),
        }
    }

    fn push(&mut self, tier: usize, rec: &Record) -> io::Result<()> {
        let line = json!([rec.line, rec.seq, rec.ts, rec.kind, rec.text]).to_string();
        if self.bufs[tier].is_empty() {
            self.bounds[tier].0 = rec.line;
        }
        self.bounds[tier].1 = rec.line;
        self.bufs[tier].extend_from_slice(line.as_bytes());
        self.bufs[tier].push(b'\n');
        self.records += 1;
        if self.bufs[tier].len() >= FRAME {
            self.flush(tier)?;
        }
        Ok(())
    }

    fn flush(&mut self, tier: usize) -> io::Result<()> {
        if self.bufs[tier].is_empty() {
            return Ok(());
        }
        let packed = zstd::bulk::compress(&self.bufs[tier], self.level)?;
        self.out.write_all(&packed)?;
        self.frames[tier].push(Frame {
            offset: self.offset,
            length: packed.len() as u64,
            first: self.bounds[tier].0,
            last: self.bounds[tier].1,
            raw: self.bufs[tier].len() as u64,
        });
        self.offset += packed.len() as u64;
        self.bufs[tier].clear();
        Ok(())
    }

    fn finish(mut self, rel: &str, source_size: u64, lines: u64) -> io::Result<(W, Footer)> {
        for tier in 0..3 {
            self.flush(tier)?;
        }
        let footer = Footer {
            version: VERSION,
            rel: rel.to_string(),
            source_size,
            lines,
            records: self.records,
            level: self.level,
            tiers: self.frames.to_vec(),
        };
        let body = serde_json::to_vec(&footer)?;
        self.out.write_all(&body)?;
        self.out.write_all(&(body.len() as u64).to_le_bytes())?;
        self.out.write_all(MAGIC)?;
        Ok((self.out, footer))
    }
}

/// 從原始 jsonl 串流建立一段對話的文字庫；先寫 .tmp，完成後才改名。
/// 暫存檔名帶行程編號，同時有兩個行程在建同一段對話時互不干擾（後改名的勝出，內容相同）。
pub fn build<R: BufRead>(reader: R, rel: &str, out: &Path, level: i32, noise: &Regex) -> io::Result<Footer> {
    if let Some(parent) = out.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = out.with_extension(format!("rtx.{}.tmp", std::process::id()));
    let result = write_store(reader, rel, &tmp, level, noise).and_then(|footer| {
        fs::rename(&tmp, out)?;
        Ok(footer)
    });
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

fn write_store<R: BufRead>(mut reader: R, rel: &str, tmp: &Path, level: i32, noise: &Regex) -> io::Result<Footer> {
    let mut builder = Builder::new(BufWriter::new(File::create(tmp)?), level);
    let (mut raw, mut size, mut number) = (Vec::new(), 0u64, 0u64);
    loop {
        raw.clear();
        let n = reader.read_until(b'\n', &mut raw)?;
        if n == 0 {
            break;
        }
        size += n as u64;
        number += 1;
        let Ok(record) = serde_json::from_slice::<Value>(&raw) else {
            continue;
        };
        let ts = record
            .get("timestamp")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        for (seq, (kind, text)) in texts_of(&record, noise).into_iter().enumerate() {
            let tier = tier_of(&kind, rel);
            let rec = Record {
                line: number,
                seq: seq as u64,
                ts: ts.clone(),
                kind,
                text,
            };
            builder.push(tier, &rec)?;
        }
    }
    let (writer, footer) = builder.finish(rel, size, number)?;
    writer.into_inner().map_err(|e| e.into_error())?.sync_all()?;
    Ok(footer)
}

pub fn read_footer(path: &str) -> io::Result<(File, Footer)> {
    let mut file = File::open(path)?;
    let end = file.seek(SeekFrom::End(0))?;
    if end < 16 {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "too short"));
    }
    let mut tail = [0u8; 16];
    file.read_exact_at(&mut tail, end - 16)?;
    if &tail[8..] != MAGIC {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "bad magic"));
    }
    let len = u64::from_le_bytes(tail[..8].try_into().unwrap());
    let mut body = vec![0u8; len as usize];
    file.read_exact_at(&mut body, end - 16 - len)?;
    let footer: Footer = serde_json::from_slice(&body)?;
    if footer.version != VERSION {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "version"));
    }
    Ok((file, footer))
}

pub fn read_frame(file: &File, frame: &Frame) -> io::Result<Vec<u8>> {
    let mut packed = vec![0u8; frame.length as usize];
    file.read_exact_at(&mut packed, frame.offset)?;
    zstd::bulk::decompress(&packed, frame.raw as usize)
}

/// 原始內容頁：第 line 行前後的記錄，依原始順序排列。與 Python 的 read_window 相同的欄位。
pub fn window(path: &str, line: u64, before: u64, after: u64) -> io::Result<Value> {
    let (file, footer) = read_footer(path)?;
    let start = line.saturating_sub(before).max(1);
    let end = line + after;
    let mut entries = Vec::new();
    for frames in &footer.tiers {
        for frame in frames.iter().filter(|f| f.last >= start && f.first <= end) {
            for raw in read_frame(&file, frame)?.split(|b| *b == b'\n') {
                if let Some(rec) = parse_record(raw).filter(|r| r.line >= start && r.line <= end) {
                    entries.push(rec);
                }
            }
        }
    }
    entries.sort_by_key(|r| (r.line, r.seq));
    let mut with_text: Vec<u64> = entries.iter().map(|r| r.line).collect();
    with_text.dedup();
    let last = end.min(footer.lines);
    let span = if last >= start { last - start + 1 } else { 0 };
    Ok(json!({
        "start": start,
        "end": end,
        "more": end < footer.lines,
        "skipped": span.saturating_sub(with_text.len() as u64),
        "entries": entries.iter().map(|r| json!({"line": r.line, "ts": r.ts, "kind": r.kind, "text": r.text})).collect::<Vec<_>>(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::extract::noise_regex;

    #[test]
    fn builds_and_reads_window_in_original_order() {
        let dir = std::env::temp_dir().join(format!("rtx-test-{}", std::process::id()));
        let out = dir.join("p/s.jsonl.rtx");
        let rows = [
            r#"{"type":"user","timestamp":"t1","message":{"content":"問題 ragflow"}}"#,
            r#"{"type":"attachment","attachment":{"type":"nested_memory"}}"#,
            r#"{"type":"assistant","timestamp":"t2","message":{"content":[{"type":"text","text":"先看"},{"type":"tool_use","name":"Bash","input":{"command":"ls"}}]}}"#,
            r#"{"type":"user","timestamp":"t3","message":{"content":[{"type":"tool_result","content":"a.txt"}]}}"#,
        ];
        let data = rows.join("\n") + "\n";
        let footer = build(data.as_bytes(), "p/s.jsonl", &out, 3, &noise_regex()).unwrap();
        assert_eq!(
            (footer.lines, footer.records, footer.source_size),
            (4, 4, data.len() as u64)
        );
        assert_eq!(footer.tiers.iter().map(Vec::len).collect::<Vec<_>>(), vec![1, 1, 1]);
        let got = window(out.to_str().unwrap(), 2, 5, 5).unwrap();
        let kinds: Vec<_> = got["entries"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| e["kind"].as_str().unwrap())
            .collect();
        assert_eq!(kinds, vec!["我", "AI", "⚙ Bash", "輸出"]);
        assert_eq!(got["skipped"], 1);
        assert_eq!(got["more"], false);
        fs::remove_dir_all(dir).unwrap();
    }
}
