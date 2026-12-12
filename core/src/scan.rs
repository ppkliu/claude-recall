//! 以 4MB 區塊在原始位元組上找關鍵字（ASCII 不分大小寫），只把命中的行交出去。
//! 與 Python 的 raw_store.matching_lines 相同。

use std::io::{self, Read};

use memchr::memmem;

const CHUNK: usize = 4 << 20;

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

/// 對每一行命中的行呼叫 on_hit(行號, 該行)；bytes 累計讀到的位元組數。
pub fn scan_lines<R: Read>(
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
        scan_block(block, finder, base, &mut on_hit);
        base += memchr::memchr_iter(b'\n', block).count() as u64;
        carry = rest.to_vec();
        if eof {
            return Ok(());
        }
    }
}

/// 在一段以換行結尾的位元組裡找；first 是這段第一行之前已有的行數。
pub fn scan_block(block: &[u8], finder: &memmem::Finder, first: u64, on_hit: &mut impl FnMut(u64, &[u8])) {
    let low = block.to_ascii_lowercase();
    let (mut pos, mut counted, mut lines) = (0usize, 0usize, 0u64);
    while let Some(offset) = finder.find(&low[pos..]) {
        let hit = pos + offset;
        let start = memchr::memrchr(b'\n', &low[..hit]).map_or(0, |i| i + 1);
        let end = hit + memchr::memchr(b'\n', &low[hit..]).unwrap_or(low.len() - hit - 1);
        lines += memchr::memchr_iter(b'\n', &block[counted..start]).count() as u64;
        counted = start;
        on_hit(first + lines + 1, &block[start..=end]);
        pos = end + 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finds_lines_and_numbers_across_chunks() {
        // 每次 read 只給 3 個位元組，模擬區塊邊界
        struct Slow<'a>(&'a [u8]);
        impl Read for Slow<'_> {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                let n = 3.min(buf.len()).min(self.0.len());
                buf[..n].copy_from_slice(&self.0[..n]);
                self.0 = &self.0[n..];
                Ok(n)
            }
        }
        let data = b"aa\nxxRAGflow\nbb\nragflowragflow\nccc\nragflow";
        let finder = memmem::Finder::new(b"ragflow").into_owned();
        let (mut got, mut bytes) = (Vec::new(), 0);
        scan_lines(Slow(data), &finder, &mut bytes, |n, l| got.push((n, l.to_vec()))).unwrap();
        assert_eq!(
            got,
            vec![
                (2, b"xxRAGflow\n".to_vec()),
                (4, b"ragflowragflow\n".to_vec()),
                (6, b"ragflow\n".to_vec())
            ]
        );
        assert_eq!(bytes, data.len() as u64);
    }
}
