use super::{provider, repository_path, rules};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    container_registry::{repository_delete_token, repository_maintenance_read_token},
    v4::{bad_request, groups, input::Input, issues, present},
};
use axum::{
    body::{Body, to_bytes},
    extract::{FromRequest, Path, Query, Request, State},
    http::{HeaderMap, StatusCode},
};
use chrono::{DateTime, TimeDelta, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::PgConnection;
use std::{collections::HashSet, time::Duration};
use uuid::Uuid;

const MAX_DELETES: usize = 32;

#[derive(Clone, Deserialize, Serialize)]
struct Policy {
    cadence: String,
    enabled: bool,
    keep_n: Option<usize>,
    older_than: Option<String>,
    name_regex: Option<String>,
    name_regex_keep: Option<String>,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            cadence: "1d".into(),
            enabled: false,
            keep_n: Some(10),
            older_than: Some("90d".into()),
            name_regex: Some(".*".into()),
            name_regex_keep: None,
        }
    }
}

#[derive(Deserialize)]
pub(in crate::v4) struct PolicyChange {
    cadence: Option<String>,
    enabled: Option<bool>,
    #[serde(default, deserialize_with = "present")]
    keep_n: Option<Option<usize>>,
    #[serde(default, deserialize_with = "present")]
    older_than: Option<Option<String>>,
    #[serde(default, deserialize_with = "present")]
    name_regex: Option<Option<String>>,
    #[serde(default, deserialize_with = "present")]
    name_regex_keep: Option<Option<String>>,
}

pub(in crate::v4) fn default_policy(created: DateTime<Utc>) -> Value {
    let mut value = json!(Policy::default());
    value["next_run_at"] = json!(created + TimeDelta::days(1));
    value
}

fn cadence(value: &str) -> WebResult<TimeDelta> {
    let days = match value {
        "1d" => 1,
        "7d" => 7,
        "14d" => 14,
        "1month" => 30,
        "3month" => 90,
        _ => return Err(bad_request("Invalid container expiration cadence")),
    };
    Ok(TimeDelta::days(days))
}

pub(in crate::v4) async fn change_policy(
    app: &App,
    db: &mut PgConnection,
    id: Uuid,
    change: PolicyChange,
) -> WebResult<()> {
    if app.registry_signer.is_none() {
        return Err(WebError(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Registry is not enabled",
        ));
    }
    let old: Option<Value> = sqlx::query_scalar(
        "SELECT coalesce((SELECT settings FROM container_registry_expiration_policies WHERE project_id=$1),
        (SELECT container_expiration_policy FROM gitlab_project_policy_imports WHERE target_project=$1))",
    )
    .bind(id).fetch_one(&mut *db).await.map_err(internal)?;
    let mut policy: Policy = old
        .map(serde_json::from_value)
        .transpose()
        .map_err(internal)?
        .unwrap_or_default();
    if let Some(value) = change.enabled {
        policy.enabled = value;
    }
    if let Some(value) = change.cadence {
        policy.cadence = value;
    }
    if let Some(value) = change.keep_n {
        policy.keep_n = value;
    }
    if let Some(value) = change.older_than {
        policy.older_than = value;
    }
    if let Some(value) = change.name_regex {
        policy.name_regex = value;
    }
    if let Some(value) = change.name_regex_keep {
        policy.name_regex_keep = value;
    }
    if !matches!(policy.keep_n, None | Some(1 | 5 | 10 | 25 | 50 | 100))
        || policy.older_than.as_deref().is_some_and(|age| {
            !matches!(
                age,
                "1d" | "3d"
                    | "7d"
                    | "14d"
                    | "30d"
                    | "60d"
                    | "90d"
                    | "180d"
                    | "365d"
                    | "730d"
                    | "1095d"
            )
        })
    {
        return Err(bad_request("Invalid container expiration policy limit"));
    }
    if policy.enabled {
        policy.filters()?.validate()?;
        if app.registry_api_url.is_none() {
            return Err(WebError(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Configure the Registry API origin to enable cleanup",
            ));
        }
    }
    let next = Utc::now() + cadence(&policy.cadence)?;
    sqlx::query(
        "INSERT INTO container_registry_expiration_policies(project_id,settings,next_run_at)
        VALUES($1,$2,$3) ON CONFLICT(project_id) DO UPDATE SET settings=$2,next_run_at=$3",
    )
    .bind(id)
    .bind(json!(policy))
    .bind(next)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

