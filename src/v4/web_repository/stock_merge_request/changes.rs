use super::{View, stock_shell};
use crate::{
    App,
    access::{WebResult, internal, missing},
    reviews::versions::Snapshot,
    v4::{
        Page,
        review_changes::{self, Diff},
    },
    web::escape,
};
use axum::{
    extract::Query,
    http::{Uri, header},
    response::{IntoResponse, Response},
};
use ring::digest::{SHA1_FOR_LEGACY_USE_ONLY, digest};
use serde::Deserialize;
use serde_json::{Value, json};
use std::fmt::Write as _;

const CHUNKS: [&str; 4] = [
    "/assets/webpack/10582.69be9aaa.chunk.js",
    "/assets/webpack/21510.fbb71774.chunk.js",
    "/assets/webpack/23711.5b6e6fc4.chunk.js",
    "/assets/webpack/40870.99ad6912.chunk.js",
];
const FILE_LIMIT: u32 = 100;
const RENDERED_LINE_LIMIT: usize = 6_000;
const RENDERED_PATCH_BYTES: usize = 1024 * 1024;

pub(super) fn enabled(app: &App) -> bool {
    app.stock_ce_assets
        .as_ref()
        .is_some_and(|assets| CHUNKS.iter().all(|asset| assets.contains(asset)))
}

pub(super) fn supports_query(uri: &Uri) -> bool {
    url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).all(|(key, value)| {
        value.is_empty()
            || match key.as_ref() {
                "diff_id" | "start_sha" | "commit_id" | "version_page" | "skip_old_path"
                | "skip_new_path" => false,
                "w" => matches!(value.as_ref(), "0" | "1"),
                "view" => matches!(value.as_ref(), "inline" | "parallel"),
                "full" => value == "false" || value == "0",
                _ => true,
            }
    })
}

fn may_start_review(view: &View) -> bool {
    !view.repo.actor.is_empty()
        && view.state.state == "open"
        && view.state.archive.is_none()
        && view.state.revisions.is_some()
}

#[derive(Clone, Copy, Default)]
pub(in crate::v4::web_repository) struct DiffOptions {
    pub parallel: bool,
    pub ignore_space: bool,
}

impl DiffOptions {
    pub fn from_uri(uri: &Uri) -> Self {
        let mut options = Self::default();
        for (key, value) in url::form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes())
        {
            match key.as_ref() {
                "view" => options.parallel = value == "parallel",
                "w" | "ignore_whitespace_changes" => {
                    options.ignore_space = matches!(value.as_ref(), "1" | "true")
                }
                _ => {}
            }
        }
        options
    }

    pub fn view(self) -> &'static str {
        if self.parallel { "parallel" } else { "inline" }
    }
    pub fn stream(self, path: &str) -> String {
        let mut path = path.to_owned();
        if self.parallel || self.ignore_space {
            path.push(if path.contains('?') { '&' } else { '?' });
            path.push_str(&format!(
                "view={}&w={}",
                self.view(),
                u8::from(self.ignore_space)
            ));
        }
        path
    }
}

