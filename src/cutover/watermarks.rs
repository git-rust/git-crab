use anyhow::{Result, ensure};
use futures_util::TryStreamExt;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use std::path::Path;
use uuid::Uuid;

const RELATIONS: &str = "SELECT format('%I.%I',n.nspname,c.relname),c.relkind='S',
     EXISTS(SELECT FROM pg_trigger t WHERE t.tgrelid=c.oid AND t.tgname='forge_cutover_write_fence'
        AND t.tgfoid='public.forge_cutover_guard'::regproc AND t.tgenabled='O')
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relkind IN ('r','p','S') AND c.relname<>'forge_cutover'
    ORDER BY c.relname COLLATE \"C\"";

// PostgreSQL quotes the identifiers. No names come from a CLI argument.
pub(super) async fn guards(conn: &mut PgConnection, install: bool) -> Result<()> {
    let relations: Vec<(String, bool, bool)> =
        sqlx::query_as(RELATIONS).fetch_all(&mut *conn).await?;
    for (name, sequence, _) in relations {
        if sequence {
            continue;
        }
        let query = if install {
            format!(
                "CREATE TRIGGER forge_cutover_write_fence BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {name} FOR EACH STATEMENT EXECUTE FUNCTION public.forge_cutover_guard()"
            )
        } else {
            format!("DROP TRIGGER forge_cutover_write_fence ON {name}")
        };
        sqlx::query(&query).execute(&mut *conn).await?;
    }
    Ok(())
}

pub(super) async fn sample(conn: &mut PgConnection, repos: &Path) -> Result<Value> {
    let relations: Vec<(String, bool, bool)> =
        sqlx::query_as(RELATIONS).fetch_all(&mut *conn).await?;
    let mut database = Sha256::new();
    let mut queues = Sha256::new();
    for (name, sequence, guarded) in relations {
        ensure!(sequence || guarded, "missing database write fence");
        // Backup intentionally drops live browser credentials. Their tables
        // remain guarded throughout validation.
        if matches!(
            name.as_str(),
            "public.browser_sessions"
                | "public.account_password_resets"
                | "public.account_totp_challenges"
        ) {
            continue;
        }
        let mut table = Sha256::new();
        table.update(name.as_bytes());
        // Stream fixed-size hashes in canonical order, independent of physical
        // row order after pg_restore. Include duplicate rows and sequences.
        let query = if sequence {
            // log_cnt is a WAL optimization that changes across restore.
            format!("SELECT sha256(convert_to(ROW(last_value,is_called)::text,'UTF8')) FROM {name}")
        } else {
            format!(
                "SELECT sha256(convert_to(row_to_json(r)::text,'UTF8')) FROM {name} r ORDER BY 1"
            )
        };
        let mut rows = sqlx::query_scalar::<_, Vec<u8>>(&query).fetch(&mut *conn);
        while let Some(row) = rows.try_next().await? {
            table.update(row);
        }
        let digest = table.finalize();
        database.update(digest);
        if matches!(
            name.as_str(),
            "public.ci_jobs"
                | "public.ci_pipeline_schedules"
                | "public.pipeline_webhook_deliveries"
                | "public.system_webhook_deliveries"
                | "public.notification_deliveries"
                | "public.integration_deliveries"
                | "public.delivery_effects"
                | "public.push_events"
                | "public.review_rebases"
        ) {
            queues.update(digest);
        }
    }
    let ids: Vec<Uuid> = sqlx::query_scalar(
        "SELECT id FROM forge_projects WHERE ready UNION SELECT repo_id FROM snippets",
    )
    .fetch_all(&mut *conn)
    .await?;
    let root = repos.to_owned();
    let storage = tokio::task::spawn_blocking(move || -> Result<_> {
        for id in ids {
            ensure!(
                root.join(format!("{id}.git/HEAD")).is_file(),
                "registered repository is missing"
            );
        }
        let ssh_fingerprint = if root.join(crate::ssh::HOST_KEY).try_exists()? {
            Some(
                russh::keys::load_secret_key(root.join(crate::ssh::HOST_KEY), None)?
                    .public_key()
                    .fingerprint(russh::keys::HashAlg::Sha256)
                    .to_string(),
            )
        } else {
            None
        };
        Ok((crate::backup::storage_watermark(&root)?, ssh_fingerprint))
    })
    .await??;
    Ok(
        json!({"database_sha256":format!("{:x}",database.finalize()),"queues_sha256":format!("{:x}",queues.finalize()),"storage_sha256":storage.0,"ssh_fingerprint":storage.1}),
    )
}