#[derive(Default, Deserialize)]
pub(super) struct Bulk {
    name_regex: Option<String>,
    name_regex_delete: Option<String>,
    name_regex_keep: Option<String>,
    keep_n: Option<usize>,
    older_than: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct Filters {
    delete: String,
    keep: Option<String>,
    keep_n: Option<usize>,
    older_than: Option<String>,
    erase: bool,
}

impl Policy {
    fn filters(&self) -> WebResult<Filters> {
        let delete = self
            .name_regex
            .clone()
            .filter(|value| !value.is_empty())
            .ok_or_else(|| bad_request("Provide a tag pattern to delete"))?;
        Ok(Filters {
            delete,
            keep: self.name_regex_keep.clone(),
            keep_n: self.keep_n,
            older_than: self.older_than.clone(),
            erase: false,
        })
    }
}

impl Filters {
    fn validate(&self) -> WebResult<()> {
        self.patterns()?;
        self.age()?;
        if self.keep_n.is_some_and(|value| value > 10_000) {
            return Err(bad_request("Invalid cleanup keep count"));
        }
        Ok(())
    }

    fn patterns(&self) -> WebResult<(regex::Regex, Option<regex::Regex>)> {
        let compile = |value: &str| {
            if value.len() > 255 || value.chars().any(char::is_control) {
                return Err(bad_request("Invalid cleanup tag pattern"));
            }
            rules::pattern(&format!(r"\A(?:{value})\z"))
        };
        Ok((
            compile(&self.delete)?,
            self.keep
                .as_deref()
                .filter(|value| !value.is_empty())
                .map(compile)
                .transpose()?,
        ))
    }

    fn age(&self) -> WebResult<Option<TimeDelta>> {
        let Some(value) = &self.older_than else {
            return Ok(None);
        };
        let split = value
            .find(|c: char| !c.is_ascii_digit())
            .ok_or_else(|| bad_request("Invalid tag age"))?;
        let amount: i64 = value[..split]
            .parse()
            .map_err(|_| bad_request("Invalid tag age"))?;
        let multiplier = match &value[split..] {
            "h" => 3600,
            "d" => 86400,
            "w" => 604800,
            "month" => 2592000,
            "year" => 31536000,
            _ => return Err(bad_request("Invalid tag age")),
        };
        let seconds = amount
            .checked_mul(multiplier)
            .filter(|seconds| *seconds <= 315360000)
            .ok_or_else(|| bad_request("Invalid tag age"))?;
        Ok(Some(TimeDelta::seconds(seconds)))
    }

    fn selection<'a>(
        &self,
        tags: &'a provider::Tags,
        blocked: &[&str],
        now: DateTime<Utc>,
    ) -> WebResult<Vec<&'a provider::Tag>> {
        let (remove, retain) = self.patterns()?;
        let age = self.age()?;
        let mut candidates: Vec<_> = tags
            .entries
            .iter()
            .filter(|tag| {
                (self.erase || tag.name != "latest")
                    && remove.is_match(&tag.name)
                    && retain
                        .as_ref()
                        .is_none_or(|retain| !retain.is_match(&tag.name))
            })
            .collect();
        candidates.sort_unstable_by(|a, b| {
            b.changed_at()
                .unwrap_or(now)
                .cmp(&a.changed_at().unwrap_or(now))
                .then_with(|| a.name.cmp(&b.name))
        });
        let protected = blocked
            .iter()
            .map(|pattern| rules::pattern(pattern))
            .collect::<WebResult<Vec<_>>>()?;
        let mut selected = Vec::new();
        for tag in candidates.into_iter().skip(self.keep_n.unwrap_or(0)) {
            if age.is_some_and(|age| tag.changed_at().is_none_or(|at| at >= now - age)) {
                continue;
            }
            if !protected.iter().any(|pattern| pattern.is_match(&tag.name)) {
                selected.push(tag);
            }
        }
        Ok(selected)
    }
}

pub(super) async fn repository_name(
    db: &mut PgConnection,
    project: Uuid,
    repo: i64,
) -> WebResult<String> {
    sqlx::query_scalar(
        "SELECT name FROM container_registry_repositories WHERE id=$1 AND project_id=$2",
    )
    .bind(repo)
    .bind(project)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)
}

