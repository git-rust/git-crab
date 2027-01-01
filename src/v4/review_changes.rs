use super::{
    Page, Pagination, archived_reviews, history, merge_request_access,
    merge_requests::{revision_context, revision_context_for_project},
    readable_repository,
};
use crate::{
    App,
    access::{WebError, WebResult, internal, missing},
    projects::git,
    repository::{LIST_LIMIT, Repo},
    reviews::{Revisions, Status},
};
use axum::{
    extract::{OriginalUri, Path, Query, State},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

pub(super) async fn commits(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let page = pagination.validate()?;
    let (repo, review, status) = revision_context(&app, &headers, &id, iid).await?;
    let (rows, total) = commit_rows(&app, &repo, review, &status, &page).await?;
    page.response(&app.origin, &uri, rows, total)
}

pub(super) async fn commit_rows(
    app: &App,
    repo: &Repo,
    review: Uuid,
    status: &Status,
    page: &Page,
) -> WebResult<(Vec<Value>, u64)> {
    if status.archive.is_some() {
        let rows = archived_reviews::commits(&app.db, review).await?;
        let total = rows.len() as u64;
        let mut rows = page.slice(rows);
        if let Some(base) = &repo.project_url {
            for commit in &mut rows {
                let sha = commit["id"]
                    .as_str()
                    .ok_or_else(|| internal("missing archived commit ID"))?;
                commit["web_url"] = format!("{base}/-/commit/{sha}").into();
            }
        }
        return Ok((rows, total));
    }
    let tips = status
        .revisions
        .as_ref()
        .ok_or(WebError(StatusCode::CONFLICT, "A merge branch is missing"))?;
    let range = history::Revisions::Ref(format!("{}..{}", tips.base, tips.head));
    history::page_for(repo, &range, &Default::default(), page).await
}

async fn patch(
    repo: &Repo,
    tips: &Revisions,
    metadata: bool,
    ignore_space: bool,
) -> WebResult<Vec<u8>> {
    let base = common_ancestor(repo, tips).await?.ok_or(WebError(
        StatusCode::CONFLICT,
        "Branches have no common ancestor",
    ))?;
    file_patch_for_view(repo, Some(&base), &tips.head, metadata, ignore_space).await
}

pub(crate) async fn common_ancestor(repo: &Repo, tips: &Revisions) -> WebResult<Option<String>> {
    let (status, base) = repo
        .run(git(), &["merge-base", &tips.base, &tips.head], 128)
        .await?;
    if status.code() == Some(1) {
        return Ok(None);
    }
    if !status.success() {
        return Err(internal("git merge-base failed"));
    }
    Ok(Some(
        std::str::from_utf8(&base)
            .map_err(internal)?
            .trim()
            .to_owned(),
    ))
}

pub(super) async fn file_patch(
    repo: &Repo,
    base: Option<&str>,
    head: &str,
    metadata: bool,
) -> WebResult<Vec<u8>> {
    file_patch_for_view(repo, base, head, metadata, false).await
}

pub(super) async fn file_patch_for_view(
    repo: &Repo,
    base: Option<&str>,
    head: &str,
    metadata: bool,
    ignore_space: bool,
) -> WebResult<Vec<u8>> {
    let mut args = if base.is_some() {
        vec!["diff"]
    } else {
        vec!["diff-tree", "--root", "-r", "--no-commit-id"]
    };
    args.extend([
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--submodule=short",
        "--find-renames",
        "--patch",
    ]);
    // Both CE raw-diff endpoints use binary notices. Format-patch is the
    // separate download that contains reconstructible binary payloads.
    if metadata {
        args.extend(["--raw", "-z", "--no-abbrev"]);
    } else {
        args.push("--full-index");
    }
    if ignore_space {
        args.push("--ignore-all-space");
    }
    args.extend(base);
    args.extend([head, "--"]);
    repo.read(&args, LIST_LIMIT).await
}

pub(super) async fn raw(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid)): Path<(String, i64)>,
) -> WebResult<Response> {
    web_download(&app, &headers, &id, iid, false).await
}

