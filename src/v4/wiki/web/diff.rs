//! CE shared/wikis/diff uses the projects/diffs HAML templates and the
//! original Diff entry point. Commit metadata and patches come from Git.
use super::{
    history::{Header, Revision},
    *,
};
use crate::v4::{
    refs, review_changes,
    web_repository::stock_merge_request::{hunk_start, sha1},
};
use std::collections::VecDeque;

pub(super) const STYLESHEET: &str = r#"<link rel="stylesheet" href="/assets/page_bundles/commit_description-9e7efe20f0cef17d0606edabfad0418e9eb224aaeaa2dae32c817060fa60abcc.css">"#;

pub(super) async fn changes(
    repo: &Repo,
    revision: &Revision,
    header: &Header<'_>,
    parallel: bool,
    ignore_space: bool,
) -> WebResult<String> {
    let sha = &revision.sha;
    let commit = refs::commits(repo, std::slice::from_ref(sha))
        .await?
        .remove(sha)
        .ok_or_else(missing)?;
    let parent = commit["parent_ids"][0].as_str();
    let patch = review_changes::file_patch_for_view(repo, parent, sha, true, ignore_space).await?;
    let (files, _) = review_changes::diff_page(
        &patch,
        &crate::v4::Page {
            number: 1,
            size: u32::MAX,
        },
        false,
    )?;
    let page = &revision.page;
    let history_url = escape(header.history_url);
    let history = if page.slug.starts_with("templates/") {
        "Template history"
    } else {
        "Page history"
    };
    let actions = format!(
        r#"<a role="button" data-testid="page-history-button" class="gl-button btn btn-md btn-default" href="{history_url}"><span class="gl-button-text">{history}</span></a>"#
    );
    let body = commit["message"].as_str().and_then(|message| message.split_once("\n\n"))
        .map(|(_, text)| text.trim_end()).filter(|text| !text.is_empty())
        .map(|text| format!(r#"<pre class="commit-description gl-whitespace-pre-wrap gl-leading-normal">{}</pre>"#,escape(text)))
        .unwrap_or_default();
    let description = format!(
        r#"<div class="gl-w-full gl-text-subtle" data-testid="page-heading-description">
<div class="header-main-content"><strong>{}</strong>
<span class="gl-hidden @sm/panel:gl-inline">authored</span> {} <span>by</span>
<strong><span class="commit-author-name">{}</span></strong>{body}</div></div>"#,
        escape(commit["title"].as_str().unwrap_or_default()),
        history::time(&commit)?,
        escape(commit["author_name"].as_str().unwrap_or_default())
    );
    let mut html = header.render("Changes", &actions, &description);
    let view = if parallel { "parallel" } else { "inline" };
    let diff = format!("{}?version_id={sha}", escape(header.diff_url));
    let mut stats = Vec::new();
    let mut file = String::new();
    let (mut added, mut removed) = (0, 0);
    if let Some(change) = files
        .iter()
        .find(|f| f.new_path == page.file_path && !f.deleted_file)
    {
        let path = &page.file_path;
        let hash = sha1(path);
        let lines = lines(&change.diff, &hash, parallel, &page.format)?;
        added = change.diff.lines().filter(|l| l.starts_with('+')).count();
        removed = change.diff.lines().filter(|l| l.starts_with('-')).count();
        let (icon, color) = if change.new_file {
            ("file-addition", "success")
        } else if change.renamed_file {
            ("file-renamed", "info")
        } else {
            ("file-modified", "warning")
        };
        stats.push(json!({"href":format!("#{hash}"),"title":path,"name":path,"path":path,"icon":icon,"iconColor":color,"added":added,"removed":removed}));
        let mode = if change.a_mode == change.b_mode {
            String::new()
        } else {
            format!(
                r#"<small class="gl-mr-2 gl-text-subtle">{} → {}</small>"#,
                escape(change.a_mode),
                escape(change.b_mode)
            )
        };
        file = format!(
            include_str!("../../../../web/wiki/diff_file.html"),
            path = escape(path),
            hash = hash,
            diff = diff,
            view = view,
            lines = lines,
            mode = mode,
            clipboard = escape(&json!({"text":path,"gfm":format!("`{path}`")}).to_string()),
            added = added,
            removed = removed,
            bytes = page.content.len(),
            permalink = format_args!("{}?version_id={sha}", escape(header.page_url)),
            short = &sha[..8],
        );
    }
    html.push_str(&format!(
        include_str!("../../../../web/wiki/diff.html"),
        added = added,
        removed = removed,
        changed = stats.len(),
        stats = escape(&json!(stats).to_string()),
        file = file,
        diff = diff,
        view = view,
        whitespace = if ignore_space {
            "Show whitespace changes"
        } else {
            "Hide whitespace changes"
        },
        space = if ignore_space { "&amp;w=1" } else { "" },
        toggle = if ignore_space { "" } else { "&amp;w=1" },
        inline = if parallel { "" } else { "selected" },
        parallel = if parallel { "selected" } else { "" },
    ));
    Ok(html)
}

#[derive(Clone, Copy)]
struct Line<'a> {
    number: u64,
    kind: &'static str,
    text: &'a str,
}

fn parallel_row(html: &mut String, hash: &str, left: Option<Line<'_>>, right: Option<Line<'_>>) {
    html.push_str(r#"<tr class="line_holder parallel">"#);
    let old = left.map_or(0, |l| l.number);
    let new = right.map_or(0, |l| l.number);
    for (line, side, label) in [(left, "left", "old"), (right, "right", "new")] {
        if let Some(Line {
            kind: "match",
            text,
            ..
        }) = line
        {
            html.push_str(&format!(r#"<td class="{label}_line diff-line-num"></td><td class="line_content match {side}-side">{}</td>"#,escape(text)));
        } else if let Some(Line { number, kind, text }) = line {
            let id = match kind {
                "old" => format!("{hash}_{old}_0"),
                "new" => format!("{hash}_0_{new}"),
                _ => format!("{hash}_{old}_{new}"),
            };
            let anchor = if kind.is_empty() && side == "right" {
                String::new()
            } else {
                format!(r#" id="{id}""#)
            };
            html.push_str(&format!(r##"<td class="{label}_line diff-line-num js-avatar-container {kind}" data-linenumber="{number}"><a data-linenumber="{number}" href="#{id}"></a></td>
<td class="line_content parallel {side}-side {kind}"{anchor}><span class="line">{}</span></td>"##,escape(text)));
        } else {
            html.push_str(&format!(r#"<td class="{label}_line diff-line-num empty-cell"></td><td class="line_content parallel {side}-side"></td>"#));
        }
    }
    html.push_str("</tr>");
}

fn lines(patch: &str, hash: &str, parallel: bool, language: &str) -> WebResult<String> {
    let mut html = String::from(if parallel {
        r#"<div class="text-file"><table class="diff-wrap-lines code code-commit js-syntax-highlight">"#
    } else {
        r#"<table class="text-file diff-wrap-lines code code-commit js-syntax-highlight commit-diff">"#
    });
    let mut pending = VecDeque::new();
    let mut previous = "";
    let (mut old, mut new) = (0, 0);
    let language = escape(language);
    for line in patch.lines() {
        if html.len() > crate::repository::LIST_LIMIT as usize || pending.len() > 20000 {
            return Err(WebError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Wiki diff is too large to display",
            ));
        }
        if !line.starts_with(['-', '+', '\\']) {
            while let Some(left) = pending.pop_front() {
                parallel_row(&mut html, hash, Some(left), None);
            }
        }
        if line.starts_with("@@") {
            (old, new) = hunk_start(line).ok_or_else(|| internal("Invalid wiki hunk header"))?;
            if old <= 1 && new <= 1 {
                continue;
            }
        }
        let (kind, old_line, new_line) = match line.as_bytes().first() {
            Some(b'-') => ("old", old, 0),
            Some(b'+') => ("new", 0, new),
            Some(b' ') => ("", old, new),
            _ => {
                // CE's diff tables have fixed-width gutter cells. A hunk or
                // no-newline marker must occupy the content column.
                if parallel {
                    let marker = Line {
                        number: 0,
                        kind: "match",
                        text: line,
                    };
                    match (line.starts_with('\\'), previous) {
                        (true, "old") => pending.push_back(marker),
                        (true, "new") => {
                            parallel_row(&mut html, hash, pending.pop_front(), Some(marker))
                        }
                        _ => parallel_row(&mut html, hash, Some(marker), Some(marker)),
                    }
                } else {
                    html.push_str(&format!(r#"<tr class="line_holder match"><td class="old_line diff-line-num"></td><td class="new_line diff-line-num"></td><td class="line_content match">{}</td></tr>"#,escape(line)));
                }
                continue;
            }
        };
        previous = kind;
        let text = &line[1..];
        if parallel {
            let left = Line {
                number: old,
                kind,
                text,
            };
            let right = Line {
                number: new,
                kind,
                text,
            };
            match kind {
                "old" => pending.push_back(left),
                "new" => parallel_row(&mut html, hash, pending.pop_front(), Some(right)),
                _ => parallel_row(&mut html, hash, Some(left), Some(right)),
            }
        } else {
            let number = |n: u64| {
                if n == 0 {
                    " ".to_owned()
                } else {
                    n.to_string()
                }
            };
            let id = format!("{hash}_{old_line}_{new_line}");
            html.push_str(&format!(r##"<tr class="line_holder {kind}" id="{id}">
<td class="old_line diff-line-num {kind} js-avatar-container" data-linenumber="{old_line}"><a data-linenumber="{}" href="#{id}"></a></td>
<td class="new_line diff-line-num {kind}" data-linenumber="{new_line}"><a data-linenumber="{}" href="#{id}"></a></td>
<td class="line_content {kind}"><span class="line" data-lang="{language}">{}</span></td></tr>"##,number(old_line),number(new_line),escape(text)));
        }
        old += u64::from(kind != "new");
        new += u64::from(kind != "old");
    }
    for left in pending {
        parallel_row(&mut html, hash, Some(left), None);
    }
    html.push_str(if parallel {
        "</table></div>"
    } else {
        "</table>"
    });
    Ok(html)
}
