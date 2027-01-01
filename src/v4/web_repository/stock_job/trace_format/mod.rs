use anstyle_parse::Parser;
use regex::bytes::{Captures, Regex};
use serde_json::{Value, json};
use std::{borrow::Cow, str, sync::LazyLock};

mod style;

pub(super) const DISPLAY_BYTES: usize = 500 * 1024;
static SECTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"section_(start|end):([0-9]+):([A-Za-z0-9_.-]+)(?:\[([A-Za-z0-9_]+=[A-Za-z0-9_]+(?:, ?[A-Za-z0-9_]+=[A-Za-z0-9_]+)*)\])?\r\x1b\[0K")
        .expect("valid Runner section pattern")
});

pub(super) fn snapshot(raw: &[u8], total: usize, id: i64, status: &str, complete: bool) -> Value {
    let raw = &raw[raw.len().saturating_sub(DISPLAY_BYTES)..];
    let start = total - raw.len();
    let skip = if start > 0 {
        // CE displays a tail beginning at a complete line.
        raw.iter()
            .position(|&byte| byte == b'\n')
            .map_or(raw.len(), |position| position + 1)
    } else {
        0
    };
    let offset = start + skip;
    let mut next = offset;
    let mut printable = style::Text::default();
    let mut active = Vec::new();
    let mut physical = raw[skip..]
        .split_inclusive(|&byte| byte == b'\n')
        .peekable();
    let mut lines = Vec::new();
    while let Some(line) = physical.next() {
        let start = next;
        next += line.len();
        let (line, mut timestamp, _) = timestamped(line);
        let mut logical = Cow::Borrowed(line);
        // Runner's `+` timestamp prefix continues the preceding logical line.
        while let Some(continuation) = physical.next_if(|line| timestamped(line).2) {
            let (text, continued_at, _) = timestamped(continuation);
            let buffer = logical.to_mut();
            if buffer.ends_with(b"\n") {
                buffer.pop();
            }
            buffer.extend_from_slice(text);
            next += continuation.len();
            timestamp = continued_at.or(timestamp);
        }
        render_line(
            &logical,
            start,
            timestamp,
            &mut printable,
            &mut active,
            &mut lines,
        );
    }
    json!({
        "id":id,"status":status,"complete":complete,"state":null,"append":false,
        "truncated":offset>0,"offset":offset,"size":total-offset,"total":total,
        "lines":lines,
    })
}

fn render_line(
    logical: &[u8],
    start: usize,
    timestamp: Option<&str>,
    text: &mut style::Text,
    active: &mut Vec<(String, u64)>,
    lines: &mut Vec<Value>,
) {
    let mut parser: Parser = Parser::default();
    let mut cursor = 0;
    let mut entry = line_entry(start, timestamp, active);
    for captures in SECTION.captures_iter(logical) {
        let Some((matched, section)) = section_marker(&captures) else {
            continue;
        };
        for &byte in &logical[cursor..matched.start()] {
            parser.advance(text, byte);
        }
        let content = text.finish_line();
        if !content.is_empty() {
            entry["content"] = content.into();
            lines.push(entry);
            entry = line_entry(start + matched.start(), timestamp, active);
        }
        apply_section(active, section, &mut entry);
        cursor = matched.end();
        if entry["section_footer"] == true {
            lines.push(entry);
            entry = line_entry(start + cursor, timestamp, active);
        }
    }
    for &byte in &logical[cursor..] {
        parser.advance(text, byte);
    }
    let content = text.finish_line();
    if !content.is_empty() {
        entry["content"] = content.into();
        lines.push(entry);
    }
}

fn line_entry(offset: usize, timestamp: Option<&str>, active: &[(String, u64)]) -> Value {
    let mut entry = json!({"offset":offset,"content":[]});
    if let Some(timestamp) = timestamp {
        entry["timestamp"] = timestamp.into();
    }
    if let Some((name, _)) = active.last() {
        entry["section"] = name.clone().into();
    }
    entry
}

fn timestamped(line: &[u8]) -> (&[u8], Option<&str>, bool) {
    let Some((header, rest)) = line.split_at_checked(32) else {
        return (line, None, false);
    };
    let timestamp = &header[..27];
    if !timestamp
        .iter()
        .zip(b"0000-00-00T00:00:00.000000Z")
        .all(|(byte, template)| {
            if *template == b'0' {
                byte.is_ascii_digit()
            } else {
                byte == template
            }
        })
        || !matches!(&header[27..], [b' ', a, b, b'E' | b'O', b'+' | b' '] if a.is_ascii_hexdigit() && b.is_ascii_hexdigit())
    {
        return (line, None, false);
    }
    match str::from_utf8(timestamp) {
        Ok(timestamp) => (rest, Some(timestamp), header[31] == b'+'),
        Err(_) => (line, None, false),
    }
}

struct SectionMarker<'a> {
    open: bool,
    time: u64,
    name: String,
    options: Option<&'a str>,
}

fn section_marker<'a>(
    captures: &Captures<'a>,
) -> Option<(regex::bytes::Match<'a>, SectionMarker<'a>)> {
    let name = captures
        .get(3)?
        .as_bytes()
        .iter()
        .map(|&byte| {
            char::from(if byte.is_ascii_alphanumeric() {
                byte.to_ascii_lowercase()
            } else {
                b'-'
            })
        })
        .collect();
    let options = captures
        .get(4)
        .and_then(|value| str::from_utf8(value.as_bytes()).ok());
    Some((
        captures.get(0)?,
        SectionMarker {
            open: captures.get(1)?.as_bytes() == b"start",
            time: str::from_utf8(captures.get(2)?.as_bytes())
                .ok()?
                .parse()
                .ok()?,
            name,
            options,
        },
    ))
}

