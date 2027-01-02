//! GitLab CE 19.6 project issue slash commands. The identity, integration,
// membership, and issue locks live through the resulting write and events.
use super::{Context, ephemeral, private};
use crate::{
    App,
    access::{Permission, internal},
    v4::{
        input::WriteResult,
        issue_discussions::{self, NoteDestination, WriteNote},
        issues::{self, Issue, NewIssue},
    },
};
use axum::response::Response;
use serde_json::{Value, json};
use sqlx::{Postgres, Transaction};

pub(super) const NOT_FOUND: &str =
    "404 not found! GitCrab couldn't find what you were looking for! :boom:";

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Action<'a> {
    New(&'a str, &'a str),
    Search(&'a str),
    Show(i64),
    Comment(i64, &'a str),
    Close(i64),
}

pub(super) fn parse(text: &str) -> Option<Action<'_>> {
    let (kind, rest) = text.split_once(char::is_whitespace)?;
    if kind != "issue" {
        return None;
    }
    let (verb, value) = rest.trim_start().split_once(char::is_whitespace)?;
    let value = value.trim_start();
    match verb {
        "new" | "create" => {
            let (title, description) = value.split_once('\n').unwrap_or((value, ""));
            Some(Action::New(
                title.trim_end(),
                description.trim_start_matches(['\r', '\n']).trim_end(),
            ))
        }
        "search" if !value.is_empty() => Some(Action::Search(value.lines().next()?)),
        "show" | "comment" | "close" => {
            let id = value.strip_prefix('#').unwrap_or(value);
            let digits = id.bytes().take_while(u8::is_ascii_digit).count();
            if digits == 0 {
                return None;
            }
            let iid = id[..digits].parse().unwrap_or(-1);
            Some(match verb {
                "comment" => Action::Comment(iid, id[digits..].trim()),
                "close" => Action::Close(iid),
                _ => Action::Show(iid),
            })
        }
        _ => None,
    }
}

// SlackMarkdownSanitizer strips link delimiters from user-controlled fields.
pub(super) fn strip(text: &str) -> String {
    text.replace(['<', '>', '[', ']', '|'], "")
}
fn status(closed: bool) -> (&'static str, &'static str) {
    if closed {
        ("Closed", "#d22852")
    } else {
        ("Open", "#38ae67")
    }
}