pub(crate) async fn web_download(
    app: &App,
    headers: &HeaderMap,
    project: &str,
    iid: i64,
    email: bool,
) -> WebResult<Response> {
    let (repo, review, status) = revision_context(app, headers, project, iid).await?;
    download(app, repo, review, status, email).await
}

pub(crate) async fn anonymous_web_download(
    app: &App,
    headers: &HeaderMap,
    owner: &str,
    name: &str,
    iid: i64,
    email: bool,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(app, headers, &format!("{owner}/{name}")).await?;
    if !repo.actor.is_empty() || project.owner != owner || project.name != name {
        return Err(missing());
    }
    {
        let mut db = app.db.acquire().await.map_err(internal)?;
        if !merge_request_access::anonymous_public_access(&mut db, project.id).await? {
            return Err(missing());
        }
    }
    let (repo, review, status) = revision_context_for_project(app, project.id, repo, iid).await?;
    download(app, repo, review, status, email).await
}

async fn download(
    app: &App,
    repo: Repo,
    review: Uuid,
    status: Status,
    email: bool,
) -> WebResult<Response> {
    let bytes = if email {
        let tips = status.revisions.as_ref().ok_or(WebError(
            StatusCode::CONFLICT,
            "Commit history is unavailable for this merge request",
        ))?;
        if status.archive.is_some() {
            for sha in [&tips.base, &tips.head] {
                if repo
                    .output(&["cat-file", "-e", &format!("{sha}^{{commit}}")], 128)
                    .await?
                    .is_none()
                {
                    return Err(WebError(
                        StatusCode::CONFLICT,
                        "Commit objects are unavailable in this snapshot",
                    ));
                }
            }
        }
        let range = format!("{}..{}", tips.base, tips.head);
        repo.read(
            &[
                "format-patch",
                "--stdout",
                "--signature=GitLab",
                "--no-color",
                "--no-ext-diff",
                "--binary",
                &range,
                "--",
            ],
            LIST_LIMIT,
        )
        .await?
    } else if status.archive.is_some() {
        let data = archived_reviews::bytes(&app.db, review)
            .await?
            .ok_or(WebError(
                StatusCode::CONFLICT,
                "Historical diff unavailable in this snapshot",
            ))?;
        archived_raw_patch(&data)?
    } else {
        let tips = status
            .revisions
            .ok_or(WebError(StatusCode::CONFLICT, "A merge branch is missing"))?;
        patch(&repo, &tips, false, false).await?
    };
    Ok((
        [
            (header::CONTENT_TYPE, "text/plain; charset=utf-8"),
            (header::CACHE_CONTROL, "private, no-store"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        bytes,
    )
        .into_response())
}

#[derive(Deserialize)]
pub(super) struct DiffQuery {
    #[serde(flatten)]
    pagination: Pagination,
    #[serde(default, deserialize_with = "super::boolean")]
    unidiff: bool,
}

#[derive(Serialize)]
pub(super) struct Diff<'a> {
    pub(super) old_path: std::borrow::Cow<'a, str>,
    pub(super) new_path: std::borrow::Cow<'a, str>,
    pub(super) a_mode: &'a str,
    pub(super) b_mode: &'a str,
    #[serde(skip)]
    pub(super) new_oid: &'a str,
    pub(super) new_file: bool,
    pub(super) deleted_file: bool,
    pub(super) renamed_file: bool,
    generated_file: Option<bool>,
    collapsed: bool,
    too_large: bool,
    pub(super) diff: String,
}

fn patch_sections(bytes: &[u8]) -> Vec<&[u8]> {
    let mut sections = Vec::new();
    let mut start = 0;
    let mut offset = 0;
    for line in bytes.split_inclusive(|b| *b == b'\n') {
        if offset > 0 && line.starts_with(b"diff --git ") {
            sections.push(&bytes[start..offset]);
            start = offset;
        }
        offset += line.len();
    }
    if offset > start {
        sections.push(&bytes[start..]);
    }
    sections
}

fn append_full_index(result: &mut Vec<u8>, section: &[u8], old: &[u8], new: &[u8]) {
    for line in section.split_inclusive(|byte| *byte == b'\n') {
        if let Some(index) = line.strip_prefix(b"index ") {
            let end = index
                .iter()
                .position(|byte| byte.is_ascii_whitespace())
                .unwrap_or(index.len());
            result.extend_from_slice(b"index ");
            result.extend_from_slice(old);
            result.extend_from_slice(b"..");
            result.extend_from_slice(new);
            result.extend_from_slice(&index[end..]);
        } else {
            result.extend_from_slice(line);
        }
    }
}

fn archived_raw_patch(bytes: &[u8]) -> WebResult<Vec<u8>> {
    const ZERO: &[u8] = b"0000000000000000000000000000000000000000";
    if bytes.is_empty() {
        return Ok(Vec::new());
    }
    let invalid = || internal("invalid historical diff");
    let patch = archived_reviews::patch_only(bytes)?;
    // Historical snapshots include full blob IDs in the raw metadata, even
    // when the patch half used abbreviated indices.
    let mut records = bytes[..bytes.len() - patch.len() - 2].split(|byte| *byte == 0);
    let mut sections = patch_sections(patch).into_iter();
    let mut result = Vec::with_capacity(patch.len());
    while let Some(header) = records.next() {
        let mut fields = header
            .strip_prefix(b":")
            .ok_or_else(invalid)?
            .split(|byte| *byte == b' ');
        let old = fields.nth(2).ok_or_else(invalid)?;
        let new = fields.next().ok_or_else(invalid)?;
        let status = fields
            .next()
            .and_then(|field| field.first())
            .copied()
            .ok_or_else(invalid)?;
        records.next().ok_or_else(invalid)?;
        if matches!(status, b'R' | b'C') {
            records.next().ok_or_else(invalid)?;
        }
        let section = sections.next().ok_or_else(invalid)?;
        if status == b'T' {
            append_full_index(&mut result, section, old, ZERO);
            append_full_index(&mut result, sections.next().ok_or_else(invalid)?, ZERO, new);
        } else {
            append_full_index(&mut result, section, old, new);
        }
    }
    if sections.next().is_some() {
        return Err(invalid());
    }
    Ok(result)
}

pub(super) fn changed_lines(bytes: &[u8]) -> WebResult<(usize, usize)> {
    if bytes.is_empty() {
        return Ok((0, 0));
    }
    let patch = crate::v4::archived_reviews::patch_only(bytes)?;
    let mut in_hunk = false;
    let mut added = 0;
    let mut removed = 0;
    for line in patch.split(|byte| *byte == b'\n') {
        if line.starts_with(b"diff --git ") {
            in_hunk = false;
        } else if line.starts_with(b"@@ ") {
            in_hunk = true;
        } else if in_hunk {
            added += usize::from(line.starts_with(b"+"));
            removed += usize::from(line.starts_with(b"-"));
        }
    }
    Ok((added, removed))
}

fn diff_body(section: &[u8], old: &str, new: &str, unidiff: bool) -> String {
    let mut offset = 0;
    let mut old_path = format!("a/{old}");
    let mut new_path = format!("b/{new}");
    for line in section.split_inclusive(|b| *b == b'\n') {
        if line.starts_with(b"new file mode ") {
            old_path = "/dev/null".into();
        } else if line.starts_with(b"deleted file mode ") {
            new_path = "/dev/null".into();
        } else if line.starts_with(b"Binary files ") || line.starts_with(b"GIT binary patch") {
            // Older snapshots stored the binary payload. CE's per-file view uses a notice.
            return format!("Binary files {old_path} and {new_path} differ\n");
        } else if line.starts_with(b"@@ ") {
            let hunk = String::from_utf8_lossy(&section[offset..]);
            return if unidiff {
                format!("--- {old_path}\n+++ {new_path}\n{hunk}")
            } else {
                hunk.into_owned()
            };
        }
        offset += line.len();
    }
    String::new()
}

pub(super) fn diff_page<'a>(
    bytes: &'a [u8],
    page: &super::Page,
    unidiff: bool,
) -> WebResult<(Vec<Diff<'a>>, u64)> {
    if bytes.is_empty() {
        return Ok((vec![], 0));
    }
    let invalid = || internal("invalid git diff record");
    // Raw path fields end at the double NUL. Only actual patch headers can begin
    // with 'diff --git ' at column zero; Git prefixes all hunk content.
    let end = bytes
        .windows(2)
        .position(|b| b == [0, 0])
        .ok_or_else(invalid)?;
    let mut raw = bytes[..end].split(|b| *b == 0);
    let mut sections = patch_sections(&bytes[end + 2..]).into_iter();
    let mut items = Vec::new();
    let mut index = 0;
    while let Some(record) = raw.next() {
        let header = std::str::from_utf8(record)
            .map_err(internal)?
            .strip_prefix(':')
            .ok_or_else(invalid)?;
        let mut fields = header.split(' ');
        let a_mode = fields.next().ok_or_else(invalid)?;
        let b_mode = fields.next().ok_or_else(invalid)?;
        let new_oid = fields.nth(1).ok_or_else(invalid)?;
        let status = fields
            .next()
            .and_then(|s| s.as_bytes().first())
            .copied()
            .ok_or_else(invalid)?;
        let old = raw.next().ok_or_else(invalid)?;
        let new = if status == b'R' {
            raw.next().ok_or_else(invalid)?
        } else {
            old
        };
        let first = sections.next().ok_or_else(invalid)?;
        // A Git type change (e.g. regular file to symlink) prints a deletion
        // followed by a creation while reporting one raw record.
        let second = if status == b'T' {
            Some(sections.next().ok_or_else(invalid)?)
        } else {
            None
        };
        if index >= page.offset() && items.len() < page.size as usize {
            let old_path = String::from_utf8_lossy(old);
            let new_path = String::from_utf8_lossy(new);
            let mut diff = diff_body(first, &old_path, &new_path, unidiff);
            if let Some(part) = second {
                diff.push_str(&diff_body(part, &old_path, &new_path, unidiff));
            }
            items.push(Diff {
                old_path,
                new_path,
                a_mode: if a_mode == "000000" { "0" } else { a_mode },
                b_mode: if b_mode == "000000" { "0" } else { b_mode },
                new_oid,
                new_file: status == b'A',
                deleted_file: status == b'D',
                renamed_file: status == b'R',
                generated_file: Some(false),
                collapsed: false,
                too_large: false,
                diff,
            });
        }
        index += 1;
    }
    if sections.next().is_some() {
        return Err(invalid());
    }
    Ok((items, index))
}

