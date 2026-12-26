use super::{
    bad_request, files::edit, input::Input, readable_repository, refs::write, tree::resolve,
};
use crate::{
    App,
    access::{WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo, clean_path},
};
use axum::{
    Json,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Deserialize)]
pub(super) struct Range {
    version: String,
    from: String,
    to: Option<String>,
    date: Option<DateTime<Utc>>,
    trailer: Option<String>,
    branch: Option<String>,
    file: Option<String>,
    message: Option<String>,
}

async fn notes(repo: &Repo, request: &Range, head: Option<&str>) -> WebResult<String> {
    let version = semver::Version::parse(request.version.trim_start_matches('v'))
        .map_err(|_| bad_request("Invalid version"))?;
    let date = request
        .date
        .unwrap_or_else(|| std::time::SystemTime::now().into())
        .date_naive();
    let trailer = request.trailer.as_deref().unwrap_or("Changelog");
    if trailer.is_empty()
        || trailer.len() > 128
        || !trailer
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'-')
    {
        return Err(bad_request("Invalid changelog trailer"));
    }
    let from = resolve(repo, Some(&request.from)).await?;
    let to = resolve(repo, request.to.as_deref().or(head)).await?;
    let format =
        format!("--format=%H%x00%s%x00%(trailers:key={trailer},valueonly,unfold,separator=%x2C)");
    let log = repo
        .read(
            &[
                "log",
                "--max-count=15001",
                &format,
                &format!("{from}..{to}"),
                "--",
            ],
            LIST_LIMIT,
        )
        .await?;
    let log = String::from_utf8_lossy(&log);
    let mut groups = BTreeMap::<_, Vec<_>>::new();
    for (i, line) in log.lines().enumerate() {
        if i >= 15000 {
            return Err(bad_request("Changelog range exceeds 15000 commits"));
        }
        let mut fields = line.splitn(3, '\0');
        let (Some(sha), Some(title), Some(category)) =
            (fields.next(), fields.next(), fields.next())
        else {
            continue;
        };
        if !category.trim().is_empty() {
            groups
                .entry(category.trim())
                .or_default()
                .push((sha, title));
        }
    }
    let url = repo
        .project_url
        .as_ref()
        .ok_or_else(|| internal("missing project URL"))?;
    let mut notes = format!("## {version} ({date})\n");
    if groups.is_empty() {
        notes.push_str("\nNo changes.\n");
    }
    for (name, entries) in groups {
        let count = entries.len();
        let plural = if count == 1 { "" } else { "s" };
        notes.push_str(&format!("\n### {name} ({count} change{plural})\n\n"));
        for (sha, title) in entries {
            notes.push_str(&format!("- [{title}]({url}/-/commit/{sha})\n"));
        }
    }
    Ok(notes)
}

pub(super) async fn preview(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Range>,
) -> WebResult<Json<Value>> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    Ok(Json(json!({"notes":notes(&repo,&q,None).await?})))
}

pub(super) async fn create(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Input(q): Input<Range>,
) -> WebResult<Json<u16>> {
    let (project, repo, _) = write::writable(&app, &headers, &id).await?;
    let branch = q.branch.as_deref().unwrap_or(&project.default_branch);
    let full = write::new_name(&repo, "refs/heads/", branch).await?;
    let head = repo.commit(Some(&full)).await?.ok_or_else(missing)?;
    let mut content = notes(&repo, &q, Some(&head)).await?;
    let path = q.file.unwrap_or_else(|| "CHANGELOG.md".into());
    clean_path(&path)?;
    let previous = repo
        .output(&["cat-file", "blob", &format!("{head}:{path}")], LIST_LIMIT)
        .await?;
    if let Some(bytes) = &previous {
        let text =
            std::str::from_utf8(bytes).map_err(|_| bad_request("Expected a UTF-8 changelog"))?;
        content.push('\n');
        content.push_str(text);
    }
    let change = edit::WebChange {
        branch,
        start: branch,
        path,
        message: q
            .message
            .unwrap_or_else(|| format!("Add changelog for version {}", q.version)),
        content: Some(content),
        expected: None,
    };
    edit::save_changelog(
        &app,
        &headers,
        &project.api_id.to_string(),
        change,
        &head,
        previous.is_some(),
    )
    .await?;
    Ok(Json(StatusCode::OK.as_u16()))
}
