use super::{
    Page, Pagination, bad_request, readable_commit_repository,
    refs::commits,
    tree::{resolve, resolve_commit},
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo, clean_path},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::Value;

#[derive(Default, Deserialize)]
pub(super) struct HistoryQuery {
    #[serde(flatten)]
    pagination: Pagination,
    ref_name: Option<String>,
    pub(super) since: Option<DateTime<Utc>>,
    pub(super) until: Option<DateTime<Utc>>,
    pub(super) author: Option<String>,
    #[serde(skip)]
    pub(super) message_pattern: Option<String>,
    #[serde(skip)]
    pub(super) ignore_case: bool,
    #[serde(default)]
    pub(super) order: CommitOrder,
    #[serde(default, deserialize_with = "super::boolean")]
    all: bool,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    pub(super) follow: Option<bool>,
    #[serde(default)]
    pub(super) path: String,
    #[serde(default, deserialize_with = "super::boolean")]
    pub(super) first_parent: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    with_stats: bool,
    #[serde(default, deserialize_with = "super::boolean")]
    trailers: bool,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum CommitOrder {
    #[default]
    Default,
    Topo,
}

pub(super) enum Revisions {
    All { head: Option<String> },
    Ref(String),
}

async fn resolve_revisions(repo: &Repo, q: &HistoryQuery) -> WebResult<Option<Revisions>> {
    if q.all {
        return Ok(Some(Revisions::All {
            head: repo.commit(None).await?,
        }));
    }
    let Some(reference) = q.ref_name.as_deref().filter(|name| !name.is_empty()) else {
        return Ok(repo.commit(None).await?.map(Revisions::Ref));
    };
    for separator in ["...", ".."] {
        if let Some((left, right)) = reference.split_once(separator) {
            let left = if left.is_empty() { "HEAD" } else { left };
            let right = if right.is_empty() { "HEAD" } else { right };
            let left = resolve(repo, Some(left)).await?;
            let right = resolve(repo, Some(right)).await?;
            return Ok(Some(Revisions::Ref(format!("{left}{separator}{right}"))));
        }
    }
    Ok(Some(Revisions::Ref(resolve(repo, Some(reference)).await?)))
}

#[derive(Deserialize)]
pub(super) struct DetailQuery {
    #[serde(default = "default_stats", deserialize_with = "super::boolean")]
    stats: bool,
}
fn default_stats() -> bool {
    true
}

pub(super) async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference)): Path<(String, String)>,
    Query(query): Query<DetailQuery>,
) -> WebResult<Json<Value>> {
    let (project, repo) = readable_commit_repository(&app, &headers, &id).await?;
    let sha = resolve_commit(&repo, &reference).await?;
    let mut metadata = commits(&repo, std::slice::from_ref(&sha)).await?;
    if query.stats {
        attach_stats(&repo, std::slice::from_ref(&sha), &mut metadata).await?;
    }
    let mut commit = metadata.remove(&sha).ok_or_else(missing)?;
    commit["project_id"] = project.api_id.into();
    let pipeline = if project.direct_level.is_some() || project.group_level.is_some() {
        super::pipelines::last_for_commit(&app, project.id, &sha).await?
    } else {
        Value::Null
    };
    commit["status"] = pipeline["status"].clone();
    commit["last_pipeline"] = pipeline;
    Ok(Json(commit))
}

fn set_trailers(commit: &mut Value, raw: &[u8]) {
    let mut last = std::collections::BTreeMap::new();
    let mut all = std::collections::BTreeMap::<String, Vec<String>>::new();
    for line in String::from_utf8_lossy(raw).lines() {
        if let Some((key, value)) = line.split_once(':') {
            let value = value.trim_start().to_owned();
            last.insert(key.to_owned(), value.clone());
            all.entry(key.to_owned()).or_default().push(value);
        }
    }
    commit["trailers"] = serde_json::json!(last);
    commit["extended_trailers"] = serde_json::json!(all);
}

