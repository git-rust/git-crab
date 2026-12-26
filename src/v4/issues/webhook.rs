use super::{Issue, read_issue};
use crate::{
    App,
    access::{WebResult, internal},
    v4::{integrations::delivery, webhooks::payload},
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Map, Value, json};
use sqlx::{FromRow, PgConnection, Postgres, Transaction};
use uuid::Uuid;

pub(super) async fn enabled(
    tx: &mut Transaction<'_, Postgres>,
    project: Uuid,
    confidential: Option<bool>,
) -> WebResult<bool> {
    sqlx::query_scalar(
        "SELECT EXISTS (SELECT FROM project_webhooks WHERE project_id=$1 AND (
            ($2 IS DISTINCT FROM true AND issues_events) OR
            ($2 IS DISTINCT FROM false AND confidential_issues_events)))
        OR ($2 IS DISTINCT FROM true AND EXISTS (SELECT FROM project_event_integrations($1,'issue')))
        OR ($2 IS DISTINCT FROM false AND EXISTS (SELECT FROM project_event_integrations($1,'confidential_issue')))",
    )
    .bind(project)
    .bind(confidential)
    .fetch_one(&mut **tx)
    .await
    .map_err(internal)
}

fn user(app: &App, id: i64, username: &str) -> Value {
    json!({"id":id,"name":username,"username":username,
        "avatar_url":format!("{}api/v4/users/{id}/avatar", app.origin),"email":"[REDACTED]"})
}

pub(super) use payload::Project;

#[derive(FromRow)]
pub(crate) struct ClosedIssue {
    iid: i64,
    closed_by: String,
    previous_updated_at: DateTime<Utc>,
}

pub(crate) async fn enqueue_closed(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    project: Uuid,
    issues: Vec<ClosedIssue>,
) -> WebResult<()> {
    if issues.is_empty() || !enabled(tx, project, None).await? {
        return Ok(());
    }
    let project = Project::load(tx, project).await?;
    for closed in issues {
        let issue = read_issue(tx, project.id, closed.iid).await?;
        enqueue(
            app,
            tx,
            &project,
            &closed.closed_by,
            &issue,
            Change::AutomaticClose {
                previous_updated_at: closed.previous_updated_at,
            },
        )
        .await?;
    }
    Ok(())
}

pub(super) struct Snapshot {
    attributes: Value,
    labels: Value,
    assignees: Vec<Value>,
}

pub(in crate::v4) async fn note_parent(
    app: &App,
    db: &mut PgConnection,
    project: &Project,
    iid: i64,
) -> WebResult<Value> {
    let issue = read_issue(db, project.id, iid).await?;
    let mut snapshot = Snapshot::load(app, db, project.id, project.api_id, &issue).await?;
    snapshot.attributes["type"] = json!(match issue.issue_type.as_str() {
        "task" => "Task",
        "incident" => "Incident",
        _ => "Issue",
    });
    snapshot.attributes["description"] = json!(crate::v4::notes::webhook::absolute_image_urls(
        &issue.description,
        &app.origin,
        project.api_id,
    ));
    snapshot.attributes["url"] = json!(issue.web_url(app, &project.path));
    snapshot.attributes["labels"] = snapshot.labels;
    snapshot.attributes["updated_by_id"] = Value::Null;
    Ok(snapshot.attributes)
}

