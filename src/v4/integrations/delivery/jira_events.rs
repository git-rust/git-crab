//! CE creates Jira cross-references separately from ordinary tracker probes.
//! Reuse the durable queue, but never send Jira a GitLab webhook document.
use super::super::{
    Configured,
    jira::{Client, Links, Mention},
};
use super::{Delivery, Progress};
use crate::{App, access::Permission, issue_closures};
use anyhow::{Context, Result};
use pulldown_cmark::{Event, Parser, Tag, TagEnd};
use serde_json::Value;
use sqlx::PgConnection;

const LIMIT: usize = 100;

#[derive(Debug, PartialEq)]
struct Action<'a> {
    key: String,
    title: &'a str,
    url: String,
    kind: &'static str,
    branch: Option<&'a str>,
    close: Option<&'a str>,
}

fn text<'a>(data: &'a Value, field: &str) -> &'a str {
    data[field].as_str().unwrap_or_default()
}

fn sha(value: &Value) -> Option<&str> {
    value.as_str().filter(|s| {
        s.len() == 40 && s.bytes().all(|b| b.is_ascii_hexdigit()) && s.bytes().any(|b| b != b'0')
    })
}

// Number each candidate only within its text node. Existing #123 references
// must not select a Jira key with the same ordinal.
fn references(links: &Links, source: &str, keys: &mut Vec<(String, bool)>) {
    let mut skip = 0;
    for event in Parser::new(source) {
        if keys.len() >= LIMIT {
            break;
        }
        match event {
            Event::Start(Tag::CodeBlock(_) | Tag::Link { .. } | Tag::Image { .. }) => skip += 1,
            Event::End(TagEnd::CodeBlock | TagEnd::Link | TagEnd::Image) => skip -= 1,
            Event::Text(node) if skip == 0 => {
                let mut clause = String::new();
                let mut offset = 0;
                let mut candidates = Vec::new();
                for (whole, key) in links.references(&node).take(LIMIT - keys.len()) {
                    clause.push_str(&node[offset..whole.start()].replace('#', " "));
                    candidates.push(key);
                    clause.push_str(&format!("#{}", candidates.len()));
                    offset = whole.end();
                }
                if candidates.is_empty() {
                    continue;
                }
                let closing = issue_closures::references(&clause);
                for (idx, key) in candidates.into_iter().enumerate() {
                    let closes = closing.contains(&(idx as i64 + 1));
                    if let Some((_, prev)) = keys.iter_mut().find(|(k, _)| k == key) {
                        *prev |= closes;
                    } else {
                        keys.push((key.to_owned(), closes));
                    }
                }
            }
            _ => {}
        }
    }
}