pub(super) fn mount(view: &View, writable: bool, options: DiffOptions) -> String {
    let path = &view.path;
    let can_comment = writable && may_start_review(view);
    let preview = format!(
        "/{}/-/preview_markdown?target_id={}&target_type=MergeRequest",
        view.project_path, view.row.iid
    );
    let data = escape(&json!({
        "reload_stream_url":options.stream(&format!("{path}/diffs_stream")),
        "diffs_stats_endpoint":format!("{path}/diffs_stats"),
        "diff_files_endpoint":format!("{path}/diff_files_metadata"),
        "diff_file_endpoint":format!("{path}/diff_file"),
        "should_sort_metadata_files":true,"show_whitespace":!options.ignore_space,"diff_view_type":options.view(),
        "lazy":true,"file_by_file_mode":false,"mr_path":path,"project_path":view.project_path,
        "project_name":view.project.display_name,"source_branch":view.row.source_branch,
        "iid":view.row.iid,"code_review_enabled":false,"user_permissions":{"can_create_note":can_comment},
        "discussions_endpoint":format!("{path}/discussions.json"),"noteable_type":"MergeRequest",
        "preview_markdown_endpoint":preview,
    }).to_string());
    let line_comment = if can_comment {
        let icons = stock_shell::SPRITE_ICONS;
        format!(
            r#"<button type="button" class="rd-new-discussion-toggle has-tooltip" aria-label="Add comment" data-new-discussion-toggle data-click="newDiscussion" data-testid="new_discussion_toggle" hidden><svg class="s12 gl-icon"><use href="{icons}#comment"></use></svg></button>"#
        )
    } else {
        String::new()
    };
    format!(
        r#"<article aria-label="Changes view" class="rd-app" data-rapid-diffs="true" data-app-data="{data}">
  <header class="rd-app-header" aria-label="View controls">
    <div class="rd-app-file-browser-toggle"><div data-file-browser-toggle></div></div>
    <div data-after-browser-toggle></div><div class="rd-app-settings"><div data-view-settings></div></div>
  </header>
  <div class="rd-app-body">
    <div class="rd-app-sidebar" data-file-browser></div>
    <section class="rd-app-content" aria-label="Diff files">
      <div class="rd-app-diffs-list">
        <div data-commit-widget></div>{line_comment}
        <div class="rd-app-content-header" data-hidden-files-warning></div><div class="rd-app-diffs-list-loading-overlay" data-diffs-overlay></div>
        <div class="flash-container" data-diffs-list-alert></div><div data-diffs-list></div><div data-file-by-file-navigation></div>
        <div class="rd-app-diffs-loading" data-list-loading hidden><div class="gl-spinner" role="status" aria-label="Loading"></div></div>
      </div>
    </section>
  </div>
</article>"#
    )
}

pub(in crate::v4) fn sha1(value: &str) -> String {
    data_encoding::HEXLOWER.encode(digest(&SHA1_FOR_LEGACY_USE_ONLY, value.as_bytes()).as_ref())
}

pub(in crate::v4::web_repository) fn counts(file: &Diff<'_>) -> (usize, usize) {
    let mut added = 0;
    let mut removed = 0;
    for line in file.diff.lines() {
        added += usize::from(line.starts_with('+'));
        removed += usize::from(line.starts_with('-'));
    }
    (added, removed)
}

fn code_review_id(file: &Diff<'_>) -> String {
    let identifier = file_identifier(file);
    sha1(&format!("{identifier}-{}", file.new_oid))
}

fn file_identifier(file: &Diff<'_>) -> String {
    format!(
        "{}-{}-{}-{}",
        file.new_path, file.new_file, file.deleted_file, file.renamed_file
    )
}

pub(in crate::v4::web_repository) fn file_metadata(file: &Diff<'_>) -> Value {
    let (added, removed) = counts(file);
    json!({
        "added_lines":added,"removed_lines":removed,"new_path":file.new_path,"old_path":file.old_path,
        "new_file":file.new_file,"deleted_file":file.deleted_file,"submodule":file.a_mode=="160000" || file.b_mode=="160000",
        "conflict_type":null,"file_identifier_hash":sha1(&file_identifier(file)),"file_hash":sha1(&file.new_path),
        "code_review_id":code_review_id(file),
    })
}

fn first_page(bytes: &[u8]) -> WebResult<(Vec<Diff<'_>>, u64)> {
    review_changes::diff_page(
        bytes,
        &Page {
            number: 1,
            size: FILE_LIMIT,
        },
        false,
    )
}

impl View {
    pub(super) async fn changes_files(&self, app: &App) -> WebResult<Value> {
        let bytes = review_changes::review_diff(app, &self.repo, self.row.id, &self.state).await?;
        let (files, _) = first_page(&bytes)?;
        Ok(json!({"diff_files":files.iter().map(file_metadata).collect::<Vec<_>>()}))
    }

