use super::{Changes, EXTRA_EVENTS, Hook, OTHER_EVENTS, branch_filter, insert_hook};
use crate::{
    ci::{
        remote::Fetch,
        secrets::{Key, Scope},
    },
    import_export::{self, fingerprint, read_rows, validate_source_instance},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{PgConnection, PgPool};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{self, Read},
    path::PathBuf,
};
use uuid::Uuid;

#[derive(clap::Args)]
#[group(skip)]
pub struct Options {
    #[command(flatten)]
    target: import_export::Options,
    #[arg(long)]
    source_instance: String,
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    #[arg(long, env = "FORGE_WEBHOOK_LOCAL_ORIGINS", default_value = "")]
    webhook_local_origins: String,
}

#[derive(Deserialize, Serialize)]
struct Snapshot {
    id: i64,
    project_id: i64,
    created_at: DateTime<Utc>,
    alert_status: String,
    disabled_until: Option<DateTime<Utc>>,
    push_events_branch_filter: Option<String>,
    branch_filter_strategy: Option<String>,
    custom_webhook_template: Option<String>,
    url_variables: Vec<Value>,
    custom_headers: Vec<Value>,
    token_present: bool,
    signing_token_present: bool,
    #[serde(flatten)]
    changes: Changes,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Destination {
    id: i64,
    source_url: String,
    target_url: String,
    token: Option<String>,
    signing_token: Option<String>,
}

struct Prepared {
    source: Snapshot,
    url: String,
    sha256: Vec<u8>,
}

impl Snapshot {
    fn validate(&self, project: i64) -> Result<()> {
        ensure!(
            self.id > 0 && self.project_id == project,
            "unexpected source webhook scope"
        );
        ensure!(
            self.alert_status == "executable" && self.disabled_until.is_none(),
            "disabled source webhook requires individual migration"
        );
        ensure!(
            self.custom_webhook_template.is_none()
                && self.url_variables.is_empty()
                && self.custom_headers.is_empty(),
            "unsupported source webhook customization"
        );
        ensure!(
            self.changes.token.is_none() && self.changes.signing_token.is_none(),
            "pass webhook credentials only on standard input"
        );
        ensure!(
            self.changes.enable_ssl_verification.is_some()
                && self.changes.pipeline_events.is_some()
                && self.changes.job_events.is_some()
                && self.changes.deployment_events.is_some()
                && self.changes.issues_events.is_some()
                && self.changes.confidential_issues_events.is_some(),
            "source hook detail is missing event or TLS settings"
        );
        Ok(())
    }
}

fn destinations() -> Result<BTreeMap<i64, Destination>> {
    const LIMIT: u64 = 2 * 1024 * 1024;
    let mut bytes = Vec::new();
    io::stdin().take(LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() as u64 <= LIMIT,
        "webhook destination map exceeds 2 MiB"
    );
    let rows: Vec<Destination> = serde_json::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("invalid webhook destination map on standard input"))?;
    let mut destinations = BTreeMap::new();
    for row in rows {
        ensure!(
            row.id > 0 && destinations.insert(row.id, row).is_none(),
            "invalid or duplicate source hook ID"
        );
    }
    Ok(destinations)
}