fn apply_section(active: &mut Vec<(String, u64)>, marker: SectionMarker<'_>, entry: &mut Value) {
    if marker.open {
        entry["section"] = marker.name.clone().into();
        entry["section_header"] = true.into();
        if let Some(options) = marker.options {
            let options: serde_json::Map<_, _> = options
                .split(',')
                .filter_map(|option| {
                    let (key, value) = option.trim().split_once('=')?;
                    Some((key.to_owned(), Value::String(value.to_owned())))
                })
                .collect();
            entry["section_options"] = options.into();
        }
        if let Some((_, start)) = active.iter_mut().find(|(name, _)| *name == marker.name) {
            *start = marker.time;
        } else {
            active.push((marker.name, marker.time));
        }
    } else if let Some(position) = active.iter().position(|(name, _)| *name == marker.name) {
        let (name, started) = active.remove(position);
        let elapsed = marker.time.saturating_sub(started).min(365 * 24 * 60 * 60);
        let hours = elapsed / 3600;
        let minutes = elapsed / 60 % 60;
        let seconds = elapsed % 60;
        let duration = if hours > 0 {
            format!("{hours:02}:{minutes:02}:{seconds:02}")
        } else {
            format!("{minutes:02}:{seconds:02}")
        };
        entry["section"] = name.into();
        entry["section_footer"] = true.into();
        entry["section_duration"] = duration.into();
    }
}

#[cfg(test)]
#[test]
fn displays_completed_runner_style_sections_and_byte_offsets() {
    let raw = b"\x1b[0Ksection_start:12:build[collapsed=true]\r\x1b[0K\x1b[32;1mBuild\x1b[0m\r\n\
                2026-11-28T19:14:48.000000Z 00O \x1b[31m<ok>\x1b[0m\n\
                \x1b[0Ksection_end:15:build\r\x1b[0K\n";
    let result = snapshot(raw, raw.len(), 42, "success", true);
    let next = raw.iter().position(|&byte| byte == b'\n').unwrap() + 1;
    let footer = next + raw[next..].iter().position(|&byte| byte == b'\n').unwrap() + 1;
    assert_eq!(
        result["lines"],
        json!([
            {"offset":0,"content":[{"text":"Build","style":"term-fg-green term-bold"}], "section":"build","section_header":true,"section_options":{"collapsed":"true"}},
            {"offset":next,"content":[{"text":"<ok>","style":"term-fg-red"}],"timestamp":"2026-11-28T19:14:48.000000Z", "section":"build"},
            {"offset":footer,"content":[],"section":"build","section_footer":true,"section_duration":"00:03"},
        ])
    );
    assert_eq!(result["size"], raw.len());
    assert_eq!(result["complete"], true);
}

#[cfg(test)]
#[test]
fn joins_runner_stage_markers_and_headers_across_timestamped_fragments() {
    let raw = b"2026-11-28T19:14:48.000000Z 00E section_start:12:prepare_executor\r\x1b[0K\n\
                2026-11-28T19:14:48.000001Z 00E+\x1b[36;1mPreparing the executor\x1b[0m\n\
                2026-11-28T19:14:48.000002Z 00E+section_end:12:prepare_executor\r\x1b[0K\n\
                2026-11-28T19:14:48.000003Z 00E+section_start:12:get_sources\r\x1b[0K\n\
                2026-11-28T19:14:48.000004Z 00E+\x1b[36mGetting source\x1b[0m\n";
    let result = snapshot(raw, raw.len(), 42, "success", true);
    let lines = result["lines"].as_array().unwrap();
    assert_eq!(lines.len(), 3);
    assert_eq!(
        lines[0]["content"][0],
        json!({"text":"Preparing the executor","style":"term-fg-cyan term-bold"})
    );
    assert_eq!(lines[0]["section_header"], true);
    assert_eq!(lines[1]["section_footer"], true);
    assert_eq!(lines[1]["section"], "prepare-executor");
    assert_eq!(lines[2]["content"][0]["text"], "Getting source");
    assert_eq!(lines[2]["section"], "get-sources");
    assert_eq!(lines[2]["section_header"], true);
    assert!(
        lines
            .windows(2)
            .all(|rows| rows[0]["offset"].as_u64() < rows[1]["offset"].as_u64())
    );
}

#[cfg(test)]
#[test]
fn displays_database_tail_from_the_first_complete_line_with_absolute_offsets() {
    let end = b"\nfirst\nsecond\n";
    let mut raw = vec![b'x'; DISPLAY_BYTES + 49 - end.len()];
    raw.extend_from_slice(end);
    let tail = &raw[raw.len() - DISPLAY_BYTES..];
    let first = raw.len() - b"first\nsecond\n".len();
    let result = snapshot(tail, raw.len(), 42, "running", false);
    assert_eq!(result, snapshot(&raw, raw.len(), 42, "running", false));
    assert_eq!(result["total"], raw.len());
    assert_eq!(result["offset"], first);
    assert_eq!(result["size"], raw.len() - first);
    assert_eq!(result["truncated"], true);
    assert_eq!(
        result["lines"],
        json!([
            {"offset":first,"content":[{"text":"first"}]},
            {"offset":first+b"first\n".len(),"content":[{"text":"second"}]},
        ])
    );
}