pub(super) async fn one(
    State(app): State<App>,
    headers: HeaderMap,
    Path((path, repo, tag)): Path<(String, i64, String)>,
) -> WebResult<StatusCode> {
    if !provider::valid_tag(&tag) {
        return Err(missing());
    }
    let (mut db, project, actor) =
        rules::write_project(&app, &headers, &path, Permission::Write).await?;
    let level = project
        .direct_level
        .max(project.group_level)
        .unwrap_or_default() as i16;
    let name = repository_name(&mut db, project.id, repo).await?;
    let name = repository_path(&project, &name);
    let origin = app
        .registry_api_url
        .as_ref()
        .ok_or_else(provider::unavailable)?;
    let signer = app.registry_signer.as_ref().ok_or_else(missing)?;
    let token = repository_delete_token(signer, &mut db, &actor, &name, project.id, level).await?;
    if !provider::delete(origin, &name, &token, &tag).await? {
        return Err(missing());
    }
    db.commit().await.map_err(internal)?;
    Ok(StatusCode::OK)
}

pub(super) async fn bulk(
    State(app): State<App>,
    headers: HeaderMap,
    Path((path, repo)): Path<(String, i64)>,
    Query(query): Query<Bulk>,
    request: Request,
) -> WebResult<StatusCode> {
    let (parts, body) = request.into_parts();
    let bytes = to_bytes(body, 64 * 1024)
        .await
        .map_err(|_| bad_request("Invalid registry cleanup parameters"))?;
    let form = if bytes.is_empty() {
        Bulk::default()
    } else {
        Input::<Bulk>::from_request(Request::from_parts(parts, Body::from(bytes)), &app)
            .await
            .map_err(|_| bad_request("Invalid registry cleanup parameters"))?
            .0
    };
    let filters = Filters {
        delete: form
            .name_regex_delete
            .or(query.name_regex_delete)
            .or(form.name_regex)
            .or(query.name_regex)
            .ok_or_else(|| bad_request("Provide a tag pattern to delete"))?,
        keep: form.name_regex_keep.or(query.name_regex_keep),
        keep_n: form.keep_n.or(query.keep_n),
        older_than: form.older_than.or(query.older_than),
        erase: false,
    };
    enqueue(app, headers, path, repo, filters).await
}

pub(super) async fn repository(
    State(app): State<App>,
    headers: HeaderMap,
    Path((path, repo)): Path<(String, i64)>,
) -> WebResult<StatusCode> {
    enqueue(
        app,
        headers,
        path,
        repo,
        Filters {
            delete: ".*".into(),
            keep: None,
            keep_n: None,
            older_than: None,
            erase: true,
        },
    )
    .await
}

