use crate::{
    App,
    access::{Permission, WebResult, internal},
    repository::Repo,
};
use pulldown_cmark::{Event, Parser, Tag, TagEnd};
use regex::Regex;
use sqlx::{PgConnection, PgPool};
use std::{collections::BTreeSet, sync::LazyLock, time::Duration};
use uuid::Uuid;

pub(crate) fn mentioned(markdown: &str) -> Vec<i64> {
    // Match local references only. In particular, do not resolve another/project#N
    // as issue N in the target project.
    static LOCAL: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:^|[^\w./-])#([1-9][0-9]*)\b").unwrap());
    let mut ids = Vec::new();
    let mut code = false;
    for event in Parser::new(markdown) {
        match event {
            Event::Start(Tag::CodeBlock(_)) => code = true,
            Event::End(TagEnd::CodeBlock) => code = false,
            Event::Text(text) if !code => {
                ids.extend(
                    LOCAL
                        .captures_iter(&text)
                        .filter_map(|m| m[1].parse::<i64>().ok()),
                );
            }
            _ => {}
        }
    }
    ids
}

fn new_mentions(before: (&str, &str), after: (&str, &str)) -> Vec<i64> {
    if before == after || !(after.0.contains('#') || after.1.contains('#')) {
        return Vec::new();
    }
    let ids = |(title, description): (&str, &str)| {
        mentioned(title)
            .into_iter()
            .chain(mentioned(description))
            .collect::<BTreeSet<_>>()
    };
    ids(after).difference(&ids(before)).copied().collect()
}

pub(crate) async fn record_mentions(
    conn: &mut PgConnection,
    actor: &str,
    review: Uuid,
    before: (&str, &str),
    after: (&str, &str),
) -> WebResult<()> {
    let numbers = new_mentions(before, after);
    if numbers.is_empty() {
        return Ok(());
    }
    // Resolve only newly added references, against the target project's current issue access.
    sqlx::query(
        "INSERT INTO issue_review_mentions(issue_id,review_id,author)
         SELECT i.id,r.id,$1 FROM reviews r
         JOIN LATERAL forge_readable_issues($1,r.project_id) i ON i.iid=ANY($3)
         WHERE r.id=$2
         ON CONFLICT (issue_id,review_id) DO NOTHING",
    )
    .bind(actor)
    .bind(review)
    .bind(numbers)
    .execute(conn)
    .await
    .map_err(internal)?;
    Ok(())
}

pub fn references(description: &str) -> Vec<i64> {
    static CLAUSE: LazyLock<Regex> = LazyLock::new(|| {
        let item = r"(?:issues?[ \t]+)?#[1-9][0-9]*\b";
        Regex::new(&format!(r"(?i)\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing)|implement(?:s|ed|ing)?):?[ \t]+({item}(?:(?:[ \t]*,[ \t]*(?:and[ \t]+)?|[ \t]+(?:and[ \t]+)?){item})*)")).unwrap()
    });
    static ID: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"#([1-9][0-9]*)").unwrap());
    let mut result = BTreeSet::new();
    for clause in CLAUSE.captures_iter(description) {
        for id in ID.captures_iter(&clause[1]) {
            if let Ok(number) = id[1].parse() {
                result.insert(number);
            }
        }
    }
    result.into_iter().collect()
}

pub async fn candidates(
    repo: &Repo,
    title: &str,
    description: &str,
    tips: Option<&crate::reviews::Revisions>,
) -> WebResult<Vec<i64>> {
    let mut numbers = BTreeSet::from_iter(references(title));
    numbers.extend(references(description));
    if let Some(tips) = tips {
        let range = format!("{}..{}", tips.base, tips.head);
        // Filter within Git before returning messages. Both range endpoints
        // come from observed tips or from the immutable merge receipt.
        let messages = repo
            .read(
                &[
                    "log",
                    "--no-show-signature",
                    "-z",
                    "--format=%B",
                    "--extended-regexp",
                    "--regexp-ignore-case",
                    "--grep=(clos|fix|resolv|implement).*#[1-9]",
                    &range,
                    "--",
                ],
                crate::repository::LIST_LIMIT,
            )
            .await?;
        for msg in messages.split(|b| *b == 0) {
            numbers.extend(references(&String::from_utf8_lossy(msg)));
        }
    }
    Ok(numbers.into_iter().collect())
}

