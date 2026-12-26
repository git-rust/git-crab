//! An offline, single-node transition. The service and other CLI writers
//! must release the maintenance lease before the fence can be installed.
pub(crate) mod dispatch;
mod effects;
mod validation;
mod watermarks;

use crate::backup;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sqlx::{Connection, PgConnection, PgPool};
use std::{net::SocketAddr, path::PathBuf};
use uuid::Uuid;

#[derive(clap::Args)]
pub(crate) struct Options {
    #[arg(long, env = "FORGE_REPOS", default_value = "./repositories")]
    repos: PathBuf,
    #[command(subcommand)]
    action: Action,
}

impl Options {
    pub(crate) fn lease_name(&self) -> &'static str {
        match &self.action {
            Action::Freeze { .. } => "gitcrab:freeze",
            Action::Verify { .. } => "gitcrab:verify",
            Action::Validate { .. } => "gitcrab:validate",
            Action::Effects { .. } => "gitcrab:effects",
            Action::Resume { .. } => "gitcrab:resume",
        }
    }
}

#[derive(clap::Subcommand)]
enum Action {
    /// Confirm all other services are fenced and install a durable hold.
    Freeze {
        #[arg(long)]
        external_fences_confirmed: bool,
        #[arg(long,env="FORGE_PUBLIC_URL",value_parser=crate::v4::public_origin)]
        public_url: url::Url,
    },
    /// Compare the frozen database and storage twice with the approved checkpoint.
    Verify {
        #[arg(long)]
        checkpoint: Uuid,
    },
    /// Export the redacted effect list for comparison with receiver records.
    Effects {
        #[arg(long)]
        checkpoint: Uuid,
    },
    /// Serve only authenticated account and project reads on loopback.
    Validate {
        #[arg(long)]
        checkpoint: Uuid,
        #[arg(long, default_value = "127.0.0.1:3030")]
        listen: SocketAddr,
    },
    /// Remove the hold on the isolated, approved target only.
    Resume {
        #[arg(long)]
        checkpoint: Uuid,
        #[arg(long,env="FORGE_PUBLIC_URL",value_parser=crate::v4::public_origin)]
        public_url: url::Url,
        #[arg(long)]
        owner: String,
        #[arg(long)]
        source_isolated: bool,
        #[arg(long)]
        edge_verified: bool,
        /// A copy of the effects report with receiver evidence for every pending effect.
        #[arg(long)]
        receipts: Option<PathBuf>,
    },
}

pub(crate) async fn require_writable(conn: &mut PgConnection) -> Result<()> {
    // Bootstrap and old databases must reach the migrator without this table.
    if crate::schema::has_column(conn, "public.forge_cutover", "checkpoint").await? {
        let held: bool = sqlx::query_scalar("SELECT EXISTS(SELECT FROM public.forge_cutover)")
            .fetch_one(conn)
            .await?;
        ensure!(
            !held,
            "cutover is frozen; verify the checkpoint before resuming"
        );
    }
    Ok(())
}

