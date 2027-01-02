use super::super::{Key, Scope};
use crate::schema::has_column;
use anyhow::{Context, Result, ensure};
use sqlx::{FromRow, PgConnection};
use uuid::Uuid;

const BATCH_SIZE: i64 = 64;

#[derive(Clone, Copy)]
enum Binding {
    Instance,
    Project,
    Group,
    Pipeline,
    ManualJob,
    JobInputs,
    JobDotenv,
    Schedule,
    ScheduleInputs,
    ScheduleImport,
    Trigger,
    Webhook,
    WebhookSigning,
    Integration,
    SystemWebhook,
    SystemWebhookSigning,
    MergeRequestPipelineRequest,
    SecureFile,
    AccountTotp,
}

struct Column {
    table: &'static str,
    field: &'static str,
    join: &'static str,
    project: &'static str,
    scope_id: &'static str,
    key: &'static str,
    environment: &'static str,
    binding: Binding,
}

const COLUMNS: &[Column] = &[
    Column {
        table: "ci_instance_variables",
        field: "encrypted_value",
        join: "",
        project: "NULL::uuid",
        scope_id: "NULL::bigint",
        key: "v.key",
        environment: "NULL::text",
        binding: Binding::Instance,
    },
    Column {
        table: "ci_project_variables",
        field: "encrypted_value",
        join: "",
        project: "v.project_id",
        scope_id: "NULL::bigint",
        key: "v.key",
        environment: "v.environment_scope",
        binding: Binding::Project,
    },
    Column {
        table: "ci_group_variables",
        field: "encrypted_value",
        join: "",
        project: "NULL::uuid",
        scope_id: "v.group_id",
        key: "v.key",
        environment: "v.environment_scope",
        binding: Binding::Group,
    },
    Column {
        table: "ci_pipeline_variables",
        field: "encrypted_value",
        join: "LEFT JOIN ci_pipelines p ON p.id=v.pipeline_id",
        project: "p.project_id",
        scope_id: "v.pipeline_id",
        key: "v.key",
        environment: "NULL::text",
        binding: Binding::Pipeline,
    },
    Column {
        table: "ci_manual_job_variables",
        field: "encrypted_value",
        join: "JOIN ci_jobs j ON j.id=v.job_id JOIN ci_pipelines p ON p.id=j.pipeline_id",
        project: "p.project_id",
        scope_id: "v.job_id",
        key: "v.key",
        environment: "NULL::text",
        binding: Binding::ManualJob,
    },
    Column {
        table: "ci_jobs",
        field: "job_input_values",
        join: "JOIN ci_pipelines p ON p.id=v.pipeline_id",
        project: "p.project_id",
        scope_id: "v.id",
        key: "'job_inputs'::text",
        environment: "NULL::text",
        binding: Binding::JobInputs,
    },
    Column {
        table: "ci_job_dotenv_reports",
        field: "encrypted_variables",
        join: "JOIN ci_jobs j ON j.id=v.job_id JOIN ci_pipelines p ON p.id=j.pipeline_id",
        project: "p.project_id",
        scope_id: "v.job_id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::JobDotenv,
    },
    Column {
        table: "ci_pipeline_schedule_variables",
        field: "encrypted_value",
        join: "LEFT JOIN ci_pipeline_schedules s ON s.id=v.schedule_id",
        project: "s.project_id",
        scope_id: "v.schedule_id",
        key: "v.key",
        environment: "NULL::text",
        binding: Binding::Schedule,
    },
    Column {
        table: "ci_pipeline_schedules",
        field: "encrypted_inputs",
        join: "",
        project: "v.project_id",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::ScheduleInputs,
    },
    Column {
        table: "ci_pipeline_triggers",
        field: "encrypted_token",
        join: "",
        project: "v.project_id",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::Trigger,
    },
    Column {
        table: "project_webhooks",
        field: "encrypted_token",
        join: "",
        project: "v.project_id",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::Webhook,
    },
    Column {
        table: "project_webhooks",
        field: "encrypted_signing_token",
        join: "",
        project: "v.project_id",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::WebhookSigning,
    },
    Column {
        table: "integrations",
        field: "properties",
        join: "LEFT JOIN forge_projects p ON p.api_id=v.project_id",
        project: "p.id",
        scope_id: "coalesce(v.group_id,0)",
        key: "v.slug",
        environment: "NULL::text",
        binding: Binding::Integration,
    },
    Column {
        table: "system_webhooks",
        field: "encrypted_token",
        join: "",
        project: "NULL::uuid",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::SystemWebhook,
    },
    Column {
        table: "system_webhooks",
        field: "encrypted_signing_token",
        join: "",
        project: "NULL::uuid",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::SystemWebhookSigning,
    },
    Column {
        table: "ci_merge_request_pipeline_requests",
        field: "payload",
        join: "",
        project: "v.project_id",
        scope_id: "NULL::bigint",
        key: "'payload'::text",
        environment: "NULL::text",
        binding: Binding::MergeRequestPipelineRequest,
    },
    Column {
        table: "ci_secure_files",
        field: "ciphertext",
        join: "",
        project: "v.project_id",
        scope_id: "v.id",
        key: "v.name",
        environment: "NULL::text",
        binding: Binding::SecureFile,
    },
    Column {
        table: "account_totp",
        field: "secret",
        join: "",
        project: "NULL::uuid",
        scope_id: "v.id",
        key: "''::text",
        environment: "NULL::text",
        binding: Binding::AccountTotp,
    },
];

