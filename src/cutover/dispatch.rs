//! A delivery claim is committed independently before crossing a process or
//! network boundary. A crash cannot make an ambiguous mail attempt eligible
//! again. Webhooks can repeat a pending request only with the same key and bytes.
use anyhow::{Result, ensure};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};

pub(crate) struct Attempt<'a> {
    pub destination: &'static str,
    pub queue_id: i64,
    pub part: i32,
    pub source_id: &'a str,
    pub object_kind: &'a str,
    pub object_id: Option<i64>,
}

impl Attempt<'_> {
    pub(crate) async fn claim(
        &self,
        db: &PgPool,
        body: &[u8],
        tokens: Option<(&str, &str)>,
    ) -> Result<()> {
        // No FK to a queue row. Its parent transaction holds that row while
        // this independent commit makes the uncertainty visible after restart.
        let result = sqlx::query(
            "INSERT INTO delivery_effects AS e(destination,queue_id,part,source_id,object_kind,
              payload_sha256,state,reply_digest,unsubscribe_digest,object_id)
             VALUES ($1,$2,$3,$4,$5,$6,'uncertain',$7,$8,$9)
             ON CONFLICT(destination,queue_id,part) DO UPDATE SET
               state='uncertain',receipt=NULL,updated_at=clock_timestamp(),
               payload_sha256=excluded.payload_sha256,reply_digest=excluded.reply_digest,
               unsubscribe_digest=excluded.unsubscribe_digest
             WHERE e.source_id=excluded.source_id AND ((e.state='retry' AND e.destination IN ('mail','integration_mail')) OR
                (e.state IN ('uncertain','retry') AND e.destination IN ('project_hook','system_hook')
                 AND e.payload_sha256=excluded.payload_sha256))",
        )
        .bind(self.destination)
        .bind(self.queue_id)
        .bind(self.part)
        .bind(self.source_id)
        .bind(self.object_kind)
        .bind(Sha256::digest(body).to_vec())
        .bind(tokens.map(|(reply, _)| Sha256::digest(reply).to_vec()))
        .bind(tokens.map(|(_, unsubscribe)| Sha256::digest(unsubscribe).to_vec()))
        .bind(self.object_id)
        .execute(db)
        .await?;
        ensure!(
            result.rows_affected() == 1,
            "ambiguous or already completed delivery"
        );
        Ok(())
    }

    pub(crate) async fn record(
        &self,
        tx: &mut PgConnection,
        state: &str,
        receipt: Option<String>,
    ) -> Result<()> {
        let result = sqlx::query(
            "UPDATE delivery_effects SET state=$4,receipt=$5,updated_at=clock_timestamp(),
              reply_digest=CASE WHEN $4='uncertain' THEN reply_digest END,
              unsubscribe_digest=CASE WHEN $4='uncertain' THEN unsubscribe_digest END
              WHERE destination=$1 AND queue_id=$2 AND part=$3 AND state='uncertain'",
        )
        .bind(self.destination)
        .bind(self.queue_id)
        .bind(self.part)
        .bind(state)
        .bind(receipt)
        .execute(tx)
        .await?;
        ensure!(result.rows_affected() == 1, "delivery claim is missing");
        Ok(())
    }

    pub(crate) async fn hook_response(
        &self,
        tx: &mut PgConnection,
        status: Option<u16>,
    ) -> Result<()> {
        let state = match status {
            Some(200..=299) => "delivered",
            Some(_) => "failed",
            None => "uncertain",
        };
        self.record(tx, state, status.map(|code| code.to_string()))
            .await
    }
}

pub(crate) fn object_id(payload: &serde_json::Value) -> Option<i64> {
    [
        "/object_attributes/id",
        "/build_id",
        "/pipeline_id",
        "/project_id",
        "/project/id",
    ]
    .into_iter()
    .find_map(|path| payload.pointer(path)?.as_i64())
}