async fn prepare(options: &Options) -> Result<Vec<Prepared>> {
    let mut snapshots = BTreeMap::new();
    read_rows(&options.target.source, |line, _| {
        let mut row: Snapshot =
            serde_json::from_slice(line).context("expected GitLab project hook detail")?;
        row.validate(options.target.source_project)?;
        // Stock CE records some disabled event flags as null.
        for (event, value) in &mut row.changes.other {
            if value.is_null()
                && (OTHER_EVENTS.contains(&event.as_str())
                    || EXTRA_EVENTS.iter().any(|(_, field)| field == event))
            {
                *value = Value::Bool(false);
            }
        }
        ensure!(
            snapshots.len() < 256 && snapshots.insert(row.id, row).is_none(),
            "duplicate or too many source hooks"
        );
        Ok(())
    })?;
    let mut destinations = destinations()?;
    ensure!(
        snapshots.len() == destinations.len(),
        "expected one destination per source webhook"
    );
    let remote = Fetch::new(&options.webhook_local_origins, None)?;
    let mut urls = BTreeSet::new();
    let mut result = Vec::new();
    for (id, mut source) in snapshots {
        let destination = destinations
            .remove(&id)
            .context("missing source webhook destination")?;
        ensure!(
            source.changes.url.as_deref() == Some(destination.source_url.as_str()),
            "source webhook URL does not match the authorized mapping"
        );
        let url = remote
            .webhook_url(&destination.target_url)
            .await
            .map_err(|_| anyhow::anyhow!("webhook destination is invalid or disallowed"))?
            .to_string();
        ensure!(urls.insert(url.clone()), "duplicate webhook destination");
        let sha256 = fingerprint(&(&source, &url))?;
        // The CE branch fields are already covered by the original receipt fingerprint.
        let strategy = source
            .branch_filter_strategy
            .as_deref()
            .unwrap_or("wildcard");
        let filter = branch_filter::validate(strategy, source.push_events_branch_filter.as_deref())
            .await
            .map_err(|error| anyhow::anyhow!(error.1))?;
        source.changes.branch_filter_strategy = Some(strategy.to_owned());
        source.changes.push_events_branch_filter = Some(filter);
        let token = destination.token.filter(|value| !value.is_empty());
        let signing_token = destination.signing_token.filter(|value| !value.is_empty());
        ensure!(
            source.token_present == token.is_some()
                && source.signing_token_present == signing_token.is_some(),
            "authorized webhook credentials do not match source credential presence"
        );
        source.changes.token = token;
        source.changes.signing_token = signing_token.map(Some);
        source
            .changes
            .validate()
            .map_err(|error| anyhow::anyhow!(error.1))?;
        result.push(Prepared {
            source,
            url,
            sha256,
        });
    }
    Ok(result)
}

#[derive(sqlx::FromRow)]
struct Receipt {
    source_project: i64,
    target_project: Option<Uuid>,
    target_hook: Option<i64>,
    snapshot_sha256: Vec<u8>,
}

#[derive(Serialize)]
struct Outcome {
    source_id: i64,
    target_id: Option<i64>,
    action: &'static str,
}

async fn bind_project(db: &mut PgConnection, options: &Options, target: Uuid) -> Result<()> {
    let conflict: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM gitlab_repository_import_projects r
             WHERE (r.source_instance=$1 AND r.source_id=$2 OR r.target_project=$3)
             AND NOT (r.source_instance=$1 AND r.source_id=$2 AND r.target_project IS NOT DISTINCT FROM $3))
         OR EXISTS(SELECT FROM gitlab_project_webhook_imports h
             WHERE (h.source_instance=$1 AND h.source_project=$2 OR h.target_project=$3)
             AND NOT (h.source_instance=$1 AND h.source_project=$2 AND h.target_project IS NOT DISTINCT FROM $3))",
    )
    .bind(&options.source_instance)
    .bind(options.target.source_project)
    .bind(target)
    .fetch_one(db)
    .await?;
    ensure!(
        !conflict,
        "source or target project conflicts with an import receipt"
    );
    Ok(())
}