fn actions<'a>(
    links: &Links,
    event: &str,
    data: &'a Value,
    project: &str,
    merge_messages: &[u8],
) -> Vec<Action<'a>> {
    let mut result = Vec::new();
    let default = text(&data["project"], "default_branch");
    if event == "push" {
        let Some(branch) = text(data, "ref").strip_prefix("refs/heads/") else {
            return result;
        };
        if sha(&data["after"]).is_none() {
            return result;
        }
        for commit in data["commits"].as_array().into_iter().flatten() {
            if result.len() >= LIMIT {
                break;
            }
            let Some(rev) = sha(&commit["id"]) else {
                continue;
            };
            let mut keys = Vec::new();
            references(links, text(commit, "message"), &mut keys);
            for (key, closes) in keys.into_iter().take(LIMIT - result.len()) {
                result.push(Action {
                    key,
                    title: text(commit, "title"),
                    url: format!("{project}/-/commit/{rev}"),
                    kind: "commit",
                    branch: Some(branch),
                    close: (closes && branch == default).then_some(rev),
                });
            }
        }
        return result;
    }
    let a = &data["object_attributes"];
    if a["confidential"] == true
        || a["internal"] == true
        || a["system"] == true
        || data["issue"]["confidential"] == true
    {
        return result;
    }
    let action = text(a, "action");
    let (kind, url, branch, sha_to_close) = match event {
        "merge_request" | "issue" if matches!(action, "open" | "update" | "merge") => {
            let Some(iid) = a["iid"].as_i64() else {
                return result;
            };
            if event == "issue" {
                ("issue", format!("{project}/-/issues/{iid}"), None, None)
            } else {
                let rev = if action == "merge" && text(a, "target_branch") == default {
                    sha(&a["squash_commit_sha"])
                        .or_else(|| sha(&a["merge_commit_sha"]))
                        .or_else(|| sha(&a["last_commit"]["id"]))
                } else {
                    None
                };
                (
                    "merge request",
                    format!("{project}/-/merge_requests/{iid}"),
                    a["source_branch"].as_str(),
                    rev,
                )
            }
        }
        "note" if matches!(action, "create" | "update") => {
            let Some(url) = a["url"]
                .as_str()
                .filter(|v| v.starts_with(&format!("{project}/-/")))
            else {
                return result;
            };
            ("note", url.to_owned(), None, None)
        }
        _ => return result,
    };
    let mut keys = Vec::new();
    let mut previous = Vec::new();
    let fields: &[&str] = if event == "note" {
        &["note"]
    } else {
        &["title", "description"]
    };
    for &field in fields {
        // Note webhooks contain the new body only. Like CE, consider
        // all current keys. The Jira client checks for an earlier link.
        if action == "update" && event != "note" {
            let change = &data["changes"][field];
            if change.is_null() {
                continue;
            }
            references(links, text(change, "previous"), &mut previous);
        }
        references(links, text(a, field), &mut keys);
    }
    if sha_to_close.is_some() {
        for message in merge_messages.split(|b| *b == 0) {
            if keys.len() >= LIMIT {
                break;
            }
            references(links, &String::from_utf8_lossy(message), &mut keys);
        }
    }
    let title = if kind == "note" {
        text(a, "note").lines().next().unwrap_or_default()
    } else {
        text(a, "title")
    };
    for (key, closes) in keys {
        if previous.iter().any(|(old, _)| old == &key) {
            continue;
        }
        let close = sha_to_close.filter(|_| closes);
        if action == "merge" && close.is_none() {
            continue;
        }
        result.push(Action {
            key,
            title,
            url: url.clone(),
            kind,
            branch,
            close,
        });
    }
    result
}

// A retry may outlive the text that authorized the cross-reference. Check
// the saved revision before contacting Jira, including the first attempt
// when another delivery held up the queue. Never replay a superseded title
// or comment. A new mention gets its own event and its own retry cursor.
pub(super) async fn current_source(
    db: &mut PgConnection,
    delivery: &Delivery,
) -> sqlx::Result<bool> {
    let a = &delivery.payload["object_attributes"];
    let id = a["id"].as_i64();
    let project = delivery.project_id;
    let query = match delivery.event_type.as_str() {
        "push" => return Ok(true),
        "issue" | "confidential_issue" => sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM forge_issues
              WHERE project_id=$1 AND id=$2 AND iid=$3 AND confidential=$6
                AND title=$4 AND description=$5)",
        )
        .bind(project)
        .bind(id)
        .bind(a["iid"].as_i64())
        .bind(text(a, "title"))
        .bind(text(a, "description"))
        .bind(delivery.event_type == "confidential_issue"),
        "merge_request" => sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM reviews
              WHERE project_id=$1 AND api_id=$2 AND iid=$3 AND title=$4 AND description=$5
                AND source_branch=$6 AND target_branch=$7)",
        )
        .bind(project)
        .bind(id)
        .bind(a["iid"].as_i64())
        .bind(text(a, "title"))
        .bind(text(a, "description"))
        .bind(text(a, "source_branch"))
        .bind(text(a, "target_branch")),
        "note" => {
            let query = match text(a, "noteable_type") {
                "Issue" => sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM issue_notes n JOIN forge_issues i ON i.id=n.issue_id
                      WHERE i.id=$1 AND i.project_id=$2 AND n.id=$3 AND n.body=$4
                        AND NOT n.internal AND NOT i.confidential)",
                )
                .bind(a["noteable_id"].as_i64()),
                "MergeRequest" => sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM review_comments n JOIN reviews r ON r.id=n.review_id
                      WHERE r.api_id=$1 AND r.project_id=$2 AND n.id=$3 AND n.body=$4)",
                )
                .bind(a["noteable_id"].as_i64()),
                "Commit" => sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM commit_comments
                      WHERE commit_sha=$1 AND project_id=$2 AND id=$3 AND body=$4)",
                )
                .bind(sha(&a["commit_id"])),
                _ => return Ok(false),
            };
            query.bind(project).bind(id).bind(text(a, "note"))
        }
        _ => return Ok(false),
    };
    query.fetch_one(db).await
}

