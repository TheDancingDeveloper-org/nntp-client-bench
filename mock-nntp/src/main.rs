use crc32fast::Hasher;
use std::{fs, io};
use std::io::{Read, Seek, SeekFrom};
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader, BufWriter};
use tokio::net::{TcpListener, TcpStream};

const ARTICLE_SIZE: u64 = 750_000;
const DOMAIN: &str = "nntp-client-bench";

struct Article {
    total_size: u64,
    file_index: u32,
    part: u32,
}

struct StaticArticle {
    run_id: String,
    file_index: u32,
    part: u32,
}

fn parse_message_id(value: &str) -> Option<Article> {
    let value = value.trim_matches(|byte| byte == '<' || byte == '>');
    let stem = value.strip_suffix(&format!("@{DOMAIN}"))?;
    let stem = stem.strip_prefix("bench-")?;
    let (size_and_file, part) = stem.rsplit_once("-p")?;
    let (size, file) = size_and_file.rsplit_once("-f")?;
    Some(Article {
        total_size: size.parse().ok()?,
        file_index: file.parse().ok()?,
        part: part.parse().ok()?,
    })
}

/// Fixture articles are materialised by fixture-builder in the shared
/// /fixtures volume.  Keeping the missing-parts list next to a fixture makes
/// PAR2 loss deterministic and isolates concurrent/serial benchmark legs.
fn parse_static_message_id(value: &str) -> Option<StaticArticle> {
    let value = value.trim_matches(|byte| byte == '<' || byte == '>');
    let stem = value.strip_suffix(&format!("@{DOMAIN}"))?;
    let stem = stem.strip_prefix("fixture-")?;
    let (run_and_file, part) = stem.rsplit_once("-p")?;
    let (run_id, file) = run_and_file.rsplit_once("-f")?;
    Some(StaticArticle {
        run_id: run_id.to_string(),
        file_index: file.parse().ok()?,
        part: part.parse().ok()?,
    })
}

fn payload(article: &Article) -> Option<Vec<u8>> {
    let parts = article.total_size.div_ceil(ARTICLE_SIZE) as u32;
    if !(1..=parts).contains(&article.part) {
        return None;
    }
    let offset = (article.part as u64 - 1) * ARTICLE_SIZE;
    let length = (article.total_size - offset).min(ARTICLE_SIZE) as usize;
    let mut data = vec![0; length];
    let mut state = (article.file_index as u64)
        .wrapping_mul(0x517cc1b727220a95)
        .wrapping_add(article.part as u64)
        .wrapping_mul(0x6c62272e07bb0142)
        .max(1);
    for bytes in data.chunks_mut(8) {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        bytes.copy_from_slice(&state.to_le_bytes()[..bytes.len()]);
    }
    Some(data)
}

fn static_payload(article: &StaticArticle) -> Option<(Vec<u8>, u64, String)> {
    let root = format!("/fixtures/{}/articles", article.run_id);
    let missing = fs::read_to_string(format!("{root}/missing.txt")).unwrap_or_default();
    if missing.lines().any(|line| line.trim() == format!("{}:{}", article.file_index, article.part)) {
        return None;
    }
    let mut data = fs::File::open(format!("{root}/{}.bin", article.file_index)).ok()?;
    let total_size = data.metadata().ok()?.len();
    let offset = (article.part as u64 - 1) * ARTICLE_SIZE;
    if offset >= total_size {
        return None;
    }
    let length = (total_size - offset).min(ARTICLE_SIZE) as usize;
    data.seek(SeekFrom::Start(offset)).ok()?;
    let mut part = vec![0; length];
    data.read_exact(&mut part).ok()?;
    let name = fs::read_to_string(format!("{root}/{}.name", article.file_index)).ok()?;
    Some((part, total_size, name.trim().to_string()))
}

fn yenc(data: &[u8], total_size: u64, part: u32, filename: &str) -> Vec<u8> {
    let total_parts = total_size.div_ceil(ARTICLE_SIZE);
    let offset = (part as u64 - 1) * ARTICLE_SIZE;
    let part_header = format!(
        "=ypart begin={} end={}\r\n",
        offset + 1,
        offset + data.len() as u64
    );
    let mut output = format!(
        "=ybegin part={} total={} line=128 size={} name={}\r\n{}",
        part, total_parts, total_size, filename, part_header
    )
    .into_bytes();
    let mut hasher = Hasher::new();
    hasher.update(data);
    let crc = hasher.finalize();
    let mut column = 0;
    for &byte in data {
        let encoded_byte = byte.wrapping_add(42);
        // NNTP dot-stuffing applies only at the beginning of a wire line.
        // Without it an encoded payload line containing only a dot could be
        // interpreted as the end-of-article marker by a client.
        if column == 0 && encoded_byte == b'.' {
            output.push(b'.');
            column += 1;
        }
        if matches!(encoded_byte, 0 | 10 | 13 | 61) {
            output.extend_from_slice(&[b'=', encoded_byte.wrapping_add(64)]);
            column += 2;
        } else {
            output.push(encoded_byte);
            column += 1;
        }
        if column >= 128 {
            output.extend_from_slice(b"\r\n");
            column = 0;
        }
    }
    if column != 0 {
        output.extend_from_slice(b"\r\n");
    }
    output.extend_from_slice(
        format!(
            "=yend size={} part={} pcrc32={:08x}\r\n",
            data.len(),
            part,
            crc
        )
        .as_bytes(),
    );
    output
}