const SCHEDULE_IMPORT: Column = Column {
    table: "gitlab_ci_schedule_imports",
    field: "encrypted_fingerprint",
    join: "",
    project: "v.target_project",
    scope_id: "v.schedule_id",
    key: "''::text",
    environment: "NULL::text",
    binding: Binding::ScheduleImport,
};

#[derive(FromRow)]
struct Value {
    id: Option<i64>,
    uuid: Option<Uuid>,
    project: Option<Uuid>,
    scope_id: Option<i64>,
    key: String,
    environment: Option<String>,
    ciphertext: Vec<u8>,
}

#[derive(Clone, Copy)]
enum RowKey {
    Number(&'static str),
    Uuid,
    ProjectNumber,
}

impl Binding {
    fn row_key(self) -> RowKey {
        match self {
            Self::ScheduleImport => RowKey::Number("schedule_id"),
            Self::JobDotenv => RowKey::Number("job_id"),
            Self::MergeRequestPipelineRequest => RowKey::Uuid,
            Self::SecureFile => RowKey::ProjectNumber,
            _ => RowKey::Number("id"),
        }
    }

    fn scope(self, value: &Value) -> Result<(Uuid, Scope<'_>)> {
        let project = || value.project.context("missing project ID for ciphertext");
        let id = || value.scope_id.context("missing scope ID for ciphertext");
        let environment = || {
            value
                .environment
                .as_deref()
                .context("missing environment for ciphertext")
        };
        Ok(match self {
            Self::Instance => (Uuid::nil(), Scope::Instance),
            Self::Project => (project()?, Scope::Project(environment()?)),
            Self::Group => (Uuid::nil(), Scope::Group(id()?, environment()?)),
            Self::Pipeline => (project()?, Scope::Pipeline(id()?)),
            Self::ManualJob => (project()?, Scope::ManualJob(id()?)),
            Self::JobInputs => (project()?, Scope::JobInputs(id()?)),
            Self::JobDotenv => (project()?, Scope::JobDotenv(id()?)),
            Self::Schedule => (project()?, Scope::Schedule(id()?)),
            Self::ScheduleInputs => (project()?, Scope::ScheduleInputs(id()?)),
            Self::ScheduleImport => (project()?, Scope::ScheduleImport(id()?)),
            Self::Trigger => (project()?, Scope::Trigger(id()?)),
            Self::Webhook => (project()?, Scope::ProjectWebhook(id()?)),
            Self::WebhookSigning => (project()?, Scope::ProjectWebhookSigning(id()?)),
            Self::Integration => (
                value.project.unwrap_or_default(),
                Scope::Integration(value.id.context("missing integration ID")?, id()?),
            ),
            Self::SystemWebhook => (Uuid::nil(), Scope::SystemWebhook(id()?)),
            Self::SystemWebhookSigning => (Uuid::nil(), Scope::SystemWebhookSigning(id()?)),
            Self::MergeRequestPipelineRequest => (
                project()?,
                Scope::MergeRequestPipelineRequest(
                    value
                        .uuid
                        .context("missing merge request pipeline request UUID")?,
                ),
            ),
            Self::SecureFile => (project()?, Scope::SecureFile(id()?)),
            Self::AccountTotp => (Uuid::nil(), Scope::AccountTotp(id()?)),
        })
    }