async fn enqueue(
    app: App,
    headers: HeaderMap,
    path: String,
    repo: i64,
    filters: Filters,
) -> WebResult<StatusCode> {
    let (mut db, project, actor) =
        rules::write_project(&app, &headers, &path, Permission::Maintain).await?;
    repository_name(&mut db, project.id, repo).await?;
    filters.validate()?;
    if app.registry_api_url.is_none() {
        return Err(provider::unavailable());
    }
    if filters.erase {
        let limits = rules::read(&mut db, project.id).await?;
        let level = project
            .direct_level
            .max(project.group_level)
            .unwrap_or_default() as i16;
        if !rules::denied(&limits, level, &["delete"])["delete"].is_empty() {
            return Err(issues::forbidden());
        }
    }
    let allowed = sqlx::query("UPDATE container_registry_repositories SET cleanup_requested_at=now()
        WHERE id=$1 AND (cleanup_requested_at IS NULL OR cleanup_requested_at<now()-interval '1 hour')
        AND NOT EXISTS(SELECT FROM container_registry_cleanups c WHERE c.repository_id=$1 AND NOT c.scheduled)")
        .bind(repo).execute(&mut *db).await.map_err(internal)?.rows_affected();
    if allowed == 0 {
        return Err(bad_request(
            "Cleanup can run at most once an hour for a repository",
        ));
    }
    sqlx::query("INSERT INTO container_registry_cleanups(repository_id,actor,parameters,scheduled)
        VALUES($1,$2,$3,false) ON CONFLICT(repository_id) DO UPDATE SET actor=$2,parameters=$3,scheduled=false,run_at=now()")
        .bind(repo).bind(actor).bind(json!(filters)).execute(&mut *db).await.map_err(internal)?;
    db.commit().await.map_err(internal)?;
    Ok(StatusCode::ACCEPTED)
}

pub(crate) async fn worker(app: App) {
    if app.registry_signer.is_none() || app.registry_api_url.is_none() {
        return std::future::pending().await;
    }
    let mut tick = tokio::time::interval(Duration::from_secs(3));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tick.tick().await;
        let mut healthy = true;
        if let Err(error) = schedule(&app).await {
            healthy = false;
            eprintln!("Registry cleanup scheduler: {}", error.1);
        }
        if let Err(error) = work(&app).await {
            healthy = false;
            eprintln!("Registry cleanup worker: {}", error.1);
        }
        app.probe.workers.registry_cleanup.record(healthy);
    }
}

async fn schedule(app: &App) -> WebResult<()> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let item: Option<(Uuid, sqlx::types::Json<Policy>)> = sqlx::query_as(
        "SELECT p.id,c.settings FROM container_registry_expiration_policies c JOIN forge_projects p ON p.id=c.project_id
         WHERE c.settings->'enabled'='true'::jsonb AND c.next_run_at<=now() AND p.ready AND NOT p.archived AND NOT forge_group_archived(p.namespace_id)
         AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id) AND p.container_registry_access_level<>'disabled'
         ORDER BY c.next_run_at LIMIT 1 FOR UPDATE OF p SKIP LOCKED")
        .fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some((id, sqlx::types::Json(policy))) = item else {
        return Ok(());
    };
    let filters = policy.filters()?;
    sqlx::query("INSERT INTO container_registry_cleanups(repository_id,parameters,scheduled)
         SELECT id,$2,true FROM container_registry_repositories WHERE project_id=$1 ON CONFLICT DO NOTHING")
        .bind(id).bind(json!(filters)).execute(&mut *tx).await.map_err(internal)?;
    let next = Utc::now() + cadence(&policy.cadence)?;
    sqlx::query(
        "UPDATE container_registry_expiration_policies SET next_run_at=$2 WHERE project_id=$1",
    )
    .bind(id)
    .bind(next)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    tx.commit().await.map_err(internal)
}

#[derive(sqlx::FromRow)]
struct Job {
    repository_id: i64,
    name: String,
    project_id: Uuid,
    path: String,
    actor: Option<String>,
    level: i32,
    scheduled: bool,
    parameters: sqlx::types::Json<Filters>,
    live: Option<sqlx::types::Json<Policy>>,
    writable: bool,
}

async fn work(app: &App) -> WebResult<()> {
    let mut tx = app.db.begin().await.map_err(internal)?;
    groups::lock_shared(&mut tx).await?;
    let job: Option<Job> = sqlx::query_as(
        "SELECT c.repository_id,r.name,r.project_id,p.owner||'/'||p.name AS path,c.actor,c.scheduled,c.parameters,
            live.settings AS live,coalesce(greatest(a.direct_level,a.group_level),0) AS level,
            (p.ready AND NOT p.archived AND NOT forge_group_archived(p.namespace_id) AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
                AND p.container_registry_access_level<>'disabled') AS writable
         FROM container_registry_cleanups c JOIN container_registry_repositories r ON r.id=c.repository_id
         JOIN forge_projects p ON p.id=r.project_id LEFT JOIN project_access a ON a.id=p.id AND a.actor=c.actor
         LEFT JOIN container_registry_expiration_policies live ON live.project_id=p.id
         WHERE c.run_at<=now() ORDER BY c.run_at LIMIT 1 FOR UPDATE OF p SKIP LOCKED")
        .fetch_optional(&mut *tx).await.map_err(internal)?;
    let Some(job) = job else {
        return Ok(());
    };
    let active = if job.scheduled {
        job.live.as_ref().is_some_and(|policy| policy.enabled)
    } else {
        job.level >= 40
    };
    let run = if active && job.writable {
        tokio::time::timeout(Duration::from_secs(24), execute(app, &mut tx, &job))
            .await
            .unwrap_or_else(|_| Err(provider::unavailable()))
    } else {
        Ok(false)
    };
    match run {
        Ok(false) => {
            sqlx::query("DELETE FROM container_registry_cleanups WHERE repository_id=$1")
                .bind(job.repository_id)
                .execute(&mut *tx)
                .await
                .map_err(internal)?;
        }
        Ok(true) => {
            sqlx::query("UPDATE container_registry_cleanups SET run_at=now()+interval '3 seconds' WHERE repository_id=$1")
                .bind(job.repository_id).execute(&mut *tx).await.map_err(internal)?;
        }
        Err(error) => {
            sqlx::query("UPDATE container_registry_cleanups SET run_at=now()+interval '1 minute' WHERE repository_id=$1")
                .bind(job.repository_id).execute(&mut *tx).await.map_err(internal)?;
            tx.commit().await.map_err(internal)?;
            return Err(error);
        }
    }
    tx.commit().await.map_err(internal)
}

async fn execute(app: &App, db: &mut PgConnection, job: &Job) -> WebResult<bool> {
    let policy = job
        .live
        .as_ref()
        .filter(|_| job.scheduled)
        .map(|p| p.filters())
        .transpose()?;
    let filters = policy.as_ref().unwrap_or(&job.parameters);
    let level = if job.scheduled { 0 } else { job.level as i16 };
    let rules = rules::read(db, job.project_id).await?;
    let blocked = rules::denied(&rules, level, &["delete"]);
    if filters.erase && !blocked["delete"].is_empty() {
        return Ok(false);
    }
    let repo = if job.name.is_empty() {
        job.path.clone()
    } else {
        format!("{}/{}", job.path, job.name)
    };
    let actor = job.actor.as_deref().unwrap_or("");
    let origin = app
        .registry_api_url
        .as_ref()
        .ok_or_else(provider::unavailable)?;
    let signer = app.registry_signer.as_ref().ok_or_else(missing)?;
    let token = repository_delete_token(signer, db, actor, &repo, job.project_id, level).await?;
    // The maintenance token has no pull permission. Use a separate read token.
    let reader = repository_maintenance_read_token(signer, db, &repo, job.project_id).await?;
    let mut tags = provider::tags(origin, &repo, &reader, provider::Mode::Offset).await?;
    if !tags.metadata && (filters.keep_n.is_some() || filters.older_than.is_some()) {
        // Legacy metadata stores the tag's creation time in its image config.
        let (names, keep) = filters.patterns()?;
        let mut wanted = Vec::new();
        for entry in &tags.entries {
            if entry.name != "latest"
                && names.is_match(&entry.name)
                && keep.as_ref().is_none_or(|keep| !keep.is_match(&entry.name))
                && let Some(tag) = provider::legacy_tag(origin, &repo, &reader, &entry.name).await?
            {
                wanted.push(tag);
            }
        }
        tags.entries = wanted;
    }
    if tags
        .entries
        .iter()
        .map(|tag| &tag.name)
        .collect::<HashSet<_>>()
        .len()
        != tags.entries.len()
    {
        return Err(provider::unavailable());
    }
    let selection = filters.selection(&tags, &blocked["delete"], Utc::now())?;
    for candidate in selection.iter().take(MAX_DELETES) {
        let current = if tags.metadata {
            provider::by_name(origin, &repo, &reader, &candidate.name).await?
        } else if candidate.digest.is_some() {
            provider::legacy_tag(origin, &repo, &reader, &candidate.name).await?
        } else {
            // With a name-only cleanup there is no publication-time predicate.
            provider::delete(origin, &repo, &token, &candidate.name).await?;
            continue;
        };
        if current.as_ref() != Some(*candidate) {
            continue;
        }
        provider::delete(origin, &repo, &token, &candidate.name).await?;
    }
    if filters.erase {
        let after = provider::tags(origin, &repo, &reader, provider::Mode::Offset).await?;
        if !after.entries.is_empty() {
            return Ok(true);
        }
        sqlx::query("DELETE FROM container_registry_repositories WHERE id=$1")
            .bind(job.repository_id)
            .execute(db)
            .await
            .map_err(internal)?;
    }
    Ok(selection.len() > MAX_DELETES)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retention_keeps_latest_and_protected_names_after_selecting_the_newest_match() {
        let now = Utc::now();
        let entry = |name: &str, days| provider::Tag {
            name: name.into(),
            digest: None,
            created_at: Some(now - TimeDelta::days(days)),
            updated_at: None,
            published_at: None,
        };
        let tags = provider::Tags {
            entries: vec![
                entry("latest", 20),
                entry("keep-release", 15),
                entry("drop-new", 4),
                entry("drop-protected", 6),
                entry("drop-old", 9),
            ],
            metadata: true,
            next: None,
        };
        let filters = Filters {
            delete: ".*".into(),
            keep: Some("keep-.*".into()),
            keep_n: Some(1),
            older_than: Some("3d".into()),
            erase: false,
        };
        let tags = filters
            .selection(&tags, &["^drop-protected$"], now)
            .map_err(|error| error.1)
            .unwrap();
        assert_eq!(
            tags.into_iter()
                .map(|tag| tag.name.as_str())
                .collect::<Vec<_>>(),
            ["drop-old"]
        );
    }
}
