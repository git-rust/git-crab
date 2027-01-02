use super::{Revisions, object, receipt};
use crate::{
    App,
    access::{WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    v4::webhooks::{self, payload},
};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Map, Value, json};
use sqlx::{FromRow, PgConnection};
use uuid::Uuid;

const EVENT: &str = "merge_request";

#[derive(FromRow)]
struct Row {
    api_id: i64,
    iid: i64,
    title: String,
    description: String,
    author_id: i64,
    assignee: Option<String>,
    reviewer: Option<String>,
    source_branch: String,
    target_branch: String,
    source_project: Option<Uuid>,
    detached: Option<bool>,
    imported_state: Option<String>,
    milestone_id: Option<i64>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    prepared_at: DateTime<Utc>,
    last_edited_at: Option<DateTime<Utc>>,
    last_edited_by_id: Option<i64>,
    updated_by_id: Option<i64>,
    draft: bool,
    remove_source_branch: bool,
    first_contribution: bool,
    merged_at: Option<DateTime<Utc>>,
    merge_user_id: Option<i64>,
    merge_method: Option<crate::merge_method::Method>,
    blocking_discussions_resolved: bool,
}

struct Tips {
    bases: Option<Revisions>,
    head: Option<String>,
    state: &'static str,
    state_id: i64,
    merge_sha: Option<String>,
    squash_sha: Option<String>,
}

impl Tips {
    async fn load(
        db: &mut PgConnection,
        repo: &Repo,
        id: Uuid,
        row: &Row,
        change: Option<&Change<'_>>,
    ) -> WebResult<Self> {
        let merged = receipt(repo, id).await?;
        let archived: Option<(Option<String>, Option<String>, Option<String>)> = if row
            .imported_state
            .is_some()
        {
            sqlx::query_as("SELECT head_sha,merge_sha,squash_sha FROM gitlab_review_history WHERE review_id=$1")
                    .bind(id).fetch_optional(&mut *db).await.map_err(internal)?
        } else {
            None
        };
        let current: Option<(String, String)> = sqlx::query_as(concat!(
            "SELECT v.start_commit_sha,v.head_commit_sha FROM review_diff_versions v
             LEFT JOIN gitlab_review_external_diffs d ON d.version_id=v.id
             WHERE v.review_id=$1 ",
            include_str!("version_order.sql"),
            " LIMIT 1"
        ))
        .bind(id)
        .fetch_optional(&mut *db)
        .await
        .map_err(internal)?;
        let closed = row.detached == Some(true)
            || object(repo, &format!("refs/forge/closed/{id}"))
                .await?
                .is_some();
        let (state, state_id) = match change {
            Some(Change::Close(_)) => ("closed", 2),
            Some(Change::Reopen(_)) => ("opened", 1),
            _ if merged.is_some() || row.imported_state.as_deref() == Some("merged") => {
                ("merged", 3)
            }
            _ if closed || row.imported_state.as_deref() == Some("closed") => ("closed", 2),
            _ => ("opened", 1),
        };
        let (historic_head, historic_merge, historic_squash) = archived.unwrap_or_default();
        let (head, bases) = if let Some(done) = &merged {
            (
                Some(done.reviewed.head.clone()),
                Some(done.reviewed.clone()),
            )
        } else if let Some(Change::Push { head, .. }) = change {
            let base = object(repo, &format!("refs/heads/{}", row.target_branch)).await?;
            (
                Some((*head).to_owned()),
                base.map(|base| Revisions {
                    base,
                    head: (*head).to_owned(),
                }),
            )
        } else if let Some((base, head)) = current {
            (Some(head.clone()), Some(Revisions { base, head }))
        } else if historic_head.is_some() {
            (historic_head, None)
        } else {
            let reference = if row.source_project.is_some() {
                crate::review_sources::reference(id)
            } else {
                format!("refs/heads/{}", row.source_branch)
            };
            let tips = super::live(repo, &reference, &row.target_branch).await?;
            (tips.as_ref().map(|tips| tips.head.clone()), tips)
        };
        Ok(Self {
            bases,
            head,
            state,
            state_id,
            merge_sha: merged
                .as_ref()
                .map(|done| done.result.clone())
                .or(historic_merge),
            squash_sha: merged.and_then(|done| done.squash_sha).or(historic_squash),
        })
    }