async fn list_trailers(
    repo: &Repo,
    ids: &[String],
    metadata: &mut std::collections::HashMap<String, Value>,
) -> WebResult<()> {
    if ids.is_empty() {
        return Ok(());
    }
    let mut args = vec![
        "log",
        "--no-walk=unsorted",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%(trailers:only,unfold)",
    ];
    args.extend(ids.iter().map(String::as_str));
    args.push("--");
    let raw = repo.read(&args, crate::repository::LIST_LIMIT).await?;
    let fields = raw
        .strip_suffix(&[0])
        .unwrap_or(&raw)
        .split(|b| *b == 0)
        .collect::<Vec<_>>();
    let (pairs, rest) = fields.as_chunks::<2>();
    if !rest.is_empty() || pairs.len() != ids.len() {
        return Err(internal("invalid Git trailer records"));
    }
    for [id, trailers] in pairs {
        let key = std::str::from_utf8(id).map_err(internal)?;
        let commit = metadata
            .get_mut(key)
            .ok_or_else(|| internal("unexpected Git trailer record"))?;
        set_trailers(commit, trailers);
    }
    Ok(())
}

async fn attach_stats(
    repo: &Repo,
    ids: &[String],
    commits: &mut std::collections::HashMap<String, Value>,
) -> WebResult<()> {
    if ids.is_empty() {
        return Ok(());
    }
    let mut args = vec![
        "show",
        "--no-walk=unsorted",
        "--no-show-signature",
        "--format=%x00%H%x00",
        "--root",
        "--diff-merges=first-parent",
        "--numstat",
        "--no-ext-diff",
        "--no-textconv",
        "--find-renames",
    ];
    args.extend(ids.iter().map(String::as_str));
    args.push("--");
    let raw = repo.read(&args, crate::repository::LIST_LIMIT).await?;
    let mut fields = raw.split(|b| *b == 0);
    if fields.next() != Some(&[][..]) {
        return Err(internal("invalid Git stats header"));
    }
    let mut seen = 0;
    while let Some(id) = fields.next() {
        let sha = std::str::from_utf8(id).map_err(internal)?;
        let commit = commits
            .get_mut(sha)
            .ok_or_else(|| internal("unexpected Git stats ID"))?;
        let data = fields
            .next()
            .ok_or_else(|| internal("missing Git stats body"))?;
        commit["stats"] = parse_stats(data)?;
        seen += 1;
    }
    if seen != ids.len() {
        return Err(internal("missing Git stats record"));
    }
    Ok(())
}

fn parse_stats(raw: &[u8]) -> WebResult<Value> {
    let mut additions = 0_u64;
    let mut deletions = 0_u64;
    // Without -z Git quotes paths containing tabs or newlines. Only the first two columns are numeric.
    for line in raw.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
        let mut columns = line.splitn(3, |b| *b == b'\t');
        fn lines(field: Option<&[u8]>) -> WebResult<u64> {
            match field {
                Some(b"-") => Ok(0), // Binary file
                Some(value) => std::str::from_utf8(value)
                    .map_err(internal)?
                    .parse()
                    .map_err(internal),
                None => Err(internal("invalid Git numstat record")),
            }
        }
        additions += lines(columns.next())?;
        deletions += lines(columns.next())?;
    }
    Ok(
        serde_json::json!({"additions": additions, "deletions": deletions, "total": additions + deletions}),
    )
}

enum Walk {
    Ids,
    Follow,
    Commits,
}

