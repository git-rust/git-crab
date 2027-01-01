use super::{Budget, JobReport, MAX_AGGREGATE_BYTES, Status, TestCase, parse_job};
use crate::{
    access::{WebResult, internal},
    v4::coordinator::ARCHIVE_READERS,
};
use chrono::{DateTime, Utc};
use futures_util::TryStreamExt;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use std::{collections::BTreeMap, time::Duration};
use uuid::Uuid;

const MAX_FAILURES: usize = 200;

pub(in crate::v4) async fn worker(db: PgPool) {
    let mut tick = tokio::time::interval(Duration::from_secs(2));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        tick.tick().await;
        for _ in 0..16 {
            match record_next(&db).await {
                Ok(true) => {}
                Ok(false) => break,
                Err(error) => {
                    eprintln!("CI JUnit history failed: {}", error.1);
                    break;
                }
            }
        }
    }
}

fn test_key(case: &TestCase) -> Vec<u8> {
    let mut hash = Sha256::new();
    hash.update(case.xml_suite.as_bytes());
    hash.update(b"_");
    hash.update(case.classname.as_deref().unwrap_or_default().as_bytes());
    hash.update(b"_");
    hash.update(case.name.as_bytes());
    hash.finalize().to_vec()
}

async fn record_next(db: &PgPool) -> WebResult<bool> {
    let mut tx = db.begin().await.map_err(internal)?;
    // CI completion takes the pipeline lock before touching the queue.
    let queued: Option<(i64, Uuid, bool)> = sqlx::query_as(
        "SELECT p.id,p.project_id,NOT p.tag AND coalesce(p.branch=project.default_branch,false)
                  AND p.status IN ('success','failed','canceled','skipped','manual')
         FROM ci_junit_history_queue q JOIN ci_pipelines p ON p.id=q.pipeline_id
         JOIN forge_projects project ON project.id=p.project_id
         ORDER BY q.pipeline_id LIMIT 1 FOR UPDATE OF p SKIP LOCKED",
    )
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?;
    let Some((pipeline, project, completed)) = queued else {
        return Ok(false);
    };
    if completed {
        let failures = collect(&mut tx, pipeline).await?;
        let (keys, attempts): (Vec<_>, Vec<_>) = failures.into_iter().unzip();
        let (jobs, times): (Vec<_>, Vec<_>) = attempts.into_iter().unzip();
        sqlx::query(
            "INSERT INTO ci_junit_failures(project_id,job_id,test_key,failed_at)
             SELECT $1,j,k,t FROM unnest($2::bigint[],$3::bytea[],$4::timestamptz[]) AS f(j,k,t)
             ON CONFLICT(job_id,test_key) DO NOTHING",
        )
        .bind(project)
        .bind(jobs)
        .bind(keys)
        .bind(times)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    }
    sqlx::query("DELETE FROM ci_junit_history_queue WHERE pipeline_id=$1")
        .bind(pipeline)
        .execute(&mut *tx)
        .await
        .map_err(internal)?;
    tx.commit().await.map_err(internal)?;
    Ok(true)
}

async fn collect(
    db: &mut PgConnection,
    pipeline: i64,
) -> WebResult<BTreeMap<Vec<u8>, (i64, DateTime<Utc>)>> {
    let mut permit = ARCHIVE_READERS.acquire().await.map_err(internal)?;
    let mut budget = Budget::default();
    let mut compressed = MAX_AGGREGATE_BYTES;
    let mut builds = 0;
    let mut failures = BTreeMap::new();
    let mut rows = sqlx::query_as::<_, (i64, String, DateTime<Utc>, Vec<u8>)>(
        "SELECT j.id,j.name,j.finished_at,a.data FROM ci_jobs j
         JOIN ci_job_artifacts a ON a.job_id=j.id AND a.file_type='junit'
         WHERE j.pipeline_id=$1 AND j.status='failed' AND NOT j.retried
           AND j.finished_at BETWEEN statement_timestamp()-interval '14 days' AND statement_timestamp()
         ORDER BY j.id LIMIT 201",
    )
    .bind(pipeline)
    .fetch(db);
    while let Some((job, name, finished, data)) = rows.try_next().await.map_err(internal)? {
        builds += 1;
        let Some(remaining) = compressed.checked_sub(data.len()) else {
            return Ok(BTreeMap::new());
        };
        if builds > MAX_FAILURES {
            return Ok(BTreeMap::new());
        }
        compressed = remaining;
        let (parsed, next_budget, next_permit) = tokio::task::spawn_blocking(move || {
            let parsed = parse_job(job, name, &data, &mut budget);
            (parsed, budget, permit)
        })
        .await
        .map_err(internal)?;
        permit = next_permit;
        budget = next_budget;
        let Ok(parsed) = parsed else {
            return Ok(BTreeMap::new());
        };
        if parsed.error.is_none() {
            for case in parsed
                .cases
                .iter()
                .filter(|case| case.status == Status::Failed)
            {
                failures.insert(test_key(case), (job, finished));
                if failures.len() > MAX_FAILURES {
                    return Ok(BTreeMap::new());
                }
            }
        }
    }
    Ok(failures)
}

pub(super) async fn apply(
    db: &mut PgConnection,
    project: Uuid,
    branch: &str,
    reports: &mut [JobReport],
) -> WebResult<()> {
    let keys: Vec<_> = reports
        .iter()
        .flat_map(|job| &job.cases)
        .filter(|case| case.status == Status::Failed)
        .map(test_key)
        .collect();
    if keys.is_empty() {
        return Ok(());
    }
    let counts: BTreeMap<Vec<u8>, i64> = sqlx::query_as(
        "SELECT test_key,count(*) FROM ci_junit_failures
         WHERE project_id=$1 AND test_key=ANY($2::bytea[])
           AND failed_at BETWEEN statement_timestamp()-interval '14 days' AND statement_timestamp()
         GROUP BY test_key",
    )
    .bind(project)
    .bind(keys)
    .fetch_all(db)
    .await
    .map_err(internal)?
    .into_iter()
    .collect();
    for case in reports.iter_mut().flat_map(|job| &mut job.cases) {
        if case.status == Status::Failed
            && let Some(count) = counts.get(&test_key(case))
        {
            case.recent_failures = Some(json!({"count": count, "base_branch": branch}));
        }
    }
    Ok(())
}

pub(in crate::v4) async fn expire(db: &PgPool) -> WebResult<()> {
    sqlx::query(
        "WITH expired AS (
           SELECT job_id,test_key FROM ci_junit_failures
           WHERE failed_at<statement_timestamp()-interval '14 days'
           ORDER BY failed_at,job_id,test_key LIMIT 500 FOR UPDATE SKIP LOCKED
         ) DELETE FROM ci_junit_failures f USING expired e
         WHERE f.job_id=e.job_id AND f.test_key=e.test_key",
    )
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}