pub(super) async fn execute(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    ctx: &Context,
    account: i64,
    action: Action<'_>,
) -> WriteResult<Response> {
    let project = &ctx.project;
    let url = format!("{}{}/{}", app.origin, project.owner, project.name);
    let name = strip(&format!(
        "{} / {}",
        project.namespace_full_name, project.display_name
    ));
    let project_link = format!("<{url}|{name}>");
    let user_link = |user: &str| format!("<{}{user}|@{user}>", app.origin);
    ctx.lock_issue_membership(tx).await?;
    let iid = match action {
        Action::New(title, description) => {
            let item =
                issues::create_locked(app, tx, ctx, NewIssue::text(title, description)).await?;
            let iid = item.iid;
            let text = format!(
                "I created an issue on {}'s behalf: *<{url}/-/work_items/{iid}|#{iid}>* in {project_link}",
                user_link(&ctx.actor)
            );
            return Ok(private(
                json!({"status":200,"response_type":"in_channel","text":text}),
            ));
        }
        Action::Search(query) => {
            let rows: Vec<(i64, String, bool)> = sqlx::query_as(
                "SELECT iid,title,is_closed FROM forge_readable_issues($1,$2)
                WHERE strpos(lower(title),lower($3))>0 ORDER BY created_at DESC,id DESC LIMIT 5",
            )
            .bind(&ctx.actor)
            .bind(project.id)
            .bind(query)
            .fetch_all(&mut **tx)
            .await
            .map_err(internal)?;
            let text = match rows.len() {
                0 => return Ok(ephemeral(NOT_FOUND)),
                1 => "Here is the only issue I found:".to_owned(),
                5 => "Here are the first 5 issues I found:".to_owned(),
                n => format!("Here are the {n} issues I found:"),
            };
            let attachments=rows.into_iter().map(|(iid,title,closed)|{
                let title=strip(&title);
                let (state,color)=status(closed);
                json!({"color":color,"fallback":format!("#{iid} {title}"),
                 "text":format!("<{url}/-/work_items/{iid}|#{iid}> · {title} ({state})"),"mrkdwn_in":["text"]})
            }).collect::<Vec<_>>();
            return Ok(private(
                json!({"status":200,"response_type":"ephemeral","text":text,"attachments":attachments}),
            ));
        }
        Action::Close(_) if ctx.permission < Permission::Plan => {
            return Err(issues::forbidden().into());
        }
        Action::Show(iid) | Action::Comment(iid, _) | Action::Close(iid) => iid,
    };
    if !matches!(action, Action::Show(_)) {
        sqlx::query("SELECT id FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE")
            .bind(project.id)
            .bind(iid)
            .fetch_optional(&mut **tx)
            .await
            .map_err(internal)?
            .ok_or_else(issues::item_missing)?;
    }
    // Channel replies must not reveal even the count of internal notes.
    // Use the member's visibility for the issue, but the public note count.
    let mut issue: Issue = sqlx::query_as(
        "SELECT i.* FROM issue_details i
            WHERE i.project_id=$2 AND i.iid=$3 AND EXISTS(
              SELECT FROM forge_readable_issues($1,$2) visible WHERE visible.id=i.id)",
    )
    .bind(&ctx.actor)
    .bind(project.id)
    .bind(iid)
    .fetch_optional(&mut **tx)
    .await
    .map_err(internal)?
    .ok_or_else(issues::item_missing)?;
    let mut comment = None;
    if matches!(action, Action::Close(_)) {
        let Some(closed) = issues::close_locked(app, tx, ctx, &issue).await? else {
            return Ok(ephemeral(&format!("Issue #{iid} is already closed.")));
        };
        issue = closed;
    } else if let Action::Comment(_, body) = action {
        if body.is_empty() {
            return Ok(ephemeral(
                "The action was not successful, because:\n- Note can't be blank",
            ));
        }
        let note = WriteNote {
            body,
            destination: NoteDestination::Individual,
            internal: false,
        };
        let id = issue_discussions::insert_locked(app, tx, ctx, iid, note, false).await?;
        comment = Some((id, body));
    }
    let mut data = issue.json(app, ctx);
    let title = strip(data["title"].as_str().unwrap_or_default());
    let mut link = format!("{url}/-/work_items/{iid}");
    let author = if comment.is_some() {
        crate::v4::profiles::basic(app, account, &ctx.actor)
    } else {
        data["author"].take()
    };
    let user = user_link(author["username"].as_str().unwrap_or_default());
    let (state, color) = status(comment.is_none() && data["state"] == "closed");
    let mut text = String::new();
    let (fallback, pretext, fields) = if let Some((id, body)) = comment {
        link.push_str(&format!("#note_{id}"));
        (
            "New comment on",
            format!("I commented on an issue on {user}'s behalf: *#{iid}* in {project_link}"),
            json!([{"title":"Comment","value":strip(body)}]),
        )
    } else {
        let labels = data["labels"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join(", ");
        let field = |title: &str, value: Option<&str>| json!({"title":title,"value":strip(value.filter(|v|!v.is_empty()).unwrap_or("_None_")),"short":true});
        let fields = json!([
            field("Assignee", data["assignee"]["name"].as_str()),
            field("Milestone", data["milestone"]["title"].as_str()),
            field("Labels", Some(&labels))
        ]);
        if matches!(action, Action::Close(_)) {
            (
                "Closed issue",
                format!("I closed an issue on {user}'s behalf: *#{iid}* in {project_link}"),
                fields,
            )
        } else {
            text = format!("**{state}**");
            let mut counters = Vec::new();
            for (key, icon) in [
                ("upvotes", "+1"),
                ("downvotes", "-1"),
                ("user_notes_count", "speech_balloon"),
            ] {
                if let Some(n) = data[key].as_i64().filter(|n| *n > 0) {
                    counters.push(format!(":{icon}: {n}"));
                }
            }
            if !counters.is_empty() {
                text.push_str(&format!(" · {}", counters.join(" ")));
            }
            ("Issue", format!("Issue *#{iid}* from {name}"), fields)
        }
    };
    let response_type = if comment.is_some() || data["confidential"] == true {
        "ephemeral"
    } else {
        "in_channel"
    };
    Ok(private(
        json!({"status":200,"response_type":response_type,"attachments":[{
        "title":format!("{title} · #{iid}"),"title_link":link,
        "author_name":strip(author["name"].as_str().unwrap_or_default()),"author_icon":author["avatar_url"],
        "fallback":format!("{fallback} #{iid}: {title}"),"pretext":pretext,"text":text,"color":color,
        "fields":fields,"mrkdwn_in":["title","pretext","fields"]}]}),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_command_names_and_multiline_arguments() {
        assert_eq!(
            parse("issue create  Hi\r\nBody\nline 2  "),
            Some(Action::New("Hi", "Body\nline 2"))
        );
        assert_eq!(
            parse("issue comment #12\n  First\nSecond"),
            Some(Action::Comment(12, "First\nSecond"))
        );
        assert_eq!(parse("issue close 007"), Some(Action::Close(7)));
        assert_eq!(parse("issue search term"), Some(Action::Search("term")));
        for other in [
            "issue close #",
            "issue destroy 7",
            "issue new",
            "incident declare",
            "/issue show 1",
        ] {
            assert_eq!(parse(other), None);
        }
        assert_eq!(strip("<hello|[link]>"), "hellolink");
    }
}