pub async fn prepare(
    db: &PgPool,
    repo: &Repo,
    review: &crate::reviews::Review,
    tips: &crate::reviews::Revisions,
) -> WebResult<Uuid> {
    let applicable: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM forge_projects p WHERE id=$1
        AND default_branch=$2 AND EXISTS(SELECT FROM forge_issues i WHERE i.project_id=p.id))",
    )
    .bind(repo.id)
    .bind(&review.target_branch)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    let numbers = if applicable {
        candidates(repo, &review.title, &review.description, Some(tips)).await?
    } else {
        Vec::new()
    };
    let mut tx = db.begin().await.map_err(internal)?;
    let job = Uuid::new_v4();
    sqlx::query("INSERT INTO merge_issue_jobs(id,review_id,actor,guarded) VALUES ($1,$2,$3,true)")
        .bind(job)
        .bind(review.id)
        .bind(&repo.actor)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    if applicable {
        sqlx::query(
            "INSERT INTO merge_issue_targets(job_id,issue_id,state_version)
        SELECT $1,i.id,i.state_version FROM forge_issues i JOIN forge_projects p ON p.id=i.project_id
        WHERE p.id=$2 AND p.default_branch=$3 AND forge_issues_available(p.id,$5)
          AND (i.iid=ANY($4) OR EXISTS(
              SELECT FROM review_work_items w JOIN forge_readable_issues($5,$2) visible ON visible.id=w.issue_id
              WHERE w.review_id=$6 AND w.issue_id=i.id AND w.closes
          ))",
        )
        .bind(job)
        .bind(repo.id)
        .bind(&review.target_branch)
        .bind(numbers)
        .bind(&repo.actor)
        .bind(review.id)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)?;
    Ok(job)
}

pub async fn discard(db: &PgPool, job: Uuid) -> WebResult<()> {
    sqlx::query("DELETE FROM merge_issue_jobs WHERE id=$1")
        .bind(job)
        .execute(db)
        .await
        .map_err(internal)?;
    Ok(())
}

// The caller has observed a committed Git receipt. Only its winning attempt
// can have created an issues-* ref in that same atomic Git transaction.
pub async fn settle(app: &App, repo: &Repo, review: Uuid) -> WebResult<()> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    let jobs: Vec<Uuid> = sqlx::query_scalar(
        "SELECT id FROM merge_issue_jobs WHERE review_id=$1 ORDER BY id FOR UPDATE",
    )
    .bind(review)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    if !jobs.is_empty() {
        let prefix = format!("refs/forge/merged/{review}/issues-");
        let raw = repo
            .read(
                &["for-each-ref", "--format=%(refname)", &format!("{prefix}*")],
                256,
            )
            .await?;
        let marker = std::str::from_utf8(&raw).map_err(internal)?.trim();
        if !marker.is_empty() {
            let id = marker
                .strip_prefix(&prefix)
                .ok_or_else(|| internal("invalid issue closure receipt"))?;
            let winner = Uuid::parse_str(id).map_err(internal)?;
            let previous_updated_at =
                sqlx::query_scalar("SELECT updated_at FROM reviews WHERE id=$1")
                    .bind(review)
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(internal)?;
            let actor: Option<String> = sqlx::query_scalar("INSERT INTO review_activity(review_id,action,actor,created_at)
                SELECT review_id,'accepted',actor,prepared_at FROM merge_issue_jobs WHERE id=$1 AND review_id=$2
                ON CONFLICT(review_id,action) DO NOTHING RETURNING actor")
                .bind(winner).bind(review).fetch_optional(&mut *tx).await.map_err(internal)?;
            if let Some(actor) = actor {
                crate::v4::resource_events::review_state(&mut tx, review, &actor, "merged").await?;
                crate::reviews::webhook::enqueue(
                    app,
                    &mut tx,
                    repo,
                    review,
                    &actor,
                    crate::reviews::webhook::Change::Merge {
                        previous_updated_at,
                    },
                )
                .await?;
            }
            sqlx::query("INSERT INTO merge_closing_links(review_id,issue_id)
                SELECT j.review_id,t.issue_id FROM merge_issue_jobs j JOIN merge_issue_targets t ON t.job_id=j.id
                JOIN forge_issues i ON i.id=t.issue_id
                WHERE j.id=$1 AND j.review_id=$2 AND forge_issues_available(i.project_id,j.actor)
                ON CONFLICT DO NOTHING")
                .bind(winner).bind(review).execute(&mut *tx).await.map_err(internal)?;
            let closed = sqlx::query_as(
                "WITH targets AS MATERIALIZED (
                    SELECT i.id,i.updated_at,j.actor FROM forge_issues i
                    JOIN merge_issue_targets t ON t.issue_id=i.id
                    JOIN merge_issue_jobs j ON j.id=t.job_id
                    WHERE j.id=$1 AND j.review_id=$2 AND NOT i.is_closed AND i.state_version=t.state_version
                      AND forge_issues_available(i.project_id,j.actor)
                    ORDER BY i.id FOR UPDATE OF i
                 )
                 UPDATE issues i SET is_closed=true,closed_at=now(),updated_at=now(),closed_by=targets.actor
                 FROM targets WHERE i.id=targets.id
                 RETURNING i.iid,i.closed_by,targets.updated_at AS previous_updated_at",
            )
            .bind(winner)
            .bind(review)
            .fetch_all(&mut *tx)
            .await
            .map_err(internal)?;
            crate::v4::issues::enqueue_closed(app, &mut tx, repo.id, closed).await?;
        }
        sqlx::query("DELETE FROM merge_issue_jobs WHERE id=ANY($1)")
            .bind(&jobs)
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
    }
    tx.commit().await.map_err(internal)
}