pub(crate) async fn run(db: &PgPool, lease: &mut PgConnection, options: Options) -> Result<()> {
    let Options { repos, action } = options;
    let _guard = backup::lock_storage(&repos)?;
    // Use the very connection holding the exclusive lease, including for
    // commit. A severed lease must roll back a partially installed fence.
    let mut tx = lease.begin().await?;
    sqlx::raw_sql("SET LOCAL lock_timeout='10s'; SET LOCAL TIME ZONE 'UTC'; SET LOCAL DateStyle='ISO, YMD'; SET LOCAL bytea_output='hex'").execute(&mut *tx).await?;
    let saved: Option<(Uuid, String, Value)> = sqlx::query_as(
        "SELECT checkpoint, origin, watermarks FROM public.forge_cutover FOR UPDATE",
    )
    .fetch_optional(&mut *tx)
    .await?;
    let (checkpoint, origin, expected) = match &action {
        Action::Freeze {
            external_fences_confirmed,
            public_url,
        } => {
            ensure!(
                *external_fences_confirmed,
                "confirm external fences before freezing"
            );
            ensure!(saved.is_none(), "cutover is frozen; use verify");
            watermarks::guards(&mut tx, true).await?;
            (Uuid::new_v4(), public_url.as_str().to_owned(), None)
        }
        Action::Verify { checkpoint }
        | Action::Effects { checkpoint }
        | Action::Validate { checkpoint, .. }
        | Action::Resume { checkpoint, .. } => {
            let (id, origin, expected) = saved.context("no frozen checkpoint")?;
            ensure!(*checkpoint == id, "wrong cutover checkpoint");
            (id, origin, Some(expected))
        }
    };
    let first = watermarks::sample(&mut tx, &repos).await?;
    let second = watermarks::sample(&mut tx, &repos).await?;
    ensure!(
        first == second && expected.as_ref().is_none_or(|saved| saved == &second),
        "cutover watermarks changed; keep both instances isolated"
    );
    let queues:Value=sqlx::query_scalar(
      "SELECT jsonb_build_object('running_jobs',(SELECT count(*) FROM ci_jobs WHERE status='running'),
         'pending_jobs',(SELECT count(*) FROM ci_jobs WHERE status='pending'),
         'due_schedules',(SELECT count(*) FROM ci_pipeline_schedules WHERE active AND next_run_at<=now()),
         'project_hooks',(SELECT count(*) FROM pipeline_webhook_deliveries),
         'system_hooks',(SELECT count(*) FROM system_webhook_deliveries),
         'pending_mail',(SELECT count(*) FROM notification_deliveries WHERE next_attempt IS NOT NULL))")
        .fetch_one(&mut *tx).await?;
    let phase = match action {
        Action::Freeze { .. } => {
            sqlx::query(
                "INSERT INTO public.forge_cutover(checkpoint,origin,watermarks) VALUES($1,$2,$3)",
            )
            .bind(checkpoint)
            .bind(&origin)
            .bind(&second)
            .execute(&mut *tx)
            .await?;
            "frozen"
        }
        Action::Validate { listen, .. } => {
            ensure!(listen.ip().is_loopback(), "validation requires loopback");
            tx.rollback().await?;
            return validation::listen(db, lease, listen, origin, repos, checkpoint).await;
        }
        Action::Verify { .. } => "frozen",
        Action::Effects { .. } => {
            let report = effects::Report::load(&mut tx, checkpoint).await?;
            tx.rollback().await?;
            serde_json::to_writer(std::io::stdout().lock(), &report)?;
            return Ok(());
        }
        Action::Resume {
            owner,
            source_isolated,
            edge_verified,
            receipts,
            public_url,
            ..
        } => {
            ensure!(
                source_isolated && edge_verified,
                "confirm source isolation and edge verification"
            );
            ensure!(
                public_url.as_str() == origin,
                "public origin differs from the frozen checkpoint"
            );
            let admin:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM accounts WHERE username=$1 AND instance_admin AND NOT blocked AND NOT resource_bot)")
              .bind(&owner).fetch_one(&mut *tx).await?;
            ensure!(
                admin,
                "cutover owner must be an active instance administrator"
            );
            let decisions = effects::Report::load(&mut tx, checkpoint)
                .await?
                .reconcile(receipts.as_deref())?;
            watermarks::guards(&mut tx, false).await?;
            for decision in decisions {
                decision.resolve(&mut tx).await?;
            }
            sqlx::query("DELETE FROM public.forge_cutover WHERE checkpoint=$1")
                .bind(checkpoint)
                .execute(&mut *tx)
                .await?;
            "resumed"
        }
    };
    tx.commit().await?;
    println!(
        "{}",
        json!({"checkpoint":checkpoint,"phase":phase,"origin":origin,"watermarks":second,"queues":queues})
    );
    Ok(())
}