pub(super) fn repository_diff_page<'a>(
    bytes: &'a [u8],
    page: &super::Page,
    unidiff: bool,
) -> WebResult<(Vec<Diff<'a>>, u64)> {
    let (mut items, total) = diff_page(bytes, page, unidiff)?;
    // CE leaves generated_file unclassified on commit and repository compare reads.
    for item in &mut items {
        item.generated_file = None;
    }
    Ok((items, total))
}

pub(super) async fn review_diff(
    app: &App,
    repo: &Repo,
    review: uuid::Uuid,
    status: &crate::reviews::Status,
) -> WebResult<Vec<u8>> {
    review_diff_for_view(app, repo, review, status, false).await
}

pub(super) async fn review_diff_for_view(
    app: &App,
    repo: &Repo,
    review: uuid::Uuid,
    status: &crate::reviews::Status,
    ignore_space: bool,
) -> WebResult<Vec<u8>> {
    if status.archive.is_some() {
        archived_reviews::bytes(&app.db, review)
            .await?
            .ok_or(WebError(
                StatusCode::CONFLICT,
                "Historical diff unavailable in this snapshot",
            ))
    } else if let Some(snapshot) =
        crate::reviews::versions::current(&app.db, review, status).await?
    {
        file_patch_for_view(
            repo,
            Some(&snapshot.base_sha),
            &snapshot.head_sha,
            true,
            ignore_space,
        )
        .await
    } else {
        let tips = status
            .revisions
            .as_ref()
            .ok_or(WebError(StatusCode::CONFLICT, "A merge branch is missing"))?;
        patch(repo, tips, true, ignore_space).await
    }
}