async fn walk(
    repo: &Repo,
    revisions: &Revisions,
    q: &HistoryQuery,
    options: &[&str],
    mode: Walk,
    prefix: Option<WalkPrefix<'_>>,
) -> WebResult<Vec<u8>> {
    let mut args = vec!["--literal-pathspecs"];
    match mode {
        Walk::Ids => args.push("rev-list"),
        Walk::Follow => args.extend(["log", "--no-show-signature", "--format=%H", "--follow"]),
        Walk::Commits => args.extend([
            "log",
            "--no-show-signature",
            "-z",
            super::refs::COMMIT_FORMAT,
        ]),
    }
    args.extend_from_slice(options);
    let after = q.since.map(|date| format!("--since=@{}", date.timestamp()));
    let before = q.until.map(|date| format!("--until=@{}", date.timestamp()));
    let author = q
        .author
        .as_ref()
        .filter(|value| !value.is_empty())
        .map(|pattern| format!("--author={pattern}"));
    let message = q
        .message_pattern
        .as_ref()
        .map(|pattern| format!("--grep={pattern}"));
    let invalid_pattern = if message.is_some() {
        Some("Invalid Git commit message pattern")
    } else {
        author.as_ref().map(|_| "Invalid Git author pattern")
    };
    args.extend(
        [
            after.as_deref(),
            before.as_deref(),
            author.as_deref(),
            message.as_deref(),
        ]
        .into_iter()
        .flatten(),
    );
    if q.ignore_case {
        args.push("--regexp-ignore-case");
    }
    if q.first_parent {
        args.push("--first-parent");
    }
    if matches!(q.order, CommitOrder::Topo) {
        args.push("--topo-order");
    }
    match revisions {
        Revisions::All { head } => {
            // CE visits the default branch first when commit times tie.
            args.extend(head.as_deref());
            args.extend(["--branches", "--tags"]);
        }
        Revisions::Ref(range) => args.push(range),
    }
    args.push("--");
    if !q.path.is_empty() {
        args.push(&q.path);
    }
    if let Some(prefix) = prefix {
        return repo
            .git_prefix(&args, LIST_LIMIT, prefix.limit())
            .await
            .map_err(|error| {
                if error.0 == StatusCode::NOT_FOUND
                    && let Some(message) = invalid_pattern
                {
                    bad_request(message)
                } else {
                    error
                }
            });
    }
    let output_limit = if matches!(mode, Walk::Ids) {
        8192
    } else {
        LIST_LIMIT
    };
    repo.output(&args, output_limit)
        .await?
        .ok_or_else(|| invalid_pattern.map_or_else(missing, bad_request))
}

struct WalkPrefix<'a> {
    cursor: Option<&'a str>,
    lines: usize,
}

impl WalkPrefix<'_> {
    fn limit(self) -> impl FnMut(&[u8]) -> bool {
        let mut scanned = 0;
        let mut cursor = self.cursor.map(str::as_bytes);
        let mut left = self.lines;
        move |bytes| {
            while let Some(end) = bytes[scanned..].iter().position(|byte| *byte == b'\n') {
                let id = &bytes[scanned..scanned + end];
                scanned += end + 1;
                if let Some(seek) = cursor {
                    if id == seek {
                        cursor = None;
                    }
                } else {
                    left -= 1;
                    if left == 0 {
                        return true;
                    }
                }
            }
            false
        }
    }
}

#[cfg(test)]
#[test]
fn history_prefix_stops_after_the_cursor_and_requested_rows() {
    let mut enough = (WalkPrefix {
        cursor: Some("two"),
        lines: 2,
    })
    .limit();
    assert!(!enough(b"one\ntw"));
    assert!(!enough(b"one\ntwo\nthree\nfour"));
    assert!(enough(b"one\ntwo\nthree\nfour\nfiv"));
}

pub(super) async fn list(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Path(id): Path<String>,
    query: Result<Query<HistoryQuery>, axum::extract::rejection::QueryRejection>,
) -> WebResult<Response> {
    let (_, repo) = readable_commit_repository(&app, &headers, &id).await?;
    let mut q = match query {
        Ok(Query(q)) => q,
        Err(rejection) => {
            for (field, value) in
                url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
            {
                let error = match field.as_ref() {
                    "since" if value.parse::<DateTime<Utc>>().is_err() => "since is invalid",
                    "until" if value.parse::<DateTime<Utc>>().is_err() => "until is invalid",
                    "order" if !matches!(value.as_ref(), "default" | "topo") => {
                        "order does not have a valid value"
                    }
                    _ => continue,
                };
                return Ok(super::parameter_error(error).into_response());
            }
            return Ok(rejection.into_response());
        }
    };
    let page = q.pagination.validate()?;
    q.path = q.path.trim_start_matches('/').to_owned();
    clean_path(&q.path)?;
    if q.author.as_ref().is_some_and(|name| name.contains('\0')) {
        return Err(bad_request("Invalid Git author pattern"));
    }
    let items = match resolve_revisions(&repo, &q).await? {
        Some(revisions) => page_for(&repo, &revisions, &q, &page).await?.0,
        None => Vec::new(),
    };
    // CE estimates one more commit past the page without exposing totals.
    // A full final page links to an empty page that can still navigate back.
    let estimate = page.offset() + items.len() as u64 + 1;
    let uri = super::repository_page_uri(
        &uri,
        &id,
        None,
        &[
            ("order", "default"),
            ("trailers", "false"),
            ("pagination", "legacy"),
        ],
    )?;
    page.add_navigation(
        &app.origin,
        &uri,
        super::json::response(&items)?,
        None,
        estimate.div_ceil(u64::from(page.size)),
        (page.number > 1).then(|| u64::from(page.number - 1)),
    )
}

