use super::{Project, SELECT_PROJECT};
use anyhow::{Context, Result, ensure};
use sha2::{Digest, Sha256};
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

pub(super) struct Identity {
    pub instance: String,
    pub id: i64,
}

impl Identity {
    pub(super) fn digest(&self, repository: &[u8]) -> Vec<u8> {
        let mut hash = Sha256::new();
        hash.update(b"forge:preserve-gitlab-project-id:v1\0");
        hash.update(self.id.to_be_bytes());
        hash.update(self.instance.as_bytes());
        hash.update([0]);
        hash.update(repository);
        hash.finalize().to_vec()
    }

    pub(super) async fn check(
        &self,
        db: &mut PgConnection,
        project: Option<&Project>,
    ) -> Result<()> {
        let receipt: Option<(String, Option<Uuid>)> = sqlx::query_as(
            "SELECT source_instance,target_project FROM gitlab_repository_import_projects WHERE source_id=$1",
        )
        .bind(self.id)
        .fetch_optional(&mut *db)
        .await?;
        if let Some(project) = project {
            ensure!(
                project.api_id == self.id
                    && receipt == Some((self.instance.clone(), Some(project.id))),
                "target path is occupied by a project without the requested source identity"
            );
        } else {
            ensure!(receipt.is_none(), "source project ID is already reserved");
            let occupied: bool =
                sqlx::query_scalar("SELECT EXISTS(SELECT FROM projects WHERE api_id=$1)")
                    .bind(self.id)
                    .fetch_one(db)
                    .await?;
            ensure!(!occupied, "source project ID is already in use");
        }
        Ok(())
    }

    pub(super) async fn reserve(
        &self,
        db: &PgPool,
        owner: &str,
        name: &str,
        branch: &str,
        digest: &[u8],
    ) -> Result<()> {
        let mut tx = db.begin().await?;
        super::check_owner(&mut tx, owner).await?;
        // All ordinary project inserts take a conflicting table lock before allocating an ID.
        sqlx::query("LOCK TABLE projects IN ACCESS EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await?;
        let project: Option<Project> = sqlx::query_as(SELECT_PROJECT)
            .bind(owner)
            .bind(name)
            .fetch_optional(&mut *tx)
            .await?;
        self.check(&mut tx, project.as_ref()).await?;
        if let Some(project) = project {
            project.matches(digest)?;
        } else {
            let target = Uuid::new_v4();
            sqlx::query(
                "INSERT INTO projects (id,owner,name,default_branch,import_digest,api_id,shared_runners_enabled)
                 OVERRIDING SYSTEM VALUE VALUES ($1,$2,$3,$4,$5,$6,
                    (SELECT shared_runners_enabled FROM namespaces WHERE full_path=$2))",
            )
            .bind(target)
            .bind(owner)
            .bind(name)
            .bind(branch)
            .bind(digest)
            .bind(self.id)
            .execute(&mut *tx)
            .await?;
            sqlx::query(
                "INSERT INTO gitlab_repository_import_projects(source_id,source_instance,target_project)
                 VALUES ($1,$2,$3)",
            )
            .bind(self.id)
            .bind(&self.instance)
            .bind(target)
            .execute(&mut *tx)
            .await?;
            let (last, called): (i64, bool) =
                sqlx::query_as("SELECT last_value,is_called FROM projects_api_id_seq")
                    .fetch_one(&mut *tx)
                    .await?;
            let next = last
                .checked_add(i64::from(called))
                .context("project ID sequence exhausted")?;
            if next <= self.id {
                let restart = self.id + 1;
                sqlx::query(&format!(
                    "ALTER SEQUENCE projects_api_id_seq RESTART WITH {restart}"
                ))
                .execute(&mut *tx)
                .await?;
            }
        }
        tx.commit().await?;
        Ok(())
    }
}
