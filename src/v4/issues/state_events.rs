use super::{Context, snapshot};
use crate::{
    App,
    access::{WebResult, identify_v4, internal, missing},
    v4::{Pagination, profiles},
};
use axum::{
    Json,
    extract::{OriginalUri, Path, Query, State},
    http::HeaderMap,
    response::Response,
};
use chrono::{DateTime, Utc};
use serde_json::{Value, json};

const SELECT: &str =
    "SELECT e.id,e.issue_id,e.source_commit,e.author,e.state,e.created_at,a.api_id AS author_id
    FROM issue_state_events e JOIN accounts a ON a.username=e.author WHERE e.issue_id=$1";

#[derive(sqlx::FromRow)]
struct Event {
    id: i64,
    issue_id: i64,
    source_commit: Option<String>,
    author: String,
    author_id: i64,
    state: String,
    created_at: DateTime<Utc>,
}

impl Event {
    fn json(&self, app: &App) -> Value {
        json!({
            "id": self.id,
            "user": profiles::basic(app, self.author_id, &self.author),
            "created_at": self.created_at,
            "resource_type": "Issue",
            "resource_id": self.issue_id,
            "source_commit": self.source_commit,
            "source_merge_request_id": null,
            "state": self.state,
        })
    }
}

async fn context(app: &App, headers: &HeaderMap, id: &str) -> WebResult<Context> {
    let actor = identify_v4(&app.db, headers).await?;
    Context::reader_for(app, actor, id).await
}

