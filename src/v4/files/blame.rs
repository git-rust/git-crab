use super::{add_metadata, information, read_blob};
use crate::{
    App,
    access::{WebError, WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    v4::{self, readable_repository, refs},
};
use axum::{
    extract::{Path, Query, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet, HashMap},
};

#[derive(Deserialize)]
pub(in crate::v4) struct Options {
    #[serde(rename = "ref")]
    reference: String,
    #[serde(rename = "range[start]")]
    start: Option<usize>,
    #[serde(rename = "range[end]")]
    end: Option<usize>,
}
impl Options {
    fn selected(&self, total: usize) -> WebResult<(usize, usize)> {
        let (first, last) = match (self.start, self.end) {
            (None, None) => (1, total),
            (Some(a), Some(b)) if a > 0 && b >= a => (a, b.min(total)),
            (Some(a), Some(b)) if b > 0 && a > b => {
                return Err(v4::bad_request(
                    "range[start] must be less than or equal to range[end]",
                ));
            }
            _ => {
                return Err(v4::bad_request(
                    "Provide an inclusive range starting at line 1 or later",
                ));
            }
        };
        let size = last.saturating_sub(first - 1);
        if size > 50_000 {
            return Err(WebError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Blame exceeds 50000 lines; select a smaller range",
            ));
        }
        Ok((first, last))
    }
}
pub(in crate::v4) struct Span {
    pub id: String,
    pub len: usize,
    pub previous_path: Option<String>,
}

fn git_path(line: &[u8]) -> Option<String> {
    let Some(quoted) = line
        .strip_prefix(b"\"")
        .and_then(|path| path.strip_suffix(b"\""))
    else {
        return String::from_utf8(line.to_vec()).ok();
    };
    let mut path = Vec::new();
    let mut bytes = quoted.iter().copied();
    while let Some(byte) = bytes.next() {
        path.push(if byte == b'\\' {
            match bytes.next()? {
                b'a' => 7,
                b'b' => 8,
                b'f' => 12,
                b'n' => b'\n',
                b'r' => b'\r',
                b't' => b'\t',
                b'v' => 11,
                b'\\' => b'\\',
                b'"' => b'"',
                _ => return None,
            }
        } else {
            byte
        });
    }
    String::from_utf8(path).ok()
}

// Incremental blame emits compact, out-of-order ranges. Header-looking bytes may occur in
// filenames or commit metadata, so only parse a header after Git's filename terminator.
fn spans(raw: &[u8]) -> WebResult<BTreeMap<usize, Span>> {
    let mut result = BTreeMap::new();
    let mut current: Option<usize> = None;
    let mut previous = HashMap::new();
    for line in raw
        .strip_suffix(b"\n")
        .unwrap_or(raw)
        .split(|b| *b == b'\n')
    {
        if let Some(start) = current {
            if line.starts_with(b"filename ") {
                current = None;
            } else if let Some(path) = line
                .strip_prefix(b"previous ")
                .and_then(|value| value.get(41..))
                && let Some(path) = git_path(path)
            {
                let span: &Span = result.get(&start).expect("blame parsed its range header");
                previous.insert(span.id.clone(), path);
            }
        } else {
            let invalid = || internal("invalid blame record");
            let text = std::str::from_utf8(line).map_err(internal)?;
            let mut fields = text.split(' ');
            let id = fields
                .next()
                .filter(|s| s.len() == 40 && s.bytes().all(|v| v.is_ascii_hexdigit()))
                .ok_or_else(invalid)?;
            let mut number = || {
                fields
                    .next()
                    .and_then(|s| s.parse::<usize>().ok())
                    .filter(|n| *n > 0)
                    .ok_or_else(invalid)
            };
            number()?;
            let start = number()?;
            let len = number()?;
            let span = Span {
                id: id.to_owned(),
                len,
                previous_path: None,
            };
            if fields.next().is_some() || result.insert(start, span).is_some() {
                return Err(invalid());
            }
            current = Some(start);
        }
    }
    if current.is_some() {
        return Err(internal("incomplete blame record"));
    }
    for span in result.values_mut() {
        span.previous_path = previous.get(&span.id).cloned();
    }
    Ok(result)
}
#[derive(Serialize)]
struct Group<'a> {
    commit: &'a Value,
    lines: Vec<Cow<'a, str>>,
}
pub(in crate::v4) async fn commit_metadata(
    repo: &Repo,
    ranges: &BTreeMap<usize, Span>,
) -> WebResult<HashMap<String, Value>> {
    let ids: Vec<_> = ranges
        .values()
        .map(|span| span.id.clone())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let mut commits = HashMap::new();
    let mut total = 0usize;
    // Keep command arguments under the host's exec limits when every line has a different authoring commit.
    for batch in ids.chunks(128) {
        for (sha, commit) in refs::commits(repo, batch).await? {
            let fields = commit
                .as_object()
                .ok_or_else(|| internal("invalid commit metadata"))?;
            total += fields
                .values()
                .filter_map(Value::as_str)
                .map(str::len)
                .sum::<usize>()
                + 128;
            if total > LIST_LIMIT as usize {
                return Err(v4::json::limit());
            }
            commits.insert(sha, commit);
        }
    }
    Ok(commits)
}