    pub(super) async fn changes_stats(&self, app: &App) -> WebResult<Value> {
        let bytes = review_changes::review_diff(app, &self.repo, self.row.id, &self.state).await?;
        let (files, total) = first_page(&bytes)?;
        let (added, removed) = files
            .iter()
            .map(counts)
            .fold((0, 0), |(a, b), (c, d)| (a + c, b + d));
        let mut stats = json!({"diffs_stats":{"added_lines":added,"removed_lines":removed,
            "diffs_count":files.len(),"real_size":total.to_string()},"has_encoded_file_paths":false});
        if total > u64::from(FILE_LIMIT) {
            stats["overflow"] = json!({"visible_count":files.len(),"email_path":format!("{}.patch",self.path),"diff_path":format!("{}.diff",self.path)});
        }
        Ok(stats)
    }

    pub(super) async fn changes_html(
        &self,
        app: &App,
        uri: &Uri,
        one: bool,
    ) -> WebResult<Response> {
        let Query(query) = Query::<FilesQuery>::try_from_uri(uri)
            .map_err(|_| crate::v4::bad_request("Invalid change selection"))?;
        let options = DiffOptions::from_uri(uri);
        let bytes = review_changes::review_diff_for_view(
            app,
            &self.repo,
            self.row.id,
            &self.state,
            options.ignore_space,
        )
        .await?;
        let (mut files, _) = first_page(&bytes)?;
        if one {
            let (Some(old), Some(new)) = (query.old_path.as_deref(), query.new_path.as_deref())
            else {
                return Err(missing());
            };
            files.retain(|file| file.old_path == old && file.new_path == new);
            if files.is_empty() {
                return Err(missing());
            }
        }
        let mut refs = crate::reviews::versions::current(&app.db, self.row.id, &self.state).await?;
        if refs.is_none()
            && self.state.archive.is_none()
            && let Some(tips) = self.state.revisions.as_ref()
        {
            refs = review_changes::common_ancestor(&self.repo, tips)
                .await?
                .map(|base_sha| Snapshot {
                    base_sha,
                    start_sha: tips.base.clone(),
                    head_sha: tips.head.clone(),
                });
        }
        let source = self.source(app).await?;
        let can_comment = if may_start_review(self) && refs.is_some() {
            sqlx::query_scalar(
                "SELECT NOT archived AND deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(namespace_id) FROM forge_projects WHERE id=$1",
            )
            .bind(self.project.id)
            .fetch_one(&app.db)
            .await
            .map_err(internal)?
        } else {
            false
        };
        let mut html = String::new();
        let mut line_budget = RENDERED_LINE_LIMIT;
        let mut byte_budget = RENDERED_PATCH_BYTES;
        for file in files.iter().skip(query.offset.unwrap_or_default()) {
            let link = match (&refs, file.deleted_file) {
                (Some(refs), true) => Some(self.branch_url(
                    app,
                    &self.project_path,
                    "blob",
                    &format!("{}/{}", refs.base_sha, file.old_path),
                )?),
                (Some(refs), false) => source
                    .as_deref()
                    .map(|path| {
                        self.branch_url(
                            app,
                            path,
                            "blob",
                            &format!("{}/{}", refs.head_sha, file.new_path),
                        )
                    })
                    .transpose()?,
                (None, _) => None,
            };
            let lines = file.diff.lines().take(line_budget + 1).count();
            let within_budget = lines <= line_budget && file.diff.len() <= byte_budget;
            if within_budget {
                line_budget -= lines;
                byte_budget -= file.diff.len();
            }
            write_file(
                &mut html,
                file,
                link.as_deref(),
                refs.as_ref(),
                within_budget,
                can_comment,
                options.parallel,
            )?;
        }
        if files.is_empty() {
            html.push_str(r#"<div class="gl-empty-state" data-testid="rapid-diffs-empty-state"><h2>No changes</h2></div>"#);
        }
        Ok((
            [
                (header::CONTENT_TYPE, "text/html; charset=utf-8"),
                (header::CACHE_CONTROL, "private, no-store"),
                (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
                (
                    header::CONTENT_SECURITY_POLICY,
                    "default-src 'none'; frame-ancestors 'none'",
                ),
            ],
            html,
        )
            .into_response())
    }
}

#[derive(Deserialize)]
struct FilesQuery {
    old_path: Option<String>,
    new_path: Option<String>,
    offset: Option<usize>,
}

pub(in crate::v4::web_repository) fn write_file(
    html: &mut String,
    file: &Diff<'_>,
    link: Option<&str>,
    refs: Option<&Snapshot>,
    within_budget: bool,
    can_comment: bool,
    parallel: bool,
) -> WebResult<()> {
    let title = if file.renamed_file {
        format!("{} → {}", escape(&file.old_path), escape(&file.new_path))
    } else {
        escape(&file.new_path)
    };
    let title = match link {
        Some(link) => format!(
            r#"<a class="rd-diff-file-link" target="_blank" rel="noopener" href="{}">{title}</a>"#,
            escape(link)
        ),
        None => title,
    };
    let (added, removed) = counts(file);
    let code_review_id = code_review_id(file);
    let hash = sha1(&file.new_path);
    let short = &hash[..9];
    let is_text = file.diff.starts_with("@@ ") && within_budget;
    let file_data = escape(
        &json!({
            "viewer":if !is_text {"no_preview"} else if parallel {"text_parallel"} else {"text_inline"},"old_path":file.old_path,
            "new_path":file.new_path,"code_review_id":code_review_id,
            "diff_refs":refs,
        })
        .to_string(),
    );
    let icons = stock_shell::SPRITE_ICONS;
    write!(html,r#"<diff-file class="rd-diff-file-component" data-code-review-id="{code_review_id}" data-file-data="{file_data}" data-testid="rd-diff-file" id="{hash}">
  <article aria-labelledby="{short}-heading" class="rd-diff-file">
    <div class="rd-diff-file-header-sticky"><header aria-label="Diff file controls" class="rd-diff-file-header" data-testid="rd-diff-file-header">
      <div class="rd-diff-file-toggle">
        <button class="gl-button btn btn-icon btn-sm btn-default btn-default-tertiary rd-diff-file-toggle-button" title="Hide file contents" data-opened data-click="toggleFile" aria-label="Hide file contents" aria-expanded="true" type="button"><svg class="s16 gl-icon"><use href="{icons}#chevron-down"></use></svg></button>
        <button class="gl-button btn btn-icon btn-sm btn-default btn-default-tertiary rd-diff-file-toggle-button" title="Show file contents" data-closed data-click="toggleFile" aria-label="Show file contents" aria-expanded="false" type="button"><svg class="s16 gl-icon"><use href="{icons}#chevron-right"></use></svg></button>
      </div>
      <div class="rd-diff-file-header-main"><h2 class="rd-diff-file-title" id="{short}-heading">{title}</h2></div>
      <div class="rd-diff-file-info"><div class="rd-diff-file-stats" data-testid="rd-diff-file-stats">"#).map_err(internal)?;
    if added > 0 {
        write!(html, r#"<span class="rd-stats-added">+{added}</span>"#).map_err(internal)?;
    }
    if removed > 0 {
        write!(html, r#"<span class="rd-stats-removed">−{removed}</span>"#).map_err(internal)?;
    }
    html.push_str("</div>");
    if can_comment {
        write!(html,r#"<button type="button" class="gl-button btn btn-icon btn-sm btn-default btn-default-tertiary rd-file-comment-toggle has-tooltip" data-click="fileComment" data-testid="comment-files-button" title="Comment on this file" aria-label="Comment on this file" aria-disabled="true" disabled><svg class="s16 gl-icon"><use href="{icons}#comment"></use></svg></button>"#).map_err(internal)?;
    } else {
        // The adapter still expects a file-comment mount when comments are unavailable.
        html.push_str(r#"<button type="button" data-click="fileComment" hidden tabindex="-1" disabled></button>"#);
    }
    html.push_str(r#"</div></header></div><details class="rd-diff-file-details" data-file-body open><summary></summary>
      <div class="flash-container rd-diff-file-error"></div><div class="rd-diff-file-discussions" data-file-discussions></div><div class="rd-diff-file-body" data-testid="rd-diff-file-body">"#);
    if is_text {
        html.push_str(r#"<table class="rd-text-view-root code-syntax-highlight-theme"><thead class="gl-sr-only"><tr><th scope="col">Original line number</th><th scope="col">Diff line number</th><th scope="col">Diff line</th></tr></thead><tbody class="rd-text-view-content">"#);
        if parallel {
            write_parallel(html, short, &file.diff)?;
        } else {
            write_lines(html, short, &file.diff)?;
        }
        html.push_str("</tbody></table>");
    } else {
        let label = if !within_budget {
            "Diff is too large to display"
        } else if file.diff.starts_with("Binary files ") {
            "Binary file"
        } else {
            "No content changes"
        };
        write!(html, r#"<div class="rd-no-preview">{label}</div>"#).map_err(internal)?;
    }
    html.push_str("</div></details></article><diff-file-mounted></diff-file-mounted></diff-file>");
    Ok(())
}

fn write_lines(html: &mut String, hash: &str, text: &str) -> WebResult<()> {
    let (mut old, mut new) = (0, 0);
    for line in text.lines() {
        let (Some(prefix), body) = (line.as_bytes().first(), line.get(1..).unwrap_or_default())
        else {
            continue;
        };
        if *prefix == b'@' {
            (old, new) = hunk_start(line).ok_or_else(|| internal("Invalid Git hunk header"))?;
            if old > 1 || new > 1 {
                write!(html,r#"<tr class="rd-hunk-header rd-hunk-header-inline" data-hunk-header><td class="rd-hunk-header-buttons" colspan="2"></td><td class="rd-hunk-header-content">{}</td></tr>"#,escape(line)).map_err(internal)?;
            }
            continue;
        }
        let (old_num, new_num, change, line_key) = match *prefix {
            b'+' => {
                let n = new;
                new += 1;
                (0, n, "added", format!("A{n}"))
            }
            b'-' => {
                let n = old;
                old += 1;
                (n, 0, "removed", n.to_string())
            }
            b' ' => {
                let positions = (old, new);
                old += 1;
                new += 1;
                (positions.0, positions.1, "", positions.0.to_string())
            }
            b'\\' => {
                write!(html,r#"<tr class="rd-hunk-lines rd-hunk-lines-inline"><td colspan="3" class="rd-line-content" data-change="meta"><pre class="rd-line-text">{}</pre></td></tr>"#,escape(line)).map_err(internal)?;
                continue;
            }
            _ => continue,
        };
        let id = format!("line_{hash}_{line_key}");
        write!(html,r#"<tr class="rd-hunk-lines rd-hunk-lines-inline" data-hunk-lines data-testid="hunk-lines-inline" id="{id}">"#).map_err(internal)?;
        write_line_number(html, "old", old_num, change, &id)?;
        write_line_number(html, "new", new_num, change, &id)?;
        write!(html,r#"<td class="rd-line-content" data-change="{change}" data-gfm-source="true"><pre class="rd-line-text"><span class="line">{}</span></pre></td></tr>"#,escape(body)).map_err(internal)?;
    }
    Ok(())
}

// CE's ParallelHunkComponent pairs adjacent removal and addition runs by
// index. A missing side is an empty cell, not a new numbered context line.
fn write_parallel(html: &mut String, hash: &str, text: &str) -> WebResult<()> {
    let (mut old, mut new) = (0, 0);
    let mut lines = text.lines().peekable();
    while let Some(line) = lines.peek().copied() {
        if line.starts_with("@@ ") {
            lines.next();
            (old, new) = hunk_start(line).ok_or_else(|| internal("Invalid Git hunk header"))?;
            if old > 1 || new > 1 {
                write!(html,r#"<tr class="rd-hunk-header rd-hunk-header-parallel" data-hunk-header><td class="rd-hunk-header-buttons"></td><td class="rd-hunk-header-content" colspan="3">{}</td></tr>"#,escape(line)).map_err(internal)?;
            }
            continue;
        }
        let (left, right) = if line.starts_with(['-', '+']) {
            let mut removed = Vec::new();
            let mut added = Vec::new();
            while let Some(line) = lines.next_if(|line| line.starts_with(['-', '+'])) {
                let (cells, change) = if line.starts_with('-') {
                    (&mut removed, "removed")
                } else {
                    (&mut added, "added")
                };
                cells.push((&line[1..], change));
            }
            (removed, added)
        } else {
            lines.next();
            if let Some(body) = line.strip_prefix(' ') {
                (vec![(body, "")], vec![(body, "")])
            } else if line.starts_with('\\') {
                write!(html,r#"<tr class="rd-hunk-lines rd-hunk-lines-parallel"><td colspan="4" class="rd-line-content" data-change="meta"><pre class="rd-line-text">{}</pre></td></tr>"#,escape(line)).map_err(internal)?;
                continue;
            } else {
                continue;
            }
        };
        for index in 0..left.len().max(right.len()) {
            let key = if index < left.len() {
                old.to_string()
            } else {
                format!("A{new}")
            };
            let id = format!("line_{hash}_{key}");
            write!(html,r#"<tr class="rd-hunk-lines rd-hunk-lines-parallel" data-hunk-lines data-testid="hunk-lines-parallel" id="{id}">"#).map_err(internal)?;
            for (side, number, entry) in [
                ("old", &mut old, left.get(index)),
                ("new", &mut new, right.get(index)),
            ] {
                if let Some((body, change)) = entry {
                    write_line_number(html, side, *number, change, &id)?;
                    *number += 1;
                    write!(html,r#"<td class="rd-line-content" data-change="{change}" data-position="{side}" data-gfm-source="true"><pre class="rd-line-text"><span class="line">{}</span></pre></td>"#,escape(body)).map_err(internal)?;
                } else {
                    write_line_number(html, side, 0, "", &id)?;
                    write!(html,r#"<td class="rd-line-content rd-line-number-empty" data-position="{side}" data-gfm-source="true"></td>"#).map_err(internal)?;
                }
            }
            html.push_str("</tr>");
        }
    }
    Ok(())
}

pub(in crate::v4) fn hunk_start(line: &str) -> Option<(u64, u64)> {
    let mut fields = line.strip_prefix("@@ -")?.split_whitespace();
    let old = fields.next()?.split(',').next()?.parse().ok()?;
    let new = fields
        .next()?
        .strip_prefix('+')?
        .split(',')
        .next()?
        .parse()
        .ok()?;
    Some((old, new))
}

fn write_line_number(
    html: &mut String,
    side: &str,
    number: u64,
    change: &str,
    id: &str,
) -> WebResult<()> {
    if number > 0 {
        write!(html,r##"<td class="rd-line-number" data-change="{change}" data-position="{side}"><a class="rd-line-link" data-line-number="{number}" aria-label="{number}" href="#{id}"></a></td>"##)
    } else {
        write!(html,r#"<td class="rd-line-number rd-line-number-empty" data-change="{change}" data-position="{side}"></td>"#)
    }.map_err(internal)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parallel_hunks_pair_replacements_and_preserve_line_numbers() {
        let mut html = String::new();
        write_parallel(
            &mut html,
            "file",
            "@@ -10,3 +20,4 @@\n before\n-old\n+new\n+<extra>\n after\n",
        )
        .unwrap();
        let rows: Vec<_> = html
            .split("data-testid=\"hunk-lines-parallel\"")
            .skip(1)
            .collect();
        assert_eq!(rows.len(), 4);
        assert!(rows[1].contains(">old<") && rows[1].contains(">new<"));
        assert!(rows[2].contains("rd-line-number-empty") && rows[2].contains("&lt;extra&gt;"));
        assert!(
            rows[3].contains("data-line-number=\"12\"")
                && rows[3].contains("data-line-number=\"23\"")
        );
    }

    #[test]
    fn stream_options_preserve_the_revision_query() {
        let uri = Uri::from_static("/diffs?view=parallel&w=1");
        assert!(supports_query(&uri));
        assert_eq!(
            DiffOptions::from_uri(&uri).stream("/diffs_stream?from=a&to=b"),
            "/diffs_stream?from=a&to=b&view=parallel&w=1"
        );
        assert_eq!(
            DiffOptions::default().stream("/diffs_stream"),
            "/diffs_stream"
        );
    }
}