pub(super) async fn diffs(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(query): Query<DiffQuery>,
) -> WebResult<Response> {
    let page = query.pagination.validate()?;
    let actor = super::viewer(&app, &headers).await?;
    let project = super::readable_project(&app, &actor, &id, true)
        .await
        .map_err(super::project_error)?;
    let (project, repo) = super::open_repository(&app, actor, project)?;
    let row = super::merge_requests::find_row(&app, project.id, iid)
        .await
        .map_err(|error| match error.0 {
            StatusCode::NOT_FOUND => super::issues::item_missing(),
            _ => error,
        })?;
    let status = row.status(&app, &repo).await?;
    let bytes = review_diff(&app, &repo, row.id, &status).await?;
    let (items, total) = diff_page(&bytes, &page, query.unidiff)?;
    page.response(&app.origin, &uri, items, total)
}

pub(super) async fn first_parent(repo: &Repo, sha: &str) -> WebResult<Option<String>> {
    let parents = repo
        .read(
            &[
                "show",
                "--no-patch",
                "--no-show-signature",
                "--format=%P",
                sha,
                "--",
            ],
            1024 * 1024,
        )
        .await?;
    Ok(std::str::from_utf8(&parents)
        .map_err(internal)?
        .split_whitespace()
        .next()
        .map(str::to_owned))
}