    async fn count_files(&self, repo: &Repo) -> WebResult<usize> {
        let Some(tips) = &self.bases else {
            return Ok(0);
        };
        let Some(base) = crate::v4::review_changes::common_ancestor(repo, tips).await? else {
            return Ok(0);
        };
        match repo
            .read(
                &["diff", "--name-only", "-z", &base, &tips.head, "--"],
                LIST_LIMIT,
            )
            .await
        {
            Ok(data) => Ok(data.iter().filter(|byte| **byte == 0).count()),
            Err(error) if error.0 == StatusCode::PAYLOAD_TOO_LARGE => Ok(1000),
            Err(error) => Err(error),
        }
    }
}

pub(crate) struct Snapshot {
    attributes: Value,
    assignees: Vec<Value>,
    reviewers: Vec<Value>,
}

impl Snapshot {
    async fn load(
        app: &App,
        db: &mut PgConnection,
        repo: &Repo,
        id: Uuid,
        change: Option<&Change<'_>>,
    ) -> WebResult<Self> {
        let row: Row = sqlx::query_as(
            "SELECT r.api_id,r.iid,r.title,r.description,v.author_id,v.assignee_name AS assignee,
                u.username AS reviewer,r.source_branch,r.target_branch,s.source_project_id AS source_project,
                s.detached,r.imported_state,v.milestone_id,r.created_at,r.updated_at,
                r.last_edited_at,r.last_edited_by_id,r.updated_by_id,
                coalesce((SELECT min(d.created_at) FROM review_diff_versions d WHERE d.review_id=r.id),r.created_at) AS prepared_at,
                forge_ready_title(r.title)<>r.title AS draft,r.remove_source_branch,
                NOT EXISTS(SELECT FROM reviews prior JOIN review_activity activity ON activity.review_id=prior.id
                    WHERE prior.project_id=r.project_id AND prior.author=r.author AND prior.id<>r.id
                    AND activity.action='accepted' AND (accepted.created_at IS NULL OR activity.created_at<accepted.created_at)) AS first_contribution,
                coalesce(accepted.created_at,h.merged_at) AS merged_at,member.api_id AS merge_user_id,p.merge_method,
                NOT p.require_resolved_discussions OR NOT EXISTS(SELECT FROM review_threads t
                    WHERE t.review_id=r.id AND t.resolved_at IS NULL AND EXISTS(SELECT FROM review_comments c
                    WHERE c.review_id=t.review_id AND c.thread_id=t.id)) AS blocking_discussions_resolved
             FROM reviews r JOIN review_details v ON v.id=r.id JOIN forge_projects p ON p.id=r.project_id
             LEFT JOIN review_sources s ON s.review_id=r.id
             LEFT JOIN review_reviewers x ON x.project_id=r.project_id AND x.review_iid=r.iid
             LEFT JOIN accounts u ON u.username=x.username AND EXISTS(SELECT FROM forge_readable_projects(u.username) visible WHERE visible.id=r.project_id)
             LEFT JOIN review_activity accepted ON accepted.review_id=r.id AND accepted.action='accepted'
             LEFT JOIN accounts member ON member.username=accepted.actor
             LEFT JOIN gitlab_review_history h ON h.review_id=r.id
             WHERE r.id=$1 AND r.project_id=$2",
        )
        .bind(id)
        .bind(repo.id)
        .fetch_one(&mut *db)
        .await
        .map_err(internal)?;
        let tips = Tips::load(db, repo, id, &row, change).await?;
        let target = payload::project(app, db, repo.id).await?;
        let source_id = row.source_project.unwrap_or(repo.id);
        let source = if source_id == repo.id {
            target.clone()
        } else {
            payload::project(app, db, source_id).await?
        };
        let path = target["web_url"]
            .as_str()
            .ok_or_else(|| internal("missing hook project URL"))?;
        let last_commit = if let Some(head) = &tips.head {
            payload::commit(repo, &source, head).await?
        } else {
            Value::Null
        };
        let head_pipeline: Option<i64> = sqlx::query_scalar(
            "SELECT c.id FROM ci_pipelines c WHERE c.sha=$1 AND ((c.merge_request_id=$2 AND c.source='merge_request_event')
             OR (c.project_id=$3 AND c.branch=$4 AND NOT c.tag AND c.source NOT IN ('parent_pipeline','merge_request_event')))
             ORDER BY (c.source='merge_request_event') DESC,c.id DESC LIMIT 1",
        )
        .bind(&tips.head).bind(id).bind(source_id).bind(&row.source_branch)
        .fetch_optional(&mut *db).await.map_err(internal)?;
        let labels: Value = sqlx::query_scalar(
            "SELECT coalesce(jsonb_agg(jsonb_build_object('id',l.id,'title',l.name,'color',l.color,
                 'project_id',p.api_id,'group_id',l.group_id,'description',l.description,'template',false,
                 'type',CASE WHEN l.group_id IS NULL THEN 'ProjectLabel' ELSE 'GroupLabel' END,
                 'created_at',NULL,'updated_at',NULL) ORDER BY l.id), '[]'::jsonb)
             FROM review_labels x JOIN project_labels l ON l.id=x.label_id
             LEFT JOIN forge_projects p ON p.id=l.project_id
             WHERE x.project_id=$1 AND x.review_iid=$2 AND forge_planning_scope(x.project_id,l.project_id,l.group_id)",
        )
        .bind(repo.id).bind(row.iid).fetch_one(&mut *db).await.map_err(internal)?;
        let mut assignees = Vec::new();
        if let Some(name) = &row.assignee {
            assignees.push(payload::user(app, db, name).await?);
        }
        let mut reviewers = Vec::new();
        if let Some(name) = &row.reviewer {
            let mut reviewer = payload::user(app, db, name).await?;
            let state: String = sqlx::query_scalar(
                "SELECT CASE WHEN a.head_sha=$4 THEN 'approved' WHEN x.unapproved_sha=$4 THEN 'unapproved' ELSE 'unreviewed' END
                 FROM review_reviewers x LEFT JOIN review_approvals a ON a.review_id=$3 AND a.username=x.username
                 WHERE x.project_id=$1 AND x.review_iid=$2",
            )
            .bind(repo.id).bind(row.iid).bind(id).bind(&tips.head).fetch_one(&mut *db).await.map_err(internal)?;
            reviewer["state"] = json!(state);
            reviewer["re_requested"] = json!(false);
            reviewers.push(reviewer);
        }
        let protected = crate::protection::branches::Policy::load(&repo.path)
            .map_err(internal)?
            .matches(row.target_branch.as_bytes());
        let checked = match (&tips.bases, change) {
            (_, Some(Change::Open | Change::Push { .. })) => "unchecked",
            (Some(revisions), _) => {
                match super::compare_revisions(repo, revisions, row.merge_method).await {
                    Ok((status, _)) => status,
                    Err(error) if error.0 == StatusCode::PAYLOAD_TOO_LARGE => "unchecked",
                    Err(error) => return Err(error),
                }
            }
            (None, _) => "missing_branch",
        };
        let status = match (tips.state, row.draft, row.blocking_discussions_resolved) {
            ("closed" | "merged", ..) => "not_open",
            (_, true, ..) => "draft_status",
            (_, _, false) => "discussions_not_resolved",
            _ => super::Mergeability::detail(checked),
        };
        let merge_status = match super::Mergeability::detail(checked) {
            "mergeable" => "can_be_merged",
            "conflict" => "cannot_be_merged",
            _ => "unchecked",
        };
        let Value::Object(mut attributes) = json!({
            "id":row.api_id,"iid":row.iid,"title":row.title,"description":row.description,
            "author_id":row.author_id,"assignee_id":assignees.first().and_then(|u| u["id"].as_i64()),
            "assignee_ids":assignees.iter().map(|u| &u["id"]).collect::<Vec<_>>(),
            "reviewer_ids":reviewers.iter().map(|u| &u["id"]).collect::<Vec<_>>(),
            "draft":row.draft,"work_in_progress":row.draft,"blocking_discussions_resolved":row.blocking_discussions_resolved,
            "created_at":date(row.created_at),"updated_at":date(row.updated_at),"prepared_at":date(row.prepared_at),
            "merged_at":row.merged_at.map(date),"milestone_id":row.milestone_id,"first_contribution":row.first_contribution,
            "head_pipeline_id":head_pipeline,"last_edited_at":row.last_edited_at.map(date),
            "last_edited_by_id":row.last_edited_by_id,"updated_by_id":row.updated_by_id,
            "merge_commit_sha":tips.merge_sha,"squash_commit_sha":tips.squash_sha,"merge_error":null,
            "merge_params":{"force_remove_source_branch":row.remove_source_branch},
            "merge_status":merge_status,"detailed_merge_status":status,"merge_user_id":row.merge_user_id,
            "merge_when_pipeline_succeeds":false,"state":tips.state,"state_id":tips.state_id,"system":false,
        }) else {
            unreachable!()
        };
        let Value::Object(details) = json!({
            "source_branch":row.source_branch,"source_project_id":source["id"],"source":source,
            "target_branch":row.target_branch,"target_branch_protected":protected,"target_project_id":target["id"],"target":target,
            "url":format!("{path}/-/merge_requests/{}",row.iid),"last_commit":last_commit,
            "file_count":tips.count_files(repo).await?,"labels":labels,"time_estimate":0,"total_time_spent":0,
            "time_change":0,"human_total_time_spent":null,"human_time_estimate":null,"human_time_change":null,
        }) else {
            unreachable!()
        };
        attributes.extend(details);
        Ok(Self {
            attributes: Value::Object(attributes),
            assignees,
            reviewers,
        })
    }

    fn changes(&self, previous: &Self) -> Map<String, Value> {
        let old = &previous.attributes;
        let mut result = Map::new();
        for field in [
            "id",
            "iid",
            "author_id",
            "assignee_id",
            "source_project_id",
            "target_project_id",
            "title",
            "description",
            "source_branch",
            "target_branch",
            "draft",
            "state_id",
            "milestone_id",
            "created_at",
            "updated_at",
            "prepared_at",
            "head_pipeline_id",
            "merge_commit_sha",
            "squash_commit_sha",
            "merge_user_id",
            "merge_params",
            "updated_by_id",
            "last_edited_at",
            "last_edited_by_id",
            "reviewer_ids",
        ] {
            if old[field] != self.attributes[field] {
                result.insert(
                    field.to_owned(),
                    json!({"previous":old[field],"current":self.attributes[field]}),
                );
            }
        }
        for (field, old, current) in [
            (
                "labels",
                old["labels"].clone(),
                self.attributes["labels"].clone(),
            ),
            (
                "assignees",
                json!(previous.assignees),
                json!(self.assignees),
            ),
            (
                "reviewers",
                json!(previous.reviewers),
                json!(self.reviewers),
            ),
        ] {
            if old != current {
                result.insert(field.to_owned(), json!({"previous":old,"current":current}));
            }
        }
        result
    }
}

