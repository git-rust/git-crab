//! Progress that survives an interruption, bound to one manifest, build and storage directory.

use super::steps::Step;
use anyhow::{Context, Result, ensure};
use sqlx::PgPool;
use std::{collections::BTreeMap, fs::File, io, path::Path};

pub(super) struct Checkpoints<'a> {
    db: &'a PgPool,
    instance: &'a str,
    done: BTreeMap<(String, String), Completed>,
}

#[derive(Clone, sqlx::FromRow)]
pub(super) struct Completed {
    object: String,
    stage: String,
    pub input_sha256: String,
    pub result_sha256: Option<String>,
}

fn build_sha256() -> Result<String> {
    use sha2::{Digest, Sha256};
    let mut hash = Sha256::new();
    let mut program = File::open(std::env::current_exe()?).context("open the running program")?;
    io::copy(&mut program, &mut hash)?;
    Ok(format!("{:x}", hash.finalize()))
}

impl<'a> Checkpoints<'a> {
    pub async fn open(
        db: &'a PgPool,
        instance: &'a str,
        manifest_sha256: &str,
        storage: &Path,
        verify_only: bool,
    ) -> Result<Self> {
        let storage = storage
            .to_str()
            .context("repository storage path must be valid UTF-8")?;
        let build = build_sha256()?;
        if !verify_only {
            sqlx::query(
                "INSERT INTO migration_runs(source_instance,manifest_sha256,build_sha256,storage)
             VALUES($1,$2,$3,$4) ON CONFLICT(source_instance) DO NOTHING",
            )
            .bind(instance)
            .bind(manifest_sha256)
            .bind(&build)
            .bind(storage)
            .execute(db)
            .await?;
        }
        let started: (String, String, String) = sqlx::query_as(
            "SELECT manifest_sha256,build_sha256,storage FROM migration_runs WHERE source_instance=$1",
        )
        .bind(instance)
        .fetch_optional(db)
        .await?.context("no migration to verify for this instance")?;
        for (label, saved, current) in [
            ("manifest", started.0.as_str(), manifest_sha256),
            ("GitCrab build", started.1.as_str(), build.as_str()),
            ("repository storage", started.2.as_str(), storage),
        ] {
            ensure!(
                saved == current,
                "this migration started with a different {label}; resume with the original one or \
                 start again on a clean target"
            );
        }
        let rows: Vec<Completed> = sqlx::query_as(
            "SELECT object,stage,input_sha256,result_sha256 FROM migration_checkpoints
             WHERE source_instance=$1",
        )
        .bind(instance)
        .fetch_all(db)
        .await?;
        let done = rows
            .into_iter()
            .map(|row| ((row.object.clone(), row.stage.clone()), row))
            .collect();
        Ok(Self { db, instance, done })
    }

    pub fn get(&self, step: Step) -> Option<&Completed> {
        self.done
            .get(&(step.subject.key(), step.stage.name().to_owned()))
    }

    pub async fn complete(
        &mut self,
        step: Step,
        input_sha256: String,
        result_sha256: Option<String>,
    ) -> Result<()> {
        let row = Completed {
            object: step.subject.key(),
            stage: step.stage.name().to_owned(),
            input_sha256,
            result_sha256,
        };
        sqlx::query(
            "INSERT INTO migration_checkpoints(source_instance,object,stage,input_sha256,result_sha256)
             VALUES($1,$2,$3,$4,$5)",
        )
        .bind(self.instance)
        .bind(&row.object)
        .bind(&row.stage)
        .bind(&row.input_sha256)
        .bind(&row.result_sha256)
        .execute(self.db)
        .await?;
        self.done
            .insert((row.object.clone(), row.stage.clone()), row);
        Ok(())
    }
}