pub(super) async fn page_for(
    repo: &Repo,
    revisions: &Revisions,
    q: &HistoryQuery,
    page: &Page,
) -> WebResult<(Vec<Value>, u64)> {
    let follow = q.follow.unwrap_or(true) && !q.path.is_empty();
    let (ids, total, mut metadata) = if follow {
        // Git's --skip would discard commits before finding file renames.
        let raw = walk(repo, revisions, q, &[], Walk::Follow, None).await?;
        let lines = std::str::from_utf8(&raw).map_err(internal)?.lines();
        let count = lines.clone().count() as u64;
        let ids = lines
            .skip(page.offset() as usize)
            .take(page.size as usize)
            .map(str::to_owned)
            .collect::<Vec<_>>();
        let metadata = commits(repo, &ids).await?;
        (ids, count, metadata)
    } else {
        let limit = format!("--max-count={}", page.size);
        let offset = format!("--skip={}", page.offset());
        let options = [&limit[..], &offset[..]];
        let (ids, metadata) = if q.path.is_empty() {
            // Read the page and its commit records in one Git process. Path
            // simplification can rewrite parents, so keep that walk separate.
            let raw = walk(repo, revisions, q, &options, Walk::Commits, None).await?;
            let mut ids = Vec::new();
            let mut metadata = std::collections::HashMap::new();
            super::refs::decode_commits(&raw, repo.project_url.as_ref(), |id, commit| {
                ids.push(id.to_owned());
                metadata.insert(id.to_owned(), commit);
            })?;
            (ids, metadata)
        } else {
            let raw = walk(repo, revisions, q, &options, Walk::Ids, None).await?;
            let ids = std::str::from_utf8(&raw)
                .map_err(internal)?
                .lines()
                .map(str::to_owned)
                .collect::<Vec<_>>();
            let metadata = commits(repo, &ids).await?;
            (ids, metadata)
        };
        let total = walk(repo, revisions, q, &["--count"], Walk::Ids, None).await?;
        let count = std::str::from_utf8(&total)
            .map_err(internal)?
            .trim()
            .parse()
            .map_err(internal)?;
        (ids, count, metadata)
    };
    if q.trailers {
        list_trailers(repo, &ids, &mut metadata).await?;
    }
    if q.with_stats {
        attach_stats(repo, &ids, &mut metadata).await?;
    }
    let items = ids
        .iter()
        .map(|id| {
            metadata
                .remove(id)
                .ok_or_else(|| internal("missing commit metadata"))
        })
        .collect::<WebResult<Vec<_>>>()?;
    Ok((items, total))
}

pub(super) async fn web_commits(
    repo: &Repo,
    sha: &str,
    path: &str,
    limit: u32,
    offset: u32,
) -> WebResult<(Vec<Value>, bool)> {
    let query = HistoryQuery {
        path: path.to_owned(),
        ..HistoryQuery::default()
    };
    web_commits_filtered(repo, sha, &query, limit, offset, None).await
}

