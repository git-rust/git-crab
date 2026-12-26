//! projects/commit/show and Rapid Diffs endpoints for one immutable Git commit.
pub(super) mod change;
use super::stock_merge_request::changes::DiffOptions;
use super::{refs, review_changes, stock_compare, stock_shell};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    repository::Repo,
    reviews::versions::Snapshot,
    v4::{Project, bad_request, commit_comments, lifecycle},
    web::escape,
};
use axum::{
    Json,
    extract::Query,
    http::{HeaderMap, Uri},
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};

async fn can_comment(app: &App, repo: &Repo) -> WebResult<bool> {
    Ok(!repo.actor.is_empty()
        && lifecycle::is_writable(&mut *app.db.acquire().await.map_err(internal)?, repo.id).await?)
}

pub(super) async fn endpoint(
    app: &App,
    project: &Project,
    repo: &Repo,
    sha: &str,
    operation: &str,
    uri: &Uri,
) -> WebResult<Response> {
    match operation {
        "merge_requests.json" => {
            let rows: Vec<(i64,String)> =sqlx::query_as(
                "SELECT r.iid,r.title FROM reviews r WHERE r.project_id=$1
                 AND forge_merge_requests_available($1,$2)
                 AND EXISTS(SELECT FROM review_diff_versions d WHERE d.review_id=r.id AND d.head_commit_sha=$3)
                 ORDER BY r.iid DESC LIMIT 100"
            ).bind(project.id).bind(&repo.actor).bind(sha).fetch_all(&app.db).await.map_err(internal)?;
            Ok(Json(rows.into_iter().map(|(iid,title)|json!({"iid":iid,"title":title,"path":format!("/{}/{}/-/merge_requests/{iid}",project.owner,project.name)})).collect::<Vec<_>>()).into_response())
        }
        "discussions" => commit_comments::discussions(app, repo, sha).await,
        "diff_files_metadata" | "diffs_stats" | "diffs_stream" | "diff_file" => {
            let Query(mut params) = Query::<stock_compare::Params>::try_from_uri(uri)
                .map_err(|_| bad_request("Invalid diff parameters"))?;
            params.options = DiffOptions::from_uri(uri);
            let parent = review_changes::first_parent(repo, sha).await?;
            let patch = review_changes::file_patch_for_view(
                repo,
                parent.as_deref(),
                sha,
                true,
                params.options.ignore_space,
            )
            .await?;
            let base_sha = parent.unwrap_or_else(|| "0".repeat(40));
            let tips = Snapshot {
                start_sha: base_sha.clone(),
                base_sha,
                head_sha: sha.to_owned(),
            };
            stock_compare::diff_response(repo, project, &tips, operation, &params, &patch)
        }
        _ => Err(missing()),
    }
}