async fn serve(stream: TcpStream) -> io::Result<()> {
    let (reader, writer) = stream.into_split();
    let mut reader = BufReader::new(reader);
    let mut writer = BufWriter::new(writer);
    writer
        .write_all(b"200 nntp-client-bench synthetic NNTP ready\r\n")
        .await?;
    writer.flush().await?;
    let mut line = String::new();
    loop {
        line.clear();
        if reader.read_line(&mut line).await? == 0 {
            return Ok(());
        }
        let command = line.trim();
        let upper = command.to_ascii_uppercase();
        if upper.starts_with("AUTHINFO USER") {
            writer.write_all(b"381 password required\r\n").await?;
        } else if upper.starts_with("AUTHINFO PASS") {
            writer.write_all(b"281 authentication accepted\r\n").await?;
        } else if upper.starts_with("CAPABILITIES") {
            writer
                .write_all(b"101 capabilities\r\nVERSION 2\r\nAUTHINFO USER\r\nREADER\r\n.\r\n")
                .await?;
        } else if upper.starts_with("MODE READER") {
            writer
                .write_all(b"200 reader mode acknowledged\r\n")
                .await?;
        } else if upper.starts_with("GROUP") {
            writer
                .write_all(b"211 1000000 1 1000000 alt.binaries.test\r\n")
                .await?;
        } else if upper.starts_with("DATE") {
            writer.write_all(b"111 20260101000000\r\n").await?;
        } else if upper.starts_with("STAT") {
            let id = command.split_whitespace().nth(1).unwrap_or("");
            let exists = if parse_message_id(id).is_some() {
                true
            } else if let Some(article) = parse_static_message_id(id) {
                static_payload(&article).is_some()
            } else {
                false
            };
            if exists {
                writer
                    .write_all(
                        format!("223 0 <{}>\r\n", id.trim_matches(|c| c == '<' || c == '>'))
                            .as_bytes(),
                    )
                    .await?;
            } else {
                writer.write_all(b"430 no such article\r\n").await?;
            }
        } else if upper.starts_with("BODY") || upper.starts_with("ARTICLE") {
            let id = command
                .split_whitespace()
                .nth(1)
                .unwrap_or("")
                .trim_matches(|c| c == '<' || c == '>');
            if let Some(article) = parse_message_id(id) {
                if let Some(data) = payload(&article) {
                    let code = if upper.starts_with("ARTICLE") {
                        "220"
                    } else {
                        "222"
                    };
                    writer
                        .write_all(format!("{code} 0 <{id}>\r\n").as_bytes())
                        .await?;
                    if upper.starts_with("ARTICLE") {
                        writer.write_all(format!("From: benchmark@nntp-client-bench\r\nSubject: bench_f{:06}.bin\r\nMessage-ID: <{id}>\r\nNewsgroups: alt.binaries.test\r\n\r\n", article.file_index).as_bytes()).await?;
                    }
                    writer.write_all(&yenc(&data, article.total_size, article.part,
                                           &format!("bench_f{:06}.bin", article.file_index))).await?;
                    writer.write_all(b".\r\n").await?;
                } else {
                    writer.write_all(b"430 no such article\r\n").await?;
                }
            } else if let Some(article) = parse_static_message_id(id) {
                if let Some((data, total_size, filename)) = static_payload(&article) {
                    let code = if upper.starts_with("ARTICLE") { "220" } else { "222" };
                    writer.write_all(format!("{code} 0 <{id}>\r\n").as_bytes()).await?;
                    if upper.starts_with("ARTICLE") {
                        writer.write_all(format!("From: benchmark@nntp-client-bench\r\nSubject: {filename}\r\nMessage-ID: <{id}>\r\nNewsgroups: alt.binaries.test\r\n\r\n").as_bytes()).await?;
                    }
                    writer.write_all(&yenc(&data, total_size, article.part, &filename)).await?;
                    writer.write_all(b".\r\n").await?;
                } else {
                    writer.write_all(b"430 no such article\r\n").await?;
                }
            } else {
                writer.write_all(b"430 no such article\r\n").await?;
            }
        } else if upper.starts_with("QUIT") {
            writer.write_all(b"205 goodbye\r\n").await?;
            writer.flush().await?;
            return Ok(());
        } else {
            writer.write_all(b"500 unsupported command\r\n").await?;
        }
        writer.flush().await?;
    }
}

#[tokio::main]
async fn main() -> io::Result<()> {
    let port = std::env::args().nth(1).unwrap_or_else(|| "119".to_string());
    let listener = Arc::new(TcpListener::bind(format!("0.0.0.0:{port}")).await?);
    eprintln!(
        "mock NNTP listening on port {port}; article IDs are bench-<size>-f<file>-p<part>@{DOMAIN}"
    );
    loop {
        let (stream, _) = listener.accept().await?;
        tokio::spawn(async move {
            let _ = serve(stream).await;
        });
    }
}
