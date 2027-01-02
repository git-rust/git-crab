use super::{ApiRequest, Design, WorkItemWidgetDesigns, graphql_error};
use crate::{
    access::{Permission, WebError, WebResult, authenticated_v4, internal, lock_token, missing},
    v4::{
        bad_request,
        graphql::multipart::{File, Files, MAX_FILES, Upload},
        groups, issues,
        wiki::attachments,
    },
};
use async_graphql::{Context, Error, ID, InputObject, Result, SimpleObject};
use axum::http::StatusCode;
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use std::collections::HashSet;

mod bundle;

#[derive(InputObject)]
pub(in crate::v4::graphql) struct DesignManagementUploadInput {
    project_path: ID,
    iid: ID,
    files: Vec<Upload>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct DesignManagementUploadPayload {
    designs: Vec<Design>,
    skipped_designs: Vec<Design>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

struct Saved {
    scope: WorkItemWidgetDesigns,
    version: Option<i64>,
    ids: Vec<i64>,
    skipped: HashSet<i64>,
}

pub(in crate::v4::graphql) async fn save(
    ctx: &Context<'_>,
    input: DesignManagementUploadInput,
) -> Result<DesignManagementUploadPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let files = ctx
        .data_opt::<Files>()
        .ok_or_else(|| Error::new("Expected a multipart upload"))?;
    let mut payload = DesignManagementUploadPayload {
        designs: vec![],
        skipped_designs: vec![],
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    };
    let iid = input
        .iid
        .parse::<i64>()
        .map_err(|_| Error::new("Invalid issue IID"))?;
    let saved = match persist(request, &input.project_path, iid, files, input.files).await {
        Ok(saved) => saved,
        Err(WebError(StatusCode::BAD_REQUEST, message)) => {
            payload.errors.push(message.to_owned());
            return Ok(payload);
        }
        Err(error) => return Err(graphql_error(error)),
    };
    let rows = saved
        .scope
        .load(request, saved.version, Some(&saved.ids))
        .await?;
    (payload.skipped_designs, payload.designs) = rows
        .into_iter()
        .partition(|d| saved.skipped.contains(&d.design_id));
    Ok(payload)
}

struct Change<'a> {
    file: &'a File,
    oid: String,
    id: i64,
    event: &'static str,
}

async fn changes<'a>(
    conn: &mut PgConnection,
    scope: WorkItemWidgetDesigns,
    files: &'a Files,
    uploads: Vec<Upload>,
) -> WebResult<(Saved, Vec<Change<'a>>)> {
    if uploads.is_empty() || uploads.len() > MAX_FILES {
        return Err(bad_request("Supply between 1 and 10 designs"));
    }
    let mut saved = Saved {
        scope,
        version: None,
        ids: vec![],
        skipped: HashSet::new(),
    };
    let mut actions = vec![];
    let mut names = HashSet::new();
    for upload in uploads {
        let file = files
            .get(&upload.0)
            .ok_or_else(|| bad_request("Missing design file"))?;
        if !names.insert(&file.name) {
            return Err(bad_request("Duplicate filenames are not allowed!"));
        }
        let mime = attachments::media_type(&file.bytes);
        if file.name.is_empty()
            || file.name.len() > 255
            || file.name.starts_with('.')
            || file.name.contains(['/', '\\'])
            || file.name.chars().any(char::is_control)
            || !mime.starts_with("image/")
            || mime_guess::from_path(&file.name).first_raw() != Some(mime)
        {
            return Err(bad_request("Invalid design image"));
        }
        let oid = format!("{:x}", Sha256::digest(&file.bytes));
        let existing:Option<(i64,Option<String>)>=sqlx::query_as(
            "SELECT d.id,(SELECT a.oid FROM issue_design_actions a WHERE a.design_id=d.id
             ORDER BY a.version_id DESC LIMIT 1) FROM issue_designs d WHERE d.issue_id=$1 AND d.filename=$2"
        ).bind(scope.issue).bind(&file.name).fetch_optional(&mut *conn).await.map_err(internal)?;
        let (id, previous) = if let Some(row) = existing {
            row
        } else {
            let id = sqlx::query_scalar(
                "INSERT INTO issue_designs(issue_id,iid,filename,imported)
                 SELECT $1,coalesce(max(d.iid),0)+1,$2,false FROM issue_designs d
                 JOIN forge_issues i ON i.id=d.issue_id WHERE i.project_id=$3 RETURNING id",
            )
            .bind(scope.issue)
            .bind(&file.name)
            .bind(scope.project)
            .fetch_one(&mut *conn)
            .await
            .map_err(internal)?;
            (id, None)
        };
        saved.ids.push(id);
        if previous.as_deref() == Some(oid.as_str()) {
            saved.skipped.insert(id);
        } else {
            actions.push(Change {
                file,
                id,
                oid,
                event: if previous.is_some() {
                    "modification"
                } else {
                    "creation"
                },
            });
        }
    }
    Ok((saved, actions))
}

async fn persist(
    request: &ApiRequest,
    path: &str,
    iid: i64,
    files: &Files,
    uploads: Vec<Upload>,
) -> WebResult<Saved> {
    let app = &request.app;
    let (actor, token) = authenticated_v4(&app.db, &request.headers).await?;
    let member = issues::Context::issue_member_for(app, actor, path).await?;
    if member.permission < Permission::Plan {
        return Err(missing());
    }
    let project = member.project.id;
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    // One linear, private design history per project. Serialize first uploads
    // too, when there is no project_design_bundles row to lock yet.
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('design:'||$1::uuid::text,0))")
        .bind(project)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    let issue: i64 =
        sqlx::query_scalar("SELECT id FROM forge_issues WHERE project_id=$1 AND iid=$2 FOR UPDATE")
            .bind(project)
            .bind(iid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?;
    lock_token(&mut tx, &member.actor, &token).await?;
    member.lock_issue_membership(&mut tx).await?;
    sqlx::query(
        "SELECT FROM forge_readable_issues($1,$2) i
        JOIN forge_projects p ON p.id=i.project_id WHERE i.id=$3 AND p.owner||'/'||p.name=$4",
    )
    .bind(&member.actor)
    .bind(project)
    .bind(issue)
    .bind(path)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    let scope = WorkItemWidgetDesigns { project, issue };
    let (mut saved, actions) = changes(&mut tx, scope, files, uploads).await?;
    if !actions.is_empty() {
        let _permit = app
            .transfers
            .try_acquire()
            .map_err(|_| WebError(StatusCode::SERVICE_UNAVAILABLE, "Repository is busy"))?;
        let (sha, parent) = bundle::append(&mut tx, &member, iid, &actions).await?;
        let version:i64=sqlx::query_scalar(
            "INSERT INTO issue_design_versions(issue_id,sha,author,created_at,parent_sha) VALUES($1,$2,$3,now(),$4) RETURNING id")
            .bind(issue).bind(sha).bind(&member.actor).bind(parent).fetch_one(&mut *tx).await.map_err(internal)?;
        for change in actions {
            sqlx::query(
                "INSERT INTO issue_design_actions(issue_id,version_id,design_id,event,oid,content)
                VALUES($1,$2,$3,$4,$5,$6)",
            )
            .bind(issue)
            .bind(version)
            .bind(change.id)
            .bind(change.event)
            .bind(change.oid)
            .bind(change.file.bytes.as_ref())
            .execute(&mut *tx)
            .await
            .map_err(internal)?;
        }
        saved.version = Some(version);
    }
    tx.commit().await.map_err(internal)?;
    Ok(saved)
}