pub(super) async fn page(
    app: &App,
    headers: &HeaderMap,
    project: &Project,
    repo: &Repo,
    sha: String,
    uri: &Uri,
) -> WebResult<Response> {
    let commit = refs::commits(repo, std::slice::from_ref(&sha))
        .await?
        .remove(&sha)
        .ok_or_else(missing)?;
    let full = format!("{}/{}", project.owner, project.name);
    let path = format!("/{full}/-/commit/{sha}");
    let writable = can_comment(app, repo).await?;
    let options = DiffOptions::from_uri(uri);
    let data = json!({
        "diffs_stream_url":options.stream(&format!("{path}/diffs_stream")),"reload_stream_url":options.stream(&format!("{path}/diffs_stream")),
        "diffs_stats_endpoint":format!("{path}/diffs_stats"),"diff_files_endpoint":format!("{path}/diff_files_metadata"),
        "diff_file_endpoint":format!("{path}/diff_file"),"should_sort_metadata_files":false,"show_whitespace":!options.ignore_space,
        "diff_view_type":options.view(),"linked_file_data":null,
        "lazy":true,"initial_file":null,"file_by_file_mode":false,"user_permissions":{"can_create_note":writable},
        "discussions_endpoint":format!("{path}/discussions"),"noteable_type":"Commit",
        "preview_markdown_endpoint":format!("/{full}/-/preview_markdown?target_type=Blob"),
        "register_path":"/users/sign_up?redirect_to_referer=yes","sign_in_path":"/users/sign_in?redirect_to_referer=yes",
        "report_abuse_path":"/-/abuse_reports/add_category","markdown_docs_path":"/help/user/markdown.md"
    });
    let field = |key: &str| commit[key].as_str().unwrap_or_default();
    let title = field("title");
    let description = field("message")
        .split_once("\n\n")
        .map(|(_, text)| text.trim_end())
        .filter(|text| !text.is_empty())
        .map(|text| format!(r#"<pre class="commit-description">{}</pre>"#, escape(text)))
        .unwrap_or_default();
    let parents = commit["parent_ids"].as_array().ok_or_else(missing)?;
    let links = parents
        .iter()
        .filter_map(Value::as_str)
        .map(|id| {
            format!(
                r#"<a class="commit-sha" href="/{}/-/commit/{id}">{}</a>"#,
                escape(&full),
                &id[..8]
            )
        })
        .collect::<String>();
    let can_change = writable && repo.permission >= Permission::Write && !parents.is_empty();
    let modals = if can_change {
        change::modals(project, &sha, false)
    } else {
        String::new()
    };
    let body = format!(
        include_str!("../../../web/commit.html"),
        full = escape(&full),
        sha = sha,
        short = &sha[..8],
        date = escape(field("authored_date")),
        title = escape(title),
        description = description,
        author = escape(field("author_name")),
        can_change = can_change,
        modals = modals,
        can_tag = writable && repo.permission >= Permission::Write,
        parent_label = if parents.len() == 1 {
            "parent"
        } else {
            "parents"
        },
        parents = links,
        app_data = escape(&data.to_string()),
        line_comment = if writable {
            r#"<button aria-label="Add comment" class="rd-new-discussion-toggle has-tooltip" data-click="newDiscussion" data-new-discussion-toggle="" data-testid="new_discussion_toggle" hidden="true" title="Add a comment to this line"><svg class="s12" data-testid="comment-icon"><use href="/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg#comment"></use></svg></button>"#
        } else {
            ""
        }
    );
    let assets = format!(
        concat!(
            r#"<link rel="stylesheet" href="/assets/page_bundles/commit_description-9e7efe20f0cef17d0606edabfad0418e9eb224aaeaa2dae32c817060fa60abcc.css">"#,
            r#"<link rel="stylesheet" href="/assets/page_bundles/commit_rapid_diffs-af0b6f4e6f2def8be42ee3fba8a010ca1fb90686b4e1ccb3fda6266194719470.css">"#,
            r#"<link rel="stylesheet" href="/assets/page_bundles/merge_requests-ece81a74836a4653ed448e6791eba24225da26d46b9fc5b71a9f115e8df0c853.css">"#,
            r#"<link rel="stylesheet" href="/assets/page_bundles/notes_shared-80d039cfdb92eed90319ba1bdbb1dabaf7bc8b543e73f33d4220f670654a1546.css">"#,
            r#"<link rel="stylesheet" href="/assets/page_bundles/pipelines-970352b2949b9e2c3b07b26ab60ad7b8f672fa113f6346079a05fa2984a79f34.css">"#,
            r#"<link rel="stylesheet" href="/assets/page_bundles/rapid_diffs-08dae6fc2ee22ac05fb15c507f46a6e521bbd56c99ab64487b0ecd72271014da.css">"#,
            "{}"
        ),
        stock_shell::scripts(&["pages.projects.commit.show"])
    );
    stock_shell::render(
        app,
        project,
        &repo.actor,
        stock_shell::Page {
            lang: crate::sessions::page_locale(headers),
            active: "commits",
            body: &body,
            assets: &assets,
            id: "projects:commit:show",
            type_id: &sha,
            title,
            reference: Some((&sha, "commits")),
            globals: None,
        },
    )
    .await
}