    fn reseal(self, value: &Value, old: &Key, new: &Key) -> Result<Vec<u8>> {
        ensure!(
            value.id.is_none_or(|id| id > 0),
            "invalid row ID for ciphertext"
        );
        let (project, scope) = self.scope(value)?;
        let plaintext = old.open_bytes(project, &value.key, scope, &value.ciphertext)?;
        let (_, scope) = self.scope(value)?;
        new.seal_bytes(project, &value.key, scope, &plaintext)
    }
}

pub(super) async fn reencrypt(db: &mut PgConnection, old: &Key, new: &Key) -> Result<u64> {
    let schedule_import = has_column(db, SCHEDULE_IMPORT.table, SCHEDULE_IMPORT.field)
        .await?
        .then_some(SCHEDULE_IMPORT);
    let mut fields = 0;
    for column in COLUMNS.iter().chain(schedule_import.iter()) {
        let row_key = column.binding.row_key();
        // Each row type selects a fixed pair of identity columns. These are SQL
        // expressions, separate from the keyset cursor values bound below.
        let (row_columns, after, sort, target) = match row_key {
            RowKey::Number(field) => (
                format!("v.{field} AS id,NULL::uuid AS uuid"),
                format!("v.{field} IS NOT NULL AND ($2::bigint IS NULL OR v.{field}>$2)"),
                format!("v.{field}"),
                format!("{field}=$2"),
            ),
            RowKey::Uuid => (
                "NULL::bigint AS id,v.id AS uuid".into(),
                "($2::uuid IS NULL OR v.id>$2)".into(),
                "v.id".into(),
                "id=$2".into(),
            ),
            RowKey::ProjectNumber => (
                "v.id AS id,v.project_id AS uuid".into(),
                "($2::uuid IS NULL OR (v.project_id,v.id)>($2,$3))".into(),
                "v.project_id,v.id".into(),
                "project_id=$2 AND id=$3".into(),
            ),
        };
        // SQL fragments come exclusively from the static table above.
        let select = format!(
            "SELECT {row_columns},{} AS project,{} AS scope_id,{} AS key,{} AS environment,
                    v.{} AS ciphertext FROM {} v {} WHERE {after} AND v.{} IS NOT NULL
             ORDER BY {sort} LIMIT $1",
            column.project,
            column.scope_id,
            column.key,
            column.environment,
            column.field,
            column.table,
            column.join,
            column.field,
        );
        let update = format!(
            "UPDATE {} SET {}=$1 WHERE {target}",
            column.table, column.field
        );
        let (mut after_id, mut after_uuid) = (None, None);
        // Secure files can be up to 5 MiB each.
        let limit = if matches!(row_key, RowKey::ProjectNumber) {
            4
        } else {
            BATCH_SIZE
        };
        loop {
            let query = sqlx::query_as(&select).bind(limit);
            let query = match row_key {
                RowKey::Number(_) => query.bind(after_id),
                RowKey::Uuid => query.bind(after_uuid),
                RowKey::ProjectNumber => query.bind(after_uuid).bind(after_id),
            };
            let batch: Vec<Value> = query
                .fetch_all(&mut *db)
                .await
                .with_context(|| format!("read {}.{} for rotation", column.table, column.field))?;
            if batch.is_empty() {
                break;
            }
            for value in batch {
                let row = match (value.id, value.uuid) {
                    (Some(id), Some(uuid)) => format!("{uuid}/{id}"),
                    (Some(id), None) => id.to_string(),
                    (None, Some(uuid)) => uuid.to_string(),
                    (None, None) => anyhow::bail!("missing ciphertext row identity"),
                };
                let ciphertext = column.binding.reseal(&value, old, new).with_context(|| {
                    format!("rotate {}.{} at row {row}", column.table, column.field)
                })?;
                let query = sqlx::query(&update).bind(ciphertext);
                let query = match row_key {
                    RowKey::Number(_) => query.bind(value.id),
                    RowKey::Uuid => query.bind(value.uuid),
                    RowKey::ProjectNumber => query.bind(value.uuid).bind(value.id),
                };
                let outcome = query.execute(&mut *db).await.with_context(|| {
                    format!("write {}.{} at row {row}", column.table, column.field)
                })?;
                ensure!(
                    outcome.rows_affected() == 1,
                    "row {row} disappeared from {} during rotation",
                    column.table
                );
                after_id = value.id;
                after_uuid = value.uuid;
                fields += 1;
            }
        }
    }
    if has_column(
        db,
        "gitlab_ci_pipeline_imports",
        "encrypted_variable_snapshot",
    )
    .await?
    {
        fields += reencrypt_history_receipts(db, old, new).await?;
    }
    Ok(fields)
}

#[derive(FromRow)]
struct HistoryReceipt {
    source_instance: String,
    source_project: i64,
    source_partition: i64,
    source_id: i64,
    owner_instance: String,
    project: Uuid,
    ciphertext: Vec<u8>,
}

async fn reencrypt_history_receipts(db: &mut PgConnection, old: &Key, new: &Key) -> Result<u64> {
    let mut after: Option<(String, i64, i64, i64)> = None;
    let mut fields = 0;
    loop {
        // Receipts still bind to their project after a historical pipeline is deleted.
        let batch: Vec<HistoryReceipt> = sqlx::query_as(
            "SELECT v.source_instance,v.source_project,v.source_partition,v.source_id,
                    p.source_instance AS owner_instance,p.target_project AS project,v.encrypted_variable_snapshot AS ciphertext
             FROM gitlab_ci_pipeline_imports v JOIN gitlab_repository_import_projects p ON p.source_id=v.source_project
             WHERE v.encrypted_variable_snapshot IS NOT NULL AND p.target_project IS NOT NULL
               AND ($1::text IS NULL OR (v.source_instance,v.source_project,v.source_partition,v.source_id)>($1,$2,$3,$4))
             ORDER BY v.source_instance,v.source_project,v.source_partition,v.source_id LIMIT $5",
        )
        .bind(after.as_ref().map(|cursor| cursor.0.as_str()))
        .bind(after.as_ref().map(|cursor| cursor.1))
        .bind(after.as_ref().map(|cursor| cursor.2))
        .bind(after.as_ref().map(|cursor| cursor.3))
        .bind(BATCH_SIZE)
        .fetch_all(&mut *db)
        .await
        .context("read historical CI variable receipts for rotation")?;
        if batch.is_empty() {
            return Ok(fields);
        }
        for receipt in batch {
            ensure!(
                receipt.source_instance == receipt.owner_instance,
                "historical CI variable receipt has a different source instance"
            );
            let scope = || Scope::PipelineImport {
                partition: receipt.source_partition,
                pipeline: receipt.source_id,
            };
            let plaintext = old
                .open(
                    receipt.project,
                    &receipt.source_instance,
                    scope(),
                    &receipt.ciphertext,
                )
                .context("decrypt historical CI variable receipt")?;
            let ciphertext = new.seal(
                receipt.project,
                &receipt.source_instance,
                scope(),
                &plaintext,
            )?;
            let updated = sqlx::query(
                "UPDATE gitlab_ci_pipeline_imports SET encrypted_variable_snapshot=$5
                 WHERE source_instance=$1 AND source_project=$2 AND source_partition=$3 AND source_id=$4",
            )
            .bind(&receipt.source_instance)
            .bind(receipt.source_project)
            .bind(receipt.source_partition)
            .bind(receipt.source_id)
            .bind(ciphertext)
            .execute(&mut *db)
            .await
            .context("write historical CI variable receipt during rotation")?;
            ensure!(
                updated.rows_affected() == 1,
                "historical CI variable receipt disappeared during rotation"
            );
            after = Some((
                receipt.source_instance,
                receipt.source_project,
                receipt.source_partition,
                receipt.source_id,
            ));
            fields += 1;
        }
    }
}