pub(crate) async fn attributes(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
) -> WebResult<Value> {
    Ok(Snapshot::load(app, db, repo, id, None).await?.attributes)
}

pub(crate) async fn before(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
) -> WebResult<Option<Snapshot>> {
    if webhooks::subscribed(db, repo.id, EVENT)
        .await
        .map_err(internal)?
    {
        return Snapshot::load(app, db, repo, id, None).await.map(Some);
    }
    Ok(None)
}

pub(crate) enum Change<'a> {
    Open,
    Update(Snapshot),
    Close(Snapshot),
    AutomaticClose {
        previous_updated_at: DateTime<Utc>,
    },
    Reopen(Snapshot),
    Merge {
        previous_updated_at: DateTime<Utc>,
    },
    Review(Snapshot),
    Approve,
    Withdraw,
    Push {
        before: Option<&'a str>,
        head: &'a str,
    },
}

pub(crate) async fn enqueue(
    app: &App,
    db: &mut PgConnection,
    repo: &Repo,
    id: Uuid,
    actor: &str,
    change: Change<'_>,
) -> WebResult<()> {
    if !webhooks::subscribed(db, repo.id, EVENT)
        .await
        .map_err(internal)?
    {
        return Ok(());
    }
    let mut current = Snapshot::load(app, db, repo, id, Some(&change)).await?;
    let user = payload::user(app, db, actor).await?;
    let actioned_at = date(Utc::now());
    let state_update = match &change {
        Change::Close(_) => Some(false),
        Change::Reopen(_) => Some(true),
        _ => None,
    };
    let (action, changes) = match change {
        Change::Open => {
            let attrs = &current.attributes;
            (
                "open",
                Map::from_iter([
                    (
                        "merge_status".to_owned(),
                        json!({"previous":"preparing","current":attrs["merge_status"]}),
                    ),
                    (
                        "updated_at".to_owned(),
                        json!({"previous":attrs["created_at"],"current":attrs["updated_at"]}),
                    ),
                    (
                        "prepared_at".to_owned(),
                        json!({"previous":null,"current":attrs["prepared_at"]}),
                    ),
                ]),
            )
        }
        Change::Update(previous) => ("update", current.changes(&previous)),
        Change::Close(previous) => ("close", current.changes(&previous)),
        Change::AutomaticClose {
            previous_updated_at,
        } => (
            "close",
            Map::from_iter([
                ("state_id".to_owned(), json!({"previous":1,"current":2})),
                (
                    "updated_at".to_owned(),
                    json!({"previous":date(previous_updated_at),"current":current.attributes["updated_at"]}),
                ),
            ]),
        ),
        Change::Reopen(previous) => ("reopen", current.changes(&previous)),
        Change::Review(previous) => {
            let mut changes = Map::new();
            if current.reviewers != previous.reviewers {
                changes.insert(
                    "reviewers".to_owned(),
                    json!({"previous":previous.reviewers,"current":current.reviewers}),
                );
            }
            ("update", changes)
        }
        Change::Merge {
            previous_updated_at,
        } => {
            let attrs = &current.attributes;
            (
                "merge",
                Map::from_iter([
                    (
                        "merge_commit_sha".to_owned(),
                        json!({"previous":null,"current":attrs["merge_commit_sha"]}),
                    ),
                    (
                        "merge_status".to_owned(),
                        json!({"previous":"unchecked","current":attrs["merge_status"]}),
                    ),
                    (
                        "state_id".to_owned(),
                        json!({"previous":1,"current":attrs["state_id"]}),
                    ),
                    (
                        "updated_at".to_owned(),
                        json!({"previous":date(previous_updated_at),"current":attrs["updated_at"]}),
                    ),
                ]),
            )
        }
        Change::Approve => ("approved", Map::new()),
        Change::Withdraw => ("unapproved", Map::new()),
        Change::Push { before, .. } => {
            if let Some(before) = before {
                current.attributes["oldrev"] = json!(before);
            }
            ("update", Map::new())
        }
    };
    current.attributes["action"] = json!(action);
    current.attributes["actioned_at"] = json!(actioned_at);
    let project = &current.attributes["target"];
    let mut event = json!({
        "object_kind":EVENT,"event_type":EVENT,"project":project,"repository":payload::repository(project),
        "user":user,"object_attributes":current.attributes,"labels":current.attributes["labels"],"changes":changes,
    });
    if !current.assignees.is_empty() {
        event["assignees"] = json!(current.assignees);
    }
    if !current.reviewers.is_empty() {
        event["reviewers"] = json!(current.reviewers);
    }
    webhooks::enqueue(db, repo.id, EVENT, &event)
        .await
        .map_err(internal)?;
    if let Some(reopened) = state_update {
        let attrs = &mut event["object_attributes"];
        attrs["action"] = json!("update");
        if reopened {
            let status = attrs["merge_status"].clone();
            attrs["merge_status"] = json!("unchecked");
            attrs["detailed_merge_status"] = json!("unchecked");
            if status != "unchecked" {
                event["changes"]["merge_status"] = json!({"previous":status,"current":"unchecked"});
            }
        }
        webhooks::enqueue(db, repo.id, EVENT, &event)
            .await
            .map_err(internal)?;
    }
    Ok(())
}

fn date(value: DateTime<Utc>) -> String {
    value.to_rfc3339_opts(SecondsFormat::Millis, true)
}