pub(in crate::v4) async fn read_spans(
    repo: &Repo,
    commit: &str,
    path: &str,
    first: usize,
    last: usize,
    ignore_revisions: Option<&str>,
) -> WebResult<BTreeMap<usize, Span>> {
    let range = format!("{first},{last}");
    let mut args = vec![
        "-c",
        "core.quotePath=false",
        "--literal-pathspecs",
        "blame",
        "--incremental",
        "--root",
        "-L",
        &range,
    ];
    if let Some(ignore) = ignore_revisions {
        args.extend(["--ignore-revs-file", ignore]);
    }
    args.extend([commit, "--", path]);
    spans(&repo.read(&args, LIST_LIMIT).await?)
}
pub(in crate::v4) async fn get(
    State(app): State<App>,
    headers: HeaderMap,
    method: Method,
    Path((id, path)): Path<(String, String)>,
    Query(q): Query<Options>,
) -> WebResult<Response> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    let blob = read_blob(&repo, &path, &q.reference).await?;
    let meta = information(&repo, &path, &q.reference, &blob, false).await?;
    if method == Method::HEAD {
        return add_metadata(
            ([(header::CONTENT_TYPE, "application/json")], ()).into_response(),
            &meta,
        );
    }
    let content = &blob.bytes;
    let total = content.iter().filter(|c| **c == b'\n').count()
        + usize::from(content.last().is_some_and(|c| *c != b'\n'));
    let (first, last) = q.selected(total)?;
    if first > last {
        return add_metadata(v4::json::response(&Vec::<Value>::new())?, &meta);
    }
    let ranges = read_spans(&repo, &blob.commit, &path, first, last, None).await?;
    let mut commits = commit_metadata(&repo, &ranges).await?;
    for commit in commits.values_mut() {
        let fields = commit
            .as_object_mut()
            .expect("blame commit metadata is an object");
        for extra in ["short_id", "title", "created_at"] {
            fields.remove(extra);
        }
    }
    let mut lines = content.split_inclusive(|b| *b == b'\n').skip(first - 1);
    let mut expected = first;
    let mut last_sha = None;
    let mut groups: Vec<Group<'_>> = Vec::new();
    for (start, Span { id: sha, len, .. }) in &ranges {
        let len = *len;
        if *start != expected || expected > last || len > last - expected + 1 {
            return Err(internal("inconsistent blame range"));
        }
        expected += len;
        if last_sha != Some(sha) {
            groups.push(Group {
                commit: commits
                    .get(sha)
                    .ok_or_else(|| internal("missing blame commit"))?,
                lines: Vec::new(),
            });
            last_sha = Some(sha);
        }
        let target = &mut groups
            .last_mut()
            .expect("a range always has a commit")
            .lines;
        for _ in 0..len {
            let raw = lines.next().ok_or_else(|| internal("missing blame line"))?;
            let line = raw.strip_suffix(b"\n").unwrap_or(raw);
            target.push(String::from_utf8_lossy(line));
        }
    }
    if expected != last + 1 {
        return Err(internal("blame did not cover every requested line"));
    }
    add_metadata(v4::json::response(&groups)?, &meta)
}
