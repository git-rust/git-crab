//! Reconciliation is deliberately offline. Receiver evidence is supplied by
//! the cutover owner, never collected by contacting a private destination.
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use std::path::Path;
use uuid::Uuid;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Report {
    checkpoint: Uuid,
    effects: Vec<Effect>,
}

#[derive(Serialize, Deserialize, PartialEq, sqlx::FromRow)]
#[serde(deny_unknown_fields)]
struct Effect {
    destination: String,
    queue_id: i64,
    part: i32,
    source_id: String,
    object_kind: String,
    object_id: Option<i64>,
    state: String,
    payload_sha256: String,
    digest_kind: String,
    receipt: Option<String>,
    #[sqlx(skip)]
    receiver: Option<Receiver>,
}

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(super) struct Receiver {
    destination: String,
    queue_id: i64,
    part: i32,
    source_id: String,
    payload_sha256: String,
    outcome: String,
}

impl Report {
    pub(super) async fn load(conn: &mut PgConnection, checkpoint: Uuid) -> Result<Self> {
        let effects = sqlx::query_as(include_str!("effects.sql"))
            .fetch_all(conn)
            .await?;
        Ok(Self {
            checkpoint,
            effects,
        })
    }

    pub(super) fn reconcile(self, file: Option<&Path>) -> Result<Vec<Receiver>> {
        let Some(file) = file else {
            ensure!(
                self.effects
                    .iter()
                    .all(|effect| matches!(effect.state.as_str(), "delivered" | "failed")),
                "pending or uncertain effects require --receipts"
            );
            return Ok(vec![]);
        };
        let report: Self = serde_json::from_slice(&std::fs::read(file)?)
            .map_err(|_| anyhow::anyhow!("invalid effect receipts"))?;
        ensure!(
            report.checkpoint == self.checkpoint && report.effects.len() == self.effects.len(),
            "wrong checkpoint or incomplete effect receipts"
        );
        let mut decisions = vec![];
        for (expected, mut actual) in self.effects.into_iter().zip(report.effects) {
            let evidence = actual.receiver.take();
            ensure!(actual == expected, "effect identity or receipt changed");
            if matches!(actual.state.as_str(), "delivered" | "failed") {
                ensure!(evidence.is_none(), "terminal effect cannot be released");
                continue;
            }
            let receipt = evidence.context("unresolved effect")?;
            ensure!(
                receipt.destination == actual.destination
                    && receipt.queue_id == actual.queue_id
                    && receipt.part == actual.part
                    && receipt.source_id == actual.source_id
                    && receipt.payload_sha256 == actual.payload_sha256,
                "receiver receipt identity or digest mismatch"
            );
            match (actual.state.as_str(), receipt.outcome.as_str()) {
                ("scheduled" | "retry", "release") | ("in_flight", "accounted") => {}
                ("uncertain", "accepted" | "not_received") => decisions.push(receipt),
                _ => bail!("unresolved or incompatible receiver outcome"),
            }
        }
        Ok(decisions)
    }
}

impl Receiver {
    // Execute only after the entire set has matched. Guard removal, queue
    // resolution and checkpoint removal commit or roll back as one unit.
    pub(super) async fn resolve(self, conn: &mut PgConnection) -> Result<()> {
        let accepted = self.outcome == "accepted";
        let action=match (self.destination.as_str(),accepted) {
            ("project_hook",true)=>"DELETE FROM pipeline_webhook_deliveries WHERE id=$1 AND event_id::text=$2",
            ("system_hook",true)=>"DELETE FROM system_webhook_deliveries WHERE id=$1 AND event_id::text=$2",
            ("project_hook",false)=>"UPDATE pipeline_webhook_deliveries SET available_at=now() WHERE id=$1 AND event_id::text=$2",
            ("system_hook",false)=>"UPDATE system_webhook_deliveries SET available_at=now() WHERE id=$1 AND event_id::text=$2",
            ("mail",true)=>"UPDATE notification_deliveries d SET sent_at=now(),next_attempt=NULL,
              reply_digest=e.reply_digest,unsubscribe_digest=e.unsubscribe_digest FROM delivery_effects e
              WHERE d.id=$1 AND e.destination='mail' AND e.queue_id=d.id AND e.source_id=$2",
            ("mail",false)=>"UPDATE notification_deliveries SET next_attempt=now() WHERE id=$1 AND id::text=$2 AND sent_at IS NULL",
            ("integration_mail",true)=>"UPDATE integration_deliveries SET channel_index=channel_index+1,attempts=0,available_at=now()
              WHERE id=$1 AND event_id::text=$2 AND channel_index=$3",
            ("integration_mail",false)=>"UPDATE integration_deliveries SET attempts=0,available_at=now()
              WHERE id=$1 AND event_id::text=$2 AND channel_index=$3",
            _=>bail!("unknown delivery class"),
        };
        let mut query = sqlx::query(action)
            .bind(self.queue_id)
            .bind(&self.source_id);
        if self.destination == "integration_mail" {
            query = query.bind(self.part);
        }
        let count = query.execute(&mut *conn).await?.rows_affected();
        let state = if accepted {
            "delivered"
        } else if count > 0 {
            "retry"
        } else {
            "failed"
        };
        let updated=sqlx::query("UPDATE delivery_effects SET state=$4,receipt=$5,updated_at=clock_timestamp(),
          reply_digest=NULL,unsubscribe_digest=NULL WHERE destination=$1 AND queue_id=$2 AND part=$3 AND state='uncertain'")
          .bind(self.destination).bind(self.queue_id).bind(self.part).bind(state).bind(self.outcome)
          .execute(conn).await?;
        ensure!(
            updated.rows_affected() == 1,
            "effect changed while reconciling"
        );
        Ok(())
    }
}