impl Prepared {
    fn matches(&self, hook: &Hook, key: &Key, project: Uuid) -> Result<bool> {
        let changes = &self.source.changes;
        let token = hook
            .encrypted_token
            .as_deref()
            .map(|value| key.open(project, "", Scope::ProjectWebhook(hook.id), value))
            .transpose()?;
        let signing = hook
            .encrypted_signing_token
            .as_deref()
            .map(|value| key.open(project, "", Scope::ProjectWebhookSigning(hook.id), value))
            .transpose()?;
        Ok(hook.url == self.url
            && hook.name == changes.name
            && hook.description == changes.description
            && hook.created_at == self.source.created_at
            && Some(hook.enable_ssl_verification) == changes.enable_ssl_verification
            && Some(hook.pipeline_events) == changes.pipeline_events
            && Some(hook.job_events) == changes.job_events
            && Some(hook.deployment_events) == changes.deployment_events
            && Some(hook.issues_events) == changes.issues_events
            && Some(hook.confidential_issues_events) == changes.confidential_issues_events
            && hook.extra_events == changes.extra_events(None, false)
            && Some(&hook.branch_filter_strategy) == changes.branch_filter_strategy.as_ref()
            && Some(&hook.push_events_branch_filter) == changes.push_events_branch_filter.as_ref()
            && token == changes.token
            && signing.as_deref() == changes.signing_token.as_ref().and_then(Option::as_deref))
    }

    async fn apply(
        self,
        db: &mut PgConnection,
        key: &Key,
        instance: &str,
        project: Uuid,
    ) -> Result<Outcome> {
        let source_id = self.source.id;
        let receipt: Option<Receipt> = sqlx::query_as(
            "SELECT source_project,target_project,target_hook,snapshot_sha256
             FROM gitlab_project_webhook_imports WHERE source_instance=$1 AND source_id=$2",
        )
        .bind(instance)
        .bind(source_id)
        .fetch_optional(&mut *db)
        .await?;
        if let Some(receipt) = receipt {
            ensure!(
                receipt.source_project == self.source.project_id
                    && receipt.target_project == Some(project),
                "source webhook is already bound to another project"
            );
            ensure!(
                receipt.snapshot_sha256 == self.sha256,
                "source webhook settings or authorized destination changed"
            );
            let Some(id) = receipt.target_hook else {
                return Ok(Outcome {
                    source_id,
                    target_id: None,
                    action: "locally_removed",
                });
            };
            let hook: Hook = sqlx::query_as(
                "SELECT * FROM project_webhooks WHERE project_id=$1 AND id=$2 FOR UPDATE",
            )
            .bind(project)
            .bind(id)
            .fetch_one(db)
            .await?;
            let action = if self.matches(&hook, key, project)? {
                "matched"
            } else {
                "locally_modified"
            };
            return Ok(Outcome {
                source_id,
                target_id: Some(id),
                action,
            });
        }
        let occupied: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM project_webhooks WHERE project_id=$1 AND url=$2)",
        )
        .bind(project)
        .bind(&self.url)
        .fetch_one(&mut *db)
        .await?;
        ensure!(
            !occupied,
            "the project already has a hook for the authorized destination"
        );
        let row = insert_hook(
            db,
            key,
            project,
            self.url,
            self.source.changes,
            Some(self.source.created_at),
        )
        .await
        .map_err(|error| anyhow::anyhow!(error.1))?;
        sqlx::query(
            "INSERT INTO gitlab_project_webhook_imports
            (source_instance,source_project,source_id,target_project,target_hook,snapshot_sha256)
            VALUES($1,$2,$3,$4,$5,$6)",
        )
        .bind(instance)
        .bind(self.source.project_id)
        .bind(source_id)
        .bind(project)
        .bind(row.id)
        .bind(self.sha256)
        .execute(db)
        .await?;
        Ok(Outcome {
            source_id,
            target_id: Some(row.id),
            action: "created",
        })
    }
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    validate_source_instance(&options.source_instance)?;
    let hooks = prepare(&options).await?;
    let key = Key::load(&options.repos, db).await?;
    let mut tx = db.begin().await?;
    let project = options.target.target(&mut tx).await?;
    bind_project(&mut tx, &options, project).await?;
    let mut outcomes = Vec::with_capacity(hooks.len());
    for hook in hooks {
        outcomes.push(
            hook.apply(&mut tx, &key, &options.source_instance, project)
                .await?,
        );
    }
    tx.commit().await?;
    println!("{}", serde_json::to_string(&outcomes)?);
    Ok(())
}