// The source branch can disappear at merge time. Use the same immutable
// range as local issue closures, plus any generated merge or squash commit.
// The messages stay on the server and never enter a webhook or Jira payload.
async fn merged_messages(
    app: &App,
    db: &mut PgConnection,
    delivery: &Delivery,
    author: &str,
    permission: Permission,
) -> Result<Vec<u8>> {
    let data = &delivery.payload;
    let a = &data["object_attributes"];
    if delivery.event_type != "merge_request"
        || text(a, "action") != "merge"
        || text(a, "target_branch") != text(&data["project"], "default_branch")
    {
        return Ok(Vec::new());
    }
    let id: uuid::Uuid =
        sqlx::query_scalar("SELECT id FROM reviews WHERE project_id=$1 AND api_id=$2")
            .bind(delivery.project_id)
            .bind(a["id"].as_i64())
            .fetch_one(db)
            .await?;
    let repo = crate::repository::Repo::authorized(
        app,
        author.to_owned(),
        delivery.project_id,
        permission,
    )
    .map_err(|error| anyhow::anyhow!(error.1))?;
    let prefix = format!("refs/forge/merged/{id}");
    let range = format!("{prefix}/base..{prefix}/head");
    let mut args = vec![
        "log",
        "--no-show-signature",
        "-z",
        "--format=%B",
        "--extended-regexp",
        "--regexp-ignore-case",
        "--grep=(clos|fix|resolv|implement)",
        &range,
    ];
    args.extend(sha(&a["merge_commit_sha"]));
    args.extend(sha(&a["squash_commit_sha"]));
    args.push("--");
    repo.read(&args, crate::repository::LIST_LIMIT)
        .await
        .map_err(|error| anyhow::anyhow!(error.1))
}

