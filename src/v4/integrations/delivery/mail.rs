use super::{Delivery, Progress, message};
use crate::{
    App,
    repository::Repo,
    sessions::{
        recovery::{MailResult, mail_attempt},
        valid_email,
    },
    v4::{input::WriteResult, integrations::catalog::invalid, review_changes},
};
use anyhow::{Result, ensure};
use serde_json::Value;
use sqlx::PgConnection;
use std::collections::HashSet;

pub(in crate::v4::integrations) const SUPPORTED: &[&str] = &["emails-on-push", "pipelines-email"];

fn recipients(raw: &str, pipeline: bool) -> Vec<String> {
    let mut seen = HashSet::new();
    raw.replace(['<', '>'], "")
        .split(|c: char| {
            if pipeline {
                matches!(c, ',' | ' ' | '\n' | '\r')
            } else {
                c.is_whitespace()
            }
        })
        .filter(|s| valid_email(s) && (pipeline || seen.insert(s.to_ascii_lowercase())))
        .map(str::to_owned)
        .collect()
}

pub(in crate::v4::integrations) fn validate(slug: &str, fields: &mut Value) -> WriteResult<()> {
    let pipeline = slug == "pipelines-email";
    let raw = fields["recipients"].as_str().unwrap_or_default();
    if raw.trim().is_empty() {
        return Err(invalid("recipients", "can't be blank"));
    }
    let limit = if pipeline { 30 } else { 750 };
    if recipients(raw, pipeline).len() > limit {
        return Err(invalid("recipients", &format!("can't exceed {limit}")));
    }
    if !pipeline && fields["branches_to_be_notified"].is_null() {
        fields["branches_to_be_notified"] = Value::from("all");
    }
    if pipeline && fields.get("branches_to_be_notified").is_some() {
        let branches = fields["branches_to_be_notified"]
            .as_str()
            .unwrap_or_default()
            .trim();
        if !matches!(
            branches,
            "all" | "default" | "protected" | "default_and_protected"
        ) {
            return Err(invalid(
                "branches_to_be_notified",
                "is not included in the list",
            ));
        }
        fields["branches_to_be_notified"] = Value::from(branches);
    }
    Ok(())
}

fn text<'a>(data: &'a Value, field: &str) -> &'a str {
    data[field].as_str().unwrap_or_default()
}

fn revision<'a>(data: &'a Value, field: &str) -> Result<&'a str> {
    let rev = text(data, field);
    ensure!(
        rev.len() == 40 && rev.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid Git revision"
    );
    Ok(rev)
}

// A tag pipeline is eligible by containment in a branch, not by the tag name.
async fn tag_matches(repo: &Repo, data: &Value, branches: &str) -> Result<bool> {
    if branches == "all" {
        return Ok(true);
    }
    let sha = revision(data, "sha")?;
    let refs = repo
        .read(
            &[
                "for-each-ref",
                "--format=%(refname:strip=2)",
                "--contains",
                sha,
                "refs/heads/",
            ],
            crate::repository::LIST_LIMIT,
        )
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let path = repo.path.clone();
    let policy =
        tokio::task::spawn_blocking(move || crate::protection::branches::Policy::load(&path))
            .await??;
    Ok(refs
        .split(|b| *b == b'\n')
        .filter(|name| !name.is_empty())
        .any(|name| {
            (branches != "protected" && name == text(data, "default_branch").as_bytes())
                || (branches != "default" && policy.matches(name))
        }))
}