async fn sweep(app: &App, before_serving: bool) -> WebResult<()> {
    let mut cursor = Uuid::nil();
    loop {
        let batch: Vec<(Uuid, Uuid, bool)> = sqlx::query_as(
            "SELECT r.id,r.project_id,bool_or(j.guarded) FROM merge_issue_jobs j
            JOIN reviews r ON r.id=j.review_id WHERE r.id>$1 GROUP BY r.id,r.project_id ORDER BY r.id LIMIT 64",
        )
        .bind(cursor)
        .fetch_all(&app.db)
        .await
        .map_err(internal)?;
        if batch.is_empty() {
            return Ok(());
        }
        for (review, project, guarded) in batch {
            cursor = review;
            let repo = match Repo::authorized(app, String::new(), project, Permission::Read) {
                Ok(repo) => repo,
                Err(error) if error.0 == axum::http::StatusCode::SERVICE_UNAVAILABLE => continue,
                Err(error) => return Err(error),
            };
            let receipt = format!("refs/forge/merged/{review}/head");
            if !repo
                .read(&["for-each-ref", "--format=%(objectname)", &receipt], 128)
                .await?
                .is_empty()
            {
                settle(app, &repo, review).await?;
            } else if before_serving && guarded {
                if crate::reviews::rotate_generation(&repo, review, false).await? {
                    // No new request can create an intent before startup recovery completes.
                    sqlx::query("DELETE FROM merge_issue_jobs WHERE review_id=$1 AND guarded")
                        .bind(review)
                        .execute(&app.db)
                        .await
                        .map_err(internal)?;
                } else if !repo
                    .read(&["for-each-ref", "--format=%(objectname)", &receipt], 128)
                    .await?
                    .is_empty()
                {
                    settle(app, &repo, review).await?;
                } else {
                    return Err(internal("cannot fence an interrupted merge"));
                }
            }
        }
    }
}

pub async fn startup(app: &App) -> anyhow::Result<()> {
    sweep(app, true)
        .await
        .map_err(|e| anyhow::anyhow!("reconcile interrupted merges: {}", e.1))
}

pub async fn worker(app: App) {
    loop {
        if let Err(error) = sweep(&app, false).await {
            eprintln!("issue closure reconciliation: {}", error.1);
        }
        tokio::time::sleep(Duration::from_secs(15)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_new_local_references_across_both_review_fields() {
        let before = ("See #1", "Closes #2");
        let after = (
            "See #2 and #3",
            "Fixes #1 and #3. Also #4, `#5`, other/repo#6.",
        );
        assert_eq!(new_mentions(before, after), [3, 4]);
        assert!(new_mentions(before, ("Edited #1", "")).is_empty());
    }

    #[test]
    fn same_project_closing_clauses() {
        assert_eq!(
            references("See #22. FIXES: issues #3, #8 and issue #2; Resolving #8. Implements #10."),
            [2, 3, 8, 10]
        );
        assert!(references("prefixes #5, close elsewhere/repo#1; fixed #9x. See #11.").is_empty());
        assert!(references("Closed #999999999999999999999999999999").is_empty());
    }
}