pub(super) async fn commit_diff(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, reference)): Path<(String, String)>,
    Query(query): Query<DiffQuery>,
) -> WebResult<Response> {
    let page = query.pagination.validate()?;
    let (_, repo) = super::readable_commit_repository(&app, &headers, &id).await?;
    let sha = super::tree::resolve_commit(&repo, &reference).await?;
    let base = first_parent(&repo, &sha).await?;
    let bytes = file_patch(&repo, base.as_deref(), &sha, true).await?;
    let (items, total) = repository_diff_page(&bytes, &page, query.unidiff)?;
    let uri = super::repository_page_uri(&uri, &id, Some(&reference), &[("unidiff", "false")])?;
    page.response(&app.origin, &uri, items, total)
}

pub(super) fn commit_line<'a>(
    bytes: &'a [u8],
    path: &str,
    line: i32,
    new: bool,
) -> WebResult<Option<(i64, i64, Diff<'a>)>> {
    let page = super::Page {
        number: 1,
        size: u32::MAX,
    };
    let (files, _) = diff_page(bytes, &page, false)?;
    Ok(files.into_iter().find_map(|file| {
        if matches!(file.new_path, std::borrow::Cow::Borrowed(_)) && file.new_path == path {
            line_positions(&file.diff, (!new).then_some(line), new.then_some(line))
                .map(|(old, new)| (old, new, file))
        } else {
            None
        }
    }))
}

pub(super) fn contains_position(
    bytes: &[u8],
    position: &crate::diff_position::Position,
) -> WebResult<bool> {
    let page = super::Page {
        number: 1,
        size: u32::MAX,
    };
    let (files, _) = diff_page(bytes, &page, false)?;
    Ok(files.iter().any(|file| {
        matches!(file.old_path, std::borrow::Cow::Borrowed(_))
            && matches!(file.new_path, std::borrow::Cow::Borrowed(_))
            && file.old_path == position.old_path
            && file.new_path == position.new_path
            && (position.on_file()
                || line_positions(&file.diff, position.old_line, position.new_line).is_some())
    }))
}

fn line_positions(diff: &str, old: Option<i32>, new: Option<i32>) -> Option<(i64, i64)> {
    let start = |range: &str, prefix: char| -> Option<i64> {
        range.strip_prefix(prefix)?.split(',').next()?.parse().ok()
    };
    let mut counters = None;
    for line in diff.lines() {
        if let Some(header) = line.strip_prefix("@@ ") {
            let mut fields = header.split_whitespace();
            counters = fields
                .next()
                .and_then(|s| start(s, '-'))
                .zip(fields.next().and_then(|s| start(s, '+')));
            continue;
        }
        let Some((a, b)) = counters.as_mut() else {
            continue;
        };
        let (old_side, new_side) = match line.as_bytes().first() {
            Some(b'+') => (false, true),
            Some(b'-') => (true, false),
            Some(b' ') => (true, true),
            _ => continue,
        };
        if (old_side.then_some(*a), new_side.then_some(*b))
            == (old.map(i64::from), new.map(i64::from))
        {
            return Some((*a, *b));
        }
        *a += i64::from(old_side);
        *b += i64::from(new_side);
    }
    None
}