fn pipeline_message(data: &Value, url: &str) -> Result<(String, String)> {
    let id = data["pipeline_id"]
        .as_i64()
        .ok_or_else(|| anyhow::anyhow!("missing pipeline ID"))?;
    let sha = revision(data, "sha")?;
    let outcome = match (data["status"].as_str(), data["previous_status"].as_str()) {
        (Some("failed"), _) => "has failed",
        (Some("success"), Some("failed")) => "has been fixed",
        (Some("success"), _) => "has passed",
        _ => anyhow::bail!("unexpected pipeline status"),
    };
    let subject = format!(
        "{} | Pipeline #{id} {outcome} for {}",
        text(data, "path"),
        text(data, "ref")
    );
    let mut body = format!(
        "Pipeline #{id} {outcome}!\n\nProject: {} ( {url} )\nBranch: {}\nCommit: {} ( {url}/-/commit/{sha} )\nCommit Message: {}\n\nPipeline #{id} ( {url}/-/pipelines/{id} ) triggered by {}\n",
        text(data, "name"),
        text(data, "ref"),
        &sha[..8],
        text(data, "commit_title"),
        text(data, "user")
    );
    for job in data["failed_jobs"].as_array().into_iter().flatten() {
        body.push_str(&format!(
            "{}: {} ( {url}/-/jobs/{} )\n",
            text(job, "stage"),
            text(job, "name"),
            job["id"]
        ));
    }
    Ok((subject, body))
}

async fn push_message(
    repo: &Repo,
    data: &Value,
    url: &str,
    diffs: bool,
) -> Result<Option<(String, String)>> {
    let before = revision(data, "before")?;
    let after = revision(data, "after")?;
    if before == after {
        return Ok(None);
    }
    let kind = if data["tag"] == true { "tag" } else { "branch" };
    let reference = text(data, "ref");
    let zero = "0000000000000000000000000000000000000000";
    let action = if before == zero {
        "created"
    } else if after == zero {
        "deleted"
    } else {
        "pushed to"
    };
    let path = text(data, "path");
    let subject = format!("{path} | {action} {kind} {reference}");
    let mut body = format!(
        "{} {action} {kind} {reference} at {path}\n",
        text(data, "user")
    );
    if before != zero && after != zero {
        let (base, tip) = if data["total_commits_count"] == 0 {
            body.push_str("\nWARNING: The push removed commits.\n");
            (after, before)
        } else {
            (before, after)
        };
        let range = format!("{base}..{tip}");
        let log = repo
            .read(
                &[
                    "log",
                    "--no-color",
                    "--max-count=100",
                    "--format=%h by %an at %cI%n%B",
                    &range,
                    "--",
                ],
                256 * 1024,
            )
            .await;
        if let Ok(log) = log {
            if log.is_empty() {
                return Ok(None);
            }
            body.push_str("\nCommits:\n");
            body.push_str(&String::from_utf8_lossy(&log));
        }
        if let Ok(names) = repo
            .read(
                &[
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--name-status",
                    base,
                    tip,
                    "--",
                ],
                64 * 1024,
            )
            .await
        {
            body.push_str("\nChanged files:\n");
            body.push_str(&String::from_utf8_lossy(&names));
        }
        if diffs {
            match review_changes::file_patch(repo, Some(base), tip, false).await {
                Ok(patch) if patch.len() <= 512 * 1024 => {
                    body.push_str("\nChanges:\n");
                    body.push_str(&String::from_utf8_lossy(&patch));
                }
                _ => body.push_str("\nThe diff was not included.\n"),
            }
        }
        body.push_str(&format!(
            "\nView it on GitCrab: {url}/-/compare/{before}...{after}\n"
        ));
    }
    Ok(Some((subject, body)))
}