pub(in crate::v4) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    OriginalUri(uri): OriginalUri,
    Path((id, iid)): Path<(String, i64)>,
    Query(pagination): Query<Pagination>,
) -> WebResult<Response> {
    let ctx = context(&app, &headers, &id).await?;
    let page = pagination.validate()?;
    let mut tx = snapshot(&app.db).await?;
    let issue_id = ctx.readable_issue_id(&mut tx, iid).await?;
    let total: i64 =
        sqlx::query_scalar("SELECT count(*) FROM issue_state_events WHERE issue_id=$1")
            .bind(issue_id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)?;
    let events: Vec<Event> = sqlx::query_as(&format!(
        "{SELECT} ORDER BY e.gitlab_source_id NULLS LAST,e.id LIMIT $2 OFFSET $3"
    ))
    .bind(issue_id)
    .bind(i64::from(page.size))
    .bind(page.offset() as i64)
    .fetch_all(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    page.response(
        &app.origin,
        &uri,
        events.iter().map(|event| event.json(&app)).collect(),
        total as u64,
    )
}

pub(in crate::v4) async fn detail(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, iid, event_id)): Path<(String, i64, i64)>,
) -> WebResult<Json<Value>> {
    let ctx = context(&app, &headers, &id).await?;
    let mut tx = snapshot(&app.db).await?;
    let issue_id = ctx.readable_issue_id(&mut tx, iid).await?;
    let event: Event = sqlx::query_as(&format!("{SELECT} AND e.id=$2"))
        .bind(issue_id)
        .bind(event_id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(internal)?
        .ok_or_else(missing)?;
    tx.commit().await.map_err(internal)?;
    Ok(Json(event.json(&app)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        access::random_credential,
        ci, lfs,
        v4::{
            input::{Input, WriteError, WriteResult},
            issues::edit,
            members::Assignment,
            metadata::Kind,
        },
    };
    use anyhow::{Result, anyhow};
    use axum::{body::to_bytes, http::StatusCode, response::IntoResponse};
    use sqlx::PgPool;
    use std::{sync::Arc, time::Duration};
    use tokio::sync::Semaphore;
    use uuid::Uuid;

    async fn account(db: &PgPool, name: &str) -> Result<HeaderMap> {
        let (token, digest) = random_credential("fg_");
        sqlx::query("INSERT INTO accounts(username,token_digest) VALUES($1,$2)")
            .bind(name)
            .bind(digest.as_slice())
            .execute(db)
            .await?;
        let mut headers = HeaderMap::new();
        headers.insert("private-token", token.parse()?);
        Ok(headers)
    }

    fn ok<T>(result: WebResult<T>) -> Result<T> {
        result.map_err(|error| anyhow!("{}: {}", error.0, error.1))
    }

    async fn edited(result: WriteResult<Response>) -> Result<Value> {
        let response = result.unwrap_or_else(IntoResponse::into_response);
        assert_eq!(response.status(), StatusCode::OK);
        Ok(serde_json::from_slice(
            &to_bytes(response.into_body(), 8_192).await?,
        )?)
    }

    #[test]
    #[ignore = "requires DATABASE_URL for a disposable PostgreSQL cluster with CREATEDB"]
    fn manual_state_events() -> Result<()> {
        use sqlx_core::testing::{TestArgs, TestFn};
        static MIGRATOR: gitcrab_schema::Migrator = gitcrab_schema::migrator();
        let mut args = TestArgs::new(concat!(module_path!(), "::manual_state_events"));
        args.migrator(&MIGRATOR);
        let test: fn(PgPool) -> _ = check_manual_state_events;
        test.run_test(args)
    }

    async fn check_manual_state_events(db: PgPool) -> Result<()> {
        let owner = account(&db, "owner").await?;
        let reporter = account(&db, "reporter").await?;
        let inherited = account(&db, "inherited").await?;
        let outsider = account(&db, "outsider").await?;
        let group: i64 = sqlx::query_scalar(
            "INSERT INTO namespaces(kind,path,name,visibility) VALUES('group','state-tests','State tests','public')
             RETURNING id",
        )
        .fetch_one(&db)
        .await?;
        sqlx::query(
            "INSERT INTO group_members(namespace_id,username,access_level)
             VALUES($1,'owner',50),($1,'inherited',20)",
        )
        .bind(group)
        .execute(&db)
        .await?;
        let project_id = Uuid::new_v4();
        let number: i64 = sqlx::query_scalar(
            "INSERT INTO forge_projects(id,owner,name,ready) VALUES($1,'state-tests','demo',true)
             RETURNING api_id",
        )
        .bind(project_id)
        .fetch_one(&db)
        .await?;
        sqlx::query(
            "INSERT INTO forge_issues(project_id,iid,title,author,confidential)
             VALUES($1,2,'Ordinary issue','owner',false),($1,3,'Confidential issue','owner',true)",
        )
        .bind(project_id)
        .execute(&db)
        .await?;
        sqlx::query("INSERT INTO members(project_id,username,role) VALUES($1,'reporter','reader')")
            .bind(project_id)
            .execute(&db)
            .await?;
        let issue_id: i64 = sqlx::query_scalar(
            "INSERT INTO forge_issues(project_id,iid,title,author) VALUES($1,1,'Reporter issue','reporter') RETURNING id",
        )
        .bind(project_id)
        .fetch_one(&db)
        .await?;
        let temp = tempfile::tempdir()?;
        let repos = Arc::new(temp.path().to_path_buf());
        let app = App {
            ci_key: Arc::new(ci::secrets::Key::load(&repos, &db).await?),
            db: db.clone(),
            repos,
            transfers: Arc::new(Semaphore::new(1)),
            max_git_request_bytes: 128 * 1024 * 1024,
            ssh_info: None,
            origin: "http://localhost/".parse()?,
            probe: Default::default(),
            disk_probe: Arc::new(Semaphore::new(1)),
            passkeys: Default::default(),
            lfs_signer: lfs::grants::Signer::new(),
            ci_remote: ci::remote::Fetch::new("", None)?,
            webhook_remote: ci::remote::Fetch::new("", None)?,
            npm_package_requests_forwarding: true,
            lock_npm_package_requests_forwarding: false,
            pypi_package_requests_forwarding: true,
            lock_pypi_package_requests_forwarding: false,
            npm_allow_packages_in_multiple_projects: false,
            package_delete_protection: false,
            gravatar_enabled: true,
            pages: None,
            registry_signer: None,
            registry_public_url: None,
            registry_api_url: None,
            stock_ce_assets: None,
        };
        let project = number.to_string();
        let update = |actor: &HeaderMap, iid, input| {
            edit(
                State(app.clone()),
                actor.clone(),
                Path((project.clone(), iid)),
                Input(serde_json::from_value(input).unwrap()),
            )
        };
        let change =
            |actor: &HeaderMap, iid, event| update(actor, iid, json!({"state_event": event}));
        assert!(matches!(
            change(&outsider, 1, "close").await,
            Err(WriteError::Access(error)) if error.0 == StatusCode::NOT_FOUND
        ));
        let (first, repeat) =
            tokio::join!(change(&reporter, 1, "close"), change(&reporter, 1, "close"));
        let closed = edited(first).await?;
        let unchanged = edited(repeat).await?;
        assert_eq!(closed["state"], "closed");
        assert_eq!(closed["closed_at"], unchanged["closed_at"]);
        let reopened = edited(change(&reporter, 1, "reopen").await).await?;
        assert_eq!(reopened["state"], "opened");
        assert_eq!(reopened["user_notes_count"], 0);
        let still_open = edited(change(&owner, 1, "reopen").await).await?;
        assert_eq!(still_open["state"], "opened");

        let rows: Vec<(i64, String, String)> =
            sqlx::query_as("SELECT issue_id,author,state FROM issue_state_events ORDER BY id")
                .fetch_all(&db)
                .await?;
        assert_eq!(
            rows,
            [
                (issue_id, "reporter".to_owned(), "closed".to_owned()),
                (issue_id, "reporter".to_owned(), "reopened".to_owned()),
            ],
        );
        let uri =
            format!("/api/v4/projects/{project}/issues/1/resource_state_events?page=2&per_page=1");
        let response = ok(list(
            State(app.clone()),
            reporter.clone(),
            OriginalUri(uri.parse()?),
            Path((project.clone(), 1)),
            Query(Pagination {
                page: Some("2".into()),
                per_page: Some("1".into()),
            }),
        )
        .await)?;
        assert_eq!(response.headers()["x-total"].to_str()?, "2");
        let body: Value = serde_json::from_slice(&to_bytes(response.into_body(), 8_192).await?)?;
        assert_eq!(body.as_array().unwrap().len(), 1);
        assert_eq!(body[0]["state"], "reopened");
        assert_eq!(body[0]["user"]["username"], "reporter");
        assert_eq!(body[0]["resource_id"], issue_id);

        sqlx::query(
            "INSERT INTO issue_notes(issue_id,author,body) VALUES($1,'owner','Ordinary note')",
        )
        .bind(issue_id)
        .execute(&db)
        .await?;
        let activity: Vec<(String, bool)> = sqlx::query_as(
            "SELECT body,system FROM issue_activity WHERE issue_id=$1 ORDER BY created_at,id",
        )
        .bind(issue_id)
        .fetch_all(&db)
        .await?;
        assert_eq!(
            activity,
            [
                ("closed".to_owned(), true),
                ("reopened".to_owned(), true),
                ("Ordinary note".to_owned(), false)
            ],
        );

        let confidential = edited(change(&reporter, 3, "close").await).await?;
        assert_eq!(confidential["state"], "closed");
        let changed = edited(
            update(
                &reporter,
                2,
                json!({"state_event": "close", "title": "Changed"}),
            )
            .await,
        )
        .await?;
        assert_eq!(changed["title"], "Changed");
        assert_eq!(changed["state"], "closed");
        let reopened = edited(
            update(
                &reporter,
                2,
                json!({"state_event": "reopen", "title": "Ordinary issue"}),
            )
            .await,
        )
        .await?;
        assert_eq!(reopened["state"], "opened");
        let reporter_id: i64 =
            sqlx::query_scalar("SELECT api_id FROM accounts WHERE username='reporter'")
                .fetch_one(&db)
                .await?;
        let mut assigning = db.begin().await?;
        let blocker: i32 = sqlx::query_scalar(
            "SELECT pg_backend_pid() FROM forge_issues WHERE project_id=$1 AND iid=2 FOR UPDATE",
        )
        .bind(project_id)
        .fetch_one(&mut *assigning)
        .await?;
        let closing = tokio::spawn(change(&reporter, 2, "close"));
        tokio::time::timeout(Duration::from_secs(5), async {
            while !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database()
                  AND $1=ANY(pg_blocking_pids(pid)))",
            )
            .bind(blocker)
            .fetch_one(&db)
            .await?
            {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            Ok::<_, sqlx::Error>(())
        })
        .await??;
        sqlx::query("SET LOCAL lock_timeout='2s'")
            .execute(&mut *assigning)
            .await?;
        let assignment: Assignment = serde_json::from_value(json!({"assignee_id": reporter_id}))?;
        assert!(ok(assignment
            .apply(&mut assigning, project_id, Kind::Issue, 2, "owner")
            .await)?);
        assigning.commit().await?;
        let closed = edited(closing.await?).await?;
        assert_eq!(closed["state"], "closed");
        assert_eq!(closed["title"], "Ordinary issue");
        assert_eq!(closed["assignee"]["username"], "reporter");
        assert!(closed.get("user_permissions").is_none());
        let reopened = edited(change(&reporter, 2, "reopen").await).await?;
        assert_eq!(reopened["state"], "opened");
        let closed = edited(change(&inherited, 2, "close").await).await?;
        assert_eq!(closed["state"], "closed");
        let reopened = edited(change(&inherited, 2, "reopen").await).await?;
        assert_eq!(reopened["state"], "opened");
        sqlx::query("UPDATE forge_projects SET visibility='public' WHERE id=$1")
            .bind(project_id)
            .execute(&db)
            .await?;
        assert!(matches!(
            change(&outsider, 2, "close").await,
            Err(WriteError::Access(error)) if error.0 == StatusCode::FORBIDDEN
        ));
        assert!(matches!(
            change(&outsider, 3, "close").await,
            Err(WriteError::Access(error)) if error.0 == StatusCode::NOT_FOUND
        ));
        let total: i64 = sqlx::query_scalar("SELECT count(*) FROM issue_state_events")
            .fetch_one(&db)
            .await?;
        assert_eq!(total, 9);
        Ok(())
    }
}