pub(super) async fn send(
    app: &App,
    db: &mut PgConnection,
    config: &Configured,
    delivery: &Delivery,
) -> Result<Progress> {
    let (project, event, data, index) = (
        delivery.project_id,
        delivery.event_type.as_str(),
        &delivery.payload,
        delivery.channel_index,
    );
    let path = text(&data["project"], "path_with_namespace");
    let url = app.origin.join(path)?;
    // A group can supply several competing trackers. Only the tracker
    // selected by the project's renderer may receive cross-references.
    let selected:Option<String>=sqlx::query_scalar("SELECT slug FROM integration_sources($1,NULL) WHERE active AND slug=ANY($2) ORDER BY id LIMIT 1")
        .bind(project).bind(super::super::tracker::SLUGS).fetch_optional(&mut *db).await?;
    if selected.as_deref() != Some("jira") {
        return Ok(Progress::Done);
    }
    let a = &data["object_attributes"];
    // For notes the hook's user is always the original author. CE attributes
    // references added by a later edit to that editor. Never fall back to
    // the author's grant after the editor lost access or was demoted.
    let edited_note = event == "note" && text(a, "action") == "update";
    let (actor, actor_id) = if edited_note {
        (None, a["updated_by_id"].as_i64())
    } else if event == "push" {
        (Some(text(data, "user_username")), data["user_id"].as_i64())
    } else {
        (
            Some(text(&data["user"], "username")),
            data["user"]["id"].as_i64(),
        )
    };
    // An event may have waited while its author was removed or the project transferred.
    let actor: Option<(String, String, String)> = sqlx::query_as(
        "SELECT pa.role,pa.actor,coalesce(a.display_name,pa.actor) FROM project_access pa
        JOIN accounts a ON a.username=pa.actor JOIN forge_projects p ON p.id=pa.id
        WHERE pa.id=$1 AND ($2::text IS NULL OR pa.actor=$2) AND a.api_id=$3 AND p.owner || '/' || p.name=$4
          AND NOT p.archived AND p.deletion_marked_at IS NULL",
    )
    .bind(project)
    .bind(actor)
    .bind(actor_id)
    .bind(path)
    .fetch_optional(&mut *db)
    .await?;
    let Some((role, author, name)) = actor else {
        return Ok(Progress::Done);
    };
    let Ok(permission) = Permission::from_role(&role) else {
        return Ok(Progress::Done);
    };
    let edits_other_note = edited_note && actor_id != a["author_id"].as_i64();
    if permission < Permission::Read
        || (edits_other_note && permission < Permission::Maintain)
        || (matches!(event, "push" | "merge_request") && permission < Permission::Write)
        || !current_source(db, delivery).await?
    {
        return Ok(Progress::Done);
    }
    let links = Links::new(&config.properties)?;
    let messages = merged_messages(app, db, delivery, &author, permission).await?;
    let planned = actions(&links, event, data, url.as_str(), &messages);
    let index = usize::try_from(index)?;
    let Some(action) = planned.get(index) else {
        return Ok(Progress::Done);
    };
    let mut client = Client::new(&config.properties, &config.events)?;
    if let Some(cursor) = &delivery.jira_progress {
        client.progress = serde_json::from_value(cursor.clone())?;
    }
    let icon = app.origin.join("favicon.ico")?;
    let more = index + 1 < planned.len();
    let outcome = if let Some(rev) = action.close.filter(|_| {
        config.properties["jira_issue_transition_automatic"] == true
            || !text(&config.properties, "jira_issue_transition_id")
                .trim()
                .is_empty()
    }) {
        client
            .close(
                &app.webhook_remote,
                &action.key,
                rev,
                &format!("{url}/-/commit/{rev}"),
                icon.as_str(),
            )
            .await
    } else {
        let profile = app.origin.join(&author)?;
        let mut branch = url.clone();
        let link = if let Some(name) = action.branch {
            branch
                .path_segments_mut()
                .ok()
                .context("missing branch path")?
                .extend(["-", "tree", name]);
            Some((name, branch.as_str()))
        } else {
            None
        };
        let project_name = format!(
            "{} / {}",
            text(&data["project"], "namespace"),
            text(&data["project"], "name")
        );
        client
            .mention(
                &app.webhook_remote,
                &action.key,
                Mention {
                    kind: action.kind,
                    title: action.title,
                    url: &action.url,
                    author: &name,
                    author_url: profile.as_str(),
                    project: &project_name,
                    project_url: url.as_str(),
                    branch: link,
                    icon: icon.as_str(),
                },
            )
            .await
    };
    if outcome.is_err() {
        sqlx::query("UPDATE integration_deliveries SET jira_progress=$2 WHERE id=$1")
            .bind(delivery.id)
            .bind(serde_json::to_value(client.progress)?)
            .execute(db)
            .await?;
    }
    Ok(delivery.progress(outcome.is_ok().then_some(200), more))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn commits_close_only_on_default_and_ignore_markdown_links_and_code() {
        let links = Links::new(&json!({"url":"https://jira.invalid"})).unwrap();
        let rev = "a".repeat(40);
        let mut push = json!({"project":{"default_branch":"main"},"ref":"refs/heads/main","after":rev,"commits":[
            {"id":rev,"title":"Fixes APP-12","message":"Fixes APP-12, APP-14\n\nAlso APP-12 APP-9. `APP-11` [APP-3](https://tracker.invalid)"}
        ]});
        let plan = actions(&links, "push", &push, "https://forge.invalid/a/b", &[]);
        assert_eq!(
            plan.iter()
                .map(|a| (a.key.as_str(), a.close.is_some()))
                .collect::<Vec<_>>(),
            [("APP-12", true), ("APP-14", true), ("APP-9", false)]
        );
        push["ref"] = json!("refs/heads/dev");
        assert!(
            actions(&links, "push", &push, "https://forge.invalid/a/b", &[])
                .iter()
                .all(|a| a.close.is_none())
        );
    }

    #[test]
    fn changes_ignore_existing_references_and_private_comments() {
        let links = Links::new(&json!({"url":"https://jira.invalid"})).unwrap();
        let mut event = json!({"object_attributes":{"title":"APP-1 APP-3","action":"update","iid":4},"changes":{"title":{"previous":"APP-1"}}});
        let plan = actions(
            &links,
            "merge_request",
            &event,
            "https://forge.invalid/a/b",
            &[],
        );
        assert_eq!(plan.len(), 1);
        assert_eq!(plan[0].key, "APP-3");
        event["object_attributes"] = json!({"internal":true,"action":"create","note":"APP-4","url":"https://forge.invalid/a/b/-/issues/1#note_10"});
        assert!(actions(&links, "note", &event, "https://forge.invalid/a/b", &[]).is_empty());
    }
}