pub(super) async fn deliver(
    app: &App,
    db: &mut PgConnection,
    delivery: &Delivery,
    fields: &Value,
) -> Result<Progress> {
    let data = &delivery.payload;
    if !message::notify(data, fields) {
        return Ok(Progress::Done);
    }
    let pipeline = delivery.event_type == "pipeline";
    let addresses = recipients(text(fields, "recipients"), pipeline);
    let index = usize::try_from(delivery.channel_index)?;
    let Some(address) = addresses.get(index) else {
        return Ok(Progress::Done);
    };
    let project = delivery.project_id;
    let repo = Repo::authorized(
        app,
        text(data, "username").to_owned(),
        project,
        crate::access::Permission::Read,
    )
    .map_err(|e| anyhow::anyhow!(e.1))?;
    let url = app.origin.join(text(data, "path"))?;
    let (subject, body) = if pipeline {
        if fields["notify_child_pipelines"] == false {
            let child:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM ci_pipelines WHERE id=$1 AND project_id=$2 AND child_depth>0)")
                .bind(data["pipeline_id"].as_i64()).bind(project).fetch_one(&mut *db).await?;
            if child {
                return Ok(Progress::Done);
            }
        }
        if data["tag"] == true
            && !tag_matches(&repo, data, text(fields, "branches_to_be_notified")).await?
        {
            return Ok(Progress::Done);
        }
        pipeline_message(data, url.as_str())?
    } else {
        let Some(mail) =
            push_message(&repo, data, url.as_str(), fields["disable_diffs"] != true).await?
        else {
            return Ok(Progress::Done);
        };
        mail
    };
    drop(repo);
    let host = app.origin.host_str().unwrap_or("localhost");
    let mut sender = format!("noreply@{host}");
    if !pipeline && fields["send_from_committer_email"] == true {
        // Never use an arbitrary Git commit author for the envelope or From header.
        let primary: Option<String> = sqlx::query_scalar(
            "SELECT primary_email FROM accounts WHERE api_id=$1 AND username=$2",
        )
        .bind(data["user_id"].as_i64())
        .bind(text(data, "username"))
        .fetch_optional(&mut *db)
        .await?
        .flatten();
        if let Some(email) = primary.filter(|mail| {
            valid_email(mail)
                && mail
                    .rsplit_once('@')
                    .is_some_and(|(_, domain)| domain.eq_ignore_ascii_case(host))
        }) {
            sender = email;
        }
    }
    let subject: String = subject
        .chars()
        .filter(|c| !c.is_control())
        .take(200)
        .collect();
    let mail = format!(
        "From: GitCrab <{sender}>\nTo: {address}\nSubject: {subject}\nMessage-ID: <{}-{index}@{host}>\nMIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n{body}\n",
        delivery.event_id
    );
    // Keep retries per recipient, so a failed mailbox cannot skip the rest.
    let source_id = delivery.event_id.to_string();
    let attempt = crate::cutover::dispatch::Attempt {
        destination: "integration_mail",
        queue_id: delivery.id,
        part: delivery.channel_index,
        source_id: &source_id,
        object_id: crate::cutover::dispatch::object_id(data),
        object_kind: &delivery.event_type,
    };
    attempt.claim(&app.db, mail.as_bytes(), None).await?;
    let result = mail_attempt(&mail).await;
    let (state, receipt) = match result {
        MailResult::Accepted => ("delivered", Some("sendmail".to_owned())),
        MailResult::Rejected if delivery.attempts < 2 => ("retry", None),
        MailResult::Rejected => ("failed", Some("rejected".to_owned())),
        MailResult::Uncertain => ("uncertain", None),
    };
    attempt.record(db, state, receipt).await?;
    if matches!(result, MailResult::Uncertain) {
        // Leave this channel parked for reconciliation, including on the last attempt.
        return Ok(Progress::Retry);
    }
    Ok(delivery.progress(
        matches!(result, MailResult::Accepted).then_some(200),
        index + 1 < addresses.len(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn push_deduplicates_whitespace_separated_addresses_and_pipeline_accepts_commas() {
        assert_eq!(
            recipients(
                "Git <qa@example.invalid>\nQA@example.invalid bad -v@example.invalid",
                false
            ),
            ["qa@example.invalid"]
        );
        assert_eq!(
            recipients("a@example.invalid,b@example.invalid", true),
            ["a@example.invalid", "b@example.invalid"]
        );
        let mut settings = json!({"branches_to_be_notified":"default","recipients":"a@example.invalid ".repeat(30)});
        assert!(validate("pipelines-email", &mut settings).is_ok());
        settings["recipients"] = json!("a@example.invalid ".repeat(31));
        assert!(validate("pipelines-email", &mut settings).is_err());
        assert!(validate("emails-on-push", &mut settings).is_ok());
        let mut addresses = (0..750)
            .map(|id| format!("{id}@example.invalid"))
            .collect::<Vec<_>>()
            .join(" ");
        settings["recipients"] = json!(addresses);
        assert!(validate("emails-on-push", &mut settings).is_ok());
        addresses.push_str(" extra@example.invalid");
        settings["recipients"] = json!(addresses);
        assert!(validate("emails-on-push", &mut settings).is_err());
    }
}