impl Snapshot {
    pub(super) async fn load(
        app: &App,
        db: &mut PgConnection,
        project: Uuid,
        project_api_id: i64,
        issue: &Issue,
    ) -> WebResult<Self> {
        let labels: Value = sqlx::query_scalar(
            "SELECT coalesce(jsonb_agg(jsonb_build_object('id',l.id,'title',l.name,'color',l.color,
                'project_id',$3::bigint,'created_at',NULL,'updated_at',NULL,'template',false,
                'description',l.description,'type','ProjectLabel','group_id',NULL)
                ORDER BY l.id), '[]'::jsonb)
             FROM issue_labels x JOIN project_labels l ON l.id=x.label_id
             WHERE x.project_id=$1 AND x.issue_iid=$2",
        )
        .bind(project)
        .bind(issue.iid)
        .bind(project_api_id)
        .fetch_one(db)
        .await
        .map_err(internal)?;
        let attributes = json!({
            "id":issue.id,"iid":issue.iid,"project_id":project_api_id,"author_id":issue.author_id,
            "title":issue.title,"description":issue.description,"confidential":issue.confidential,
            "type":"Issue","state":if issue.is_closed {"closed"} else {"opened"},
            "state_id":if issue.is_closed {2} else {1},
            "created_at":issue.created_at.to_rfc3339_opts(SecondsFormat::Millis,true),
            "updated_at":issue.updated_at.to_rfc3339_opts(SecondsFormat::Millis,true),
            "closed_at":issue.closed_at.map(|date| date.to_rfc3339_opts(SecondsFormat::Millis,true)),
            "due_date":issue.due_date,"milestone_id":issue.milestone.as_ref().map(|m| &m["id"]),
            "assignee_id":issue.assignee_id,"assignee_ids":issue.assignee_id.into_iter().collect::<Vec<_>>(),
            "discussion_locked":issue.discussion_locked,"start_date":issue.start_date,"last_edited_at":null,"last_edited_by_id":null,
            "relative_position":null,"moved_to_id":null,"duplicated_to_id":null,
            "time_estimate":0,"total_time_spent":0,"time_change":0,
            "human_total_time_spent":null,"human_time_estimate":null,"human_time_change":null,
            "severity":"unknown","customer_relations_contacts":[],
        });
        let assignees = issue
            .assignee_id
            .zip(issue.assignee_name.as_deref())
            .map(|(id, name)| user(app, id, name))
            .into_iter()
            .collect();
        Ok(Self {
            attributes,
            labels,
            assignees,
        })
    }

    fn changes(&self, previous: Option<&Self>) -> Map<String, Value> {
        let mut changes = Map::new();
        let grants_public_visibility = self.attributes["confidential"] == false
            && previous.is_some_and(|old| old.attributes["confidential"] == true);
        let defaults = json!({"confidential":false,"state_id":1});
        let old = previous.map_or(&defaults, |old| &old.attributes);
        for field in [
            "id",
            "iid",
            "project_id",
            "author_id",
            "title",
            "description",
            "confidential",
            "state_id",
            "created_at",
            "updated_at",
            "closed_at",
            "start_date",
            "due_date",
            "milestone_id",
            "assignee_id",
        ] {
            // An ordinary hook may report the new public issue, but does not
            // receive the contents of the earlier confidential revision.
            if grants_public_visibility && field != "confidential" {
                continue;
            }
            if old[field] != self.attributes[field] {
                changes.insert(
                    field.to_owned(),
                    json!({"previous":old[field],"current":self.attributes[field]}),
                );
            }
        }
        if let Some(previous) = previous.filter(|_| !grants_public_visibility) {
            if previous.labels != self.labels {
                changes.insert(
                    "labels".to_owned(),
                    json!({"previous":previous.labels,"current":self.labels}),
                );
            }
            if previous.assignees != self.assignees {
                changes.insert(
                    "assignees".to_owned(),
                    json!({"previous":previous.assignees,"current":self.assignees}),
                );
            }
        }
        changes
    }
}

pub(super) enum Change<'a> {
    Created,
    Edited { action: &'a str, previous: Snapshot },
    AutomaticClose { previous_updated_at: DateTime<Utc> },
}

impl Change<'_> {
    fn describe(&self, current: &Snapshot) -> (&str, Map<String, Value>) {
        match self {
            Self::Created => ("open", current.changes(None)),
            Self::Edited { action, previous } => (action, current.changes(Some(previous))),
            Self::AutomaticClose {
                previous_updated_at,
            } => {
                let mut changes = Map::from_iter([
                    ("state_id".to_owned(), json!({"previous":1,"current":2})),
                    (
                        "closed_at".to_owned(),
                        json!({"previous":null,"current":current.attributes["closed_at"]}),
                    ),
                ]);
                let previous = previous_updated_at.to_rfc3339_opts(SecondsFormat::Millis, true);
                let updated = &current.attributes["updated_at"];
                if updated != &previous {
                    changes.insert(
                        "updated_at".to_owned(),
                        json!({"previous":previous,"current":updated}),
                    );
                }
                ("close", changes)
            }
        }
    }
}

pub(super) async fn enqueue(
    app: &App,
    tx: &mut Transaction<'_, Postgres>,
    project: &Project,
    username: &str,
    issue: &Issue,
    change: Change<'_>,
) -> WebResult<()> {
    let actor: i64 = sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1")
        .bind(username)
        .fetch_one(&mut **tx)
        .await
        .map_err(internal)?;
    let event = if issue.confidential {
        "confidential_issue"
    } else {
        "issue"
    };
    let mut current = Snapshot::load(app, tx, project.id, project.api_id, issue).await?;
    let (action, changes) = change.describe(&current);
    current.attributes["action"] = json!(action);
    current.attributes["url"] = json!(issue.web_url(app, &project.path));
    current.attributes["labels"] = current.labels.clone();
    current.attributes["updated_by_id"] = json!((action == "update").then_some(actor));
    let project_attrs = project.attributes(app)?;
    let mut payload = json!({
        "object_kind":"issue","event_type":event,"user":user(app,actor,username),
        "object_attributes":current.attributes,"labels":current.labels,"changes":changes,
        "project":project_attrs,"repository":payload::repository(&project_attrs),
    });
    if !current.assignees.is_empty() {
        payload["assignees"] = json!(current.assignees);
    }
    sqlx::query(
        "WITH destinations AS MATERIALIZED (
            SELECT id FROM project_webhooks WHERE project_id=$1
              AND CASE WHEN $2 THEN confidential_issues_events ELSE issues_events END
            ORDER BY id FOR SHARE
        )
        INSERT INTO pipeline_webhook_deliveries(hook_id,event_id,event_type,payload)
            SELECT id,$3,$4,$5 FROM destinations",
    )
    .bind(project.id)
    .bind(issue.confidential)
    .bind(Uuid::new_v4())
    .bind(event)
    .bind(&payload)
    .execute(&mut **tx)
    .await
    .map_err(internal)?;
    delivery::enqueue(tx, project.id, event, &payload)
        .await
        .map_err(internal)
}