pub(super) async fn web_commits_filtered(
    repo: &Repo,
    sha: &str,
    query: &HistoryQuery,
    limit: u32,
    offset: u32,
    cursor: Option<&str>,
) -> WebResult<(Vec<Value>, bool)> {
    let revisions = Revisions::Ref(sha.to_owned());
    let follow = query.follow.unwrap_or(false) && !query.path.is_empty();
    let limit_option = format!("--max-count={}", limit + 1);
    let offset_option = format!("--skip={offset}");
    let options = [&limit_option[..], &offset_option[..]];
    let full_walk = follow || cursor.is_some();
    let prefix = full_walk.then_some(WalkPrefix {
        cursor,
        lines: offset as usize + limit as usize + 1,
    });
    let raw = walk(
        repo,
        &revisions,
        query,
        if full_walk { &[] } else { &options },
        if follow { Walk::Follow } else { Walk::Ids },
        prefix,
    )
    .await?;
    let at_limit = full_walk && raw.len() as u64 == LIST_LIMIT;
    let limit_error = || {
        WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Commit history exceeds the preview limit",
        )
    };
    let mut lines = std::str::from_utf8(&raw)
        .map_err(internal)?
        .split_inclusive('\n')
        .filter_map(|line| line.strip_suffix('\n'));
    if let Some(cursor) = cursor
        && !lines.by_ref().any(|id| id == cursor)
    {
        return if at_limit {
            Err(limit_error())
        } else {
            Ok((Vec::new(), false))
        };
    }
    let mut ids = lines
        .skip(if full_walk { offset as usize } else { 0 })
        .take(limit as usize + 1)
        .map(str::to_owned)
        .collect::<Vec<_>>();
    let next = ids.len() > limit as usize;
    if at_limit && !next {
        return Err(limit_error());
    }
    ids.truncate(limit as usize);
    let mut metadata = commits(repo, &ids).await?;
    let rows = ids
        .iter()
        .map(|id| {
            metadata
                .remove(id)
                .ok_or_else(|| internal("missing commit metadata"))
        })
        .collect::<WebResult<Vec<_>>>()?;
    Ok((rows, next))
}

#[derive(Deserialize)]
pub(super) struct SequenceQuery {
    #[serde(default, deserialize_with = "super::boolean")]
    first_parent: bool,
}
pub(super) async fn sequence(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, reference)): Path<(String, String)>,
    Query(q): Query<SequenceQuery>,
) -> WebResult<Json<Value>> {
    let (_, repo) = readable_commit_repository(&app, &headers, &id).await?;
    let sha = resolve_commit(&repo, &reference).await?;
    let mut args = vec!["rev-list", "--count"];
    if q.first_parent {
        args.push("--first-parent");
    }
    args.extend([&sha, "--"]);
    let raw = repo.read(&args, 64).await?;
    let count: u64 = std::str::from_utf8(&raw)
        .map_err(internal)?
        .trim()
        .parse()
        .map_err(internal)?;
    Ok(Json(serde_json::json!({"count":count})))
}

#[derive(Deserialize)]
pub(super) struct ContainingQuery {
    #[serde(flatten)]
    pagination: Pagination,
    #[serde(rename = "type")]
    kind: Option<String>,
}
pub(super) async fn containing(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, reference)): Path<(String, String)>,
    Query(q): Query<ContainingQuery>,
) -> WebResult<Response> {
    let (_, repo) = readable_commit_repository(&app, &headers, &id).await?;
    let page = q.pagination.validate()?;
    let sha = resolve_commit(&repo, &reference).await?;
    let mut args = vec![
        "for-each-ref",
        "--contains",
        &sha,
        "--sort=refname",
        "--format=%(refname)",
    ];
    match q.kind.as_deref().unwrap_or("all") {
        "branch" => args.push("refs/heads/"),
        "tag" => args.push("refs/tags/"),
        "all" => args.extend(["refs/heads/", "refs/tags/"]),
        _ => return Err(super::bad_request("Invalid ref type")),
    }
    let raw = repo.read(&args, crate::repository::LIST_LIMIT).await?;
    // Ref names exclude line breaks. One extra ref determines whether there is a next page.
    let mut lines = raw
        .split(|b| *b == b'\n')
        .filter(|name| !name.is_empty())
        .skip(page.offset() as usize);
    let mut result = Vec::new();
    for line in lines.by_ref().take(page.size as usize) {
        let (kind, name) = if let Some(name) = line.strip_prefix(b"refs/heads/") {
            ("branch", name)
        } else {
            (
                "tag",
                line.strip_prefix(b"refs/tags/")
                    .ok_or_else(|| internal("unexpected ref namespace"))?,
            )
        };
        result.push(serde_json::json!({"type":kind,"name":String::from_utf8_lossy(name)}));
    }
    let uri = super::repository_page_uri(&uri, &id, Some(&reference), &[("type", "all")])?;
    page.add_navigation(
        &app.origin,
        &uri,
        super::json::response(&result)?,
        None,
        u64::from(page.number) + u64::from(lines.next().is_some()),
        (page.number > 1 && !result.is_empty()).then(|| u64::from(page.number - 1)),
    )
}
