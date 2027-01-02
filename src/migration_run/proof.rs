//! Bind completed imports to the live target, including the bytes behind their receipts.
//! A resume only reads these values. It cannot repair or overwrite local edits.
use super::{Arguments, Project, Run, data::Data, run_import};
use crate::{migration_plan::sha256, projects::git};
use anyhow::{Context, Result, ensure};
use std::path::Path;
use uuid::Uuid;

impl Run<'_> {
    pub(super) async fn private_target(&self, p: &Project) -> Result<Uuid> {
        sqlx::query_scalar(
            "SELECT id FROM forge_projects WHERE api_id=$1 AND owner||'/'||name=$2
             AND ready AND visibility='private' AND deletion_marked_at IS NULL",
        )
        .bind(p.source_project)
        .bind(&p.target_path)
        .fetch_optional(self.db)
        .await?
        .with_context(|| {
            format!(
                "project {} must still be private and at its approved path",
                p.source_project
            )
        })
    }

    /// Claiming a new canonical route removes any existing redirect. Check both
    /// sides of every rename before creating accounts, groups or repositories.
    pub(super) async fn check_routes(&self) -> Result<()> {
        let mut routes: std::collections::BTreeSet<_> = self
            .source
            .namespaces
            .values()
            .filter_map(|row| row.target_path.as_deref())
            .collect();
        routes.extend(
            self.source
                .projects
                .values()
                .map(|p| p.target_path.as_str()),
        );
        let destinations: Vec<_> = routes.iter().copied().collect();
        let claimed: Option<String> = sqlx::query_scalar(
            "SELECT full_path FROM project_redirects WHERE full_path=ANY($1) LIMIT 1",
        )
        .bind(destinations)
        .fetch_optional(self.db)
        .await?;
        if let Some(path) = claimed {
            anyhow::bail!("target path {path} would replace a project redirect");
        }
        for p in self
            .source
            .projects
            .values()
            .filter(|p| p.path != p.target_path)
        {
            let (owner, name) = p.path.rsplit_once('/').context("missing alias namespace")?;
            ensure!(
                crate::namespaces::valid_path(owner)
                    && crate::access::valid_name(name)
                    && !routes.contains(p.path.as_str()),
                "invalid or occupied project alias {}",
                p.path
            );
            let occupied: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT FROM namespace_routes WHERE full_path=$1)
                    OR EXISTS(SELECT FROM project_redirects r JOIN forge_projects p ON p.id=r.project_id
                        WHERE r.full_path=$1 AND (p.api_id<>$2 OR p.owner||'/'||p.name<>$3))",
            )
            .bind(&p.path)
            .bind(p.source_project)
            .bind(&p.target_path)
            .fetch_one(self.db)
            .await?;
            ensure!(!occupied, "project alias {} is occupied", p.path);
        }
        Ok(())
    }

    pub(super) async fn alias(&self, p: &Project, create: bool) -> Result<()> {
        let target = self.private_target(p).await?;
        if p.path == p.target_path {
            return Ok(());
        }
        let (owner, name) = p.path.rsplit_once('/').context("missing alias namespace")?;
        if create {
            sqlx::query(
                "INSERT INTO project_redirects(full_path,project_id)
                 SELECT $1,$2 WHERE NOT EXISTS(SELECT FROM namespace_routes WHERE full_path=$1)
                 ON CONFLICT DO NOTHING",
            )
            .bind(&p.path)
            .bind(target)
            .execute(self.db)
            .await?;
        }
        let actual: Option<Uuid> = sqlx::query_scalar("SELECT forge_project_for_route($1,$2)")
            .bind(owner)
            .bind(name)
            .fetch_one(self.db)
            .await?;
        ensure!(
            actual == Some(target),
            "project alias {} is occupied, missing or changed",
            p.path
        );
        Ok(())
    }

    pub(super) async fn data_result(&self, p: &Project, data: Data) -> Result<String> {
        let id = self.private_target(p).await?;
        let source = p.source_project;
        let expected = p.records.get(data.name()).copied().unwrap_or_default();
        let (owner, name) = p.route()?;
        match data {
            Data::ProjectPolicies => {
                let fields = crate::import_project_policies::load(
                    &self.project_tree(source)?.path,
                    self.project_api(source)?.as_deref(),
                    source,
                )?;
                let mut db = self.db.acquire().await?;
                let audit =
                    crate::import_project_policies::audit(&mut db, id, source, &fields).await?;
                ensure!(
                    audit
                        .as_object()
                        .context("missing policy audit")?
                        .values()
                        .all(|v| matches!(
                            v["status"].as_str(),
                            Some("matched" | "source_value_absent")
                        )),
                    "imported project policy changed or is missing"
                );
                return Ok(sha256(&serde_json::to_vec(&audit)?));
            }
            Data::LfsObjects => {
                crate::lfs::audit::run(self.db, &self.storage, owner, name).await?;
                let repo = self.storage.join(format!("{id}.git"));
                let (count, bytes) =
                    crate::lfs::audit::stored_objects(&repo.join("forge-lfs"), false)?;
                ensure!(
                    count == expected,
                    "LFS object count does not match the manifest"
                );
                return Ok(sha256(&serde_json::to_vec(&(count, bytes))?));
            }
            Data::ProtectedBranches => {
                let file = self
                    .source
                    .file(&format!("projects/{source}/{}", data.required()))?;
                let command = Arguments::new("import-protected-branches")
                    .option("--owner", owner)
                    .option("--name", name)
                    .option("--repos", &self.storage)
                    .option("--source-instance", &self.source.instance)
                    .option("--source-project", source.to_string())
                    .option("--source", file.path)
                    .flag("--verify-target")
                    .parse()?;
                run_import(self.db, command).await?;
                return Ok(file.sha256);
            }
            Data::Wiki => {
                let tip: String = sqlx::query_scalar(
                    "SELECT w.source_sha FROM gitlab_wiki_imports w
                     JOIN forge_projects p ON p.id=w.target_project WHERE p.id=$1 AND w.source_project=$2
                     AND w.source_level=p.wiki_access_level AND w.source_sha=(
                        SELECT sha FROM wiki_commits WHERE project_id=$1 ORDER BY seq DESC LIMIT 1)",
                )
                .bind(id)
                .bind(source)
                .fetch_optional(self.db)
                .await?
                .context("wiki changed or missing")?;
                verify_git(&crate::v4::wiki::storage::path(&self.storage, id), &tip).await?;
                ensure!(expected == 1, "unexpected wiki count");
                return Ok(sha256(tip.as_bytes()));
            }
            Data::Snippets => {
                let repos: Vec<(Uuid, String)> = sqlx::query_as(
                    "SELECT s.repo_id,s.head FROM snippets s
                     JOIN forge_projects p ON p.api_id=s.project_id WHERE p.id=$1",
                )
                .bind(id)
                .fetch_all(self.db)
                .await?;
                for (repo, tip) in repos {
                    verify_git(&self.storage.join(format!("{repo}.git")), &tip).await?;
                }
            }
            _ => {}
        }
        if matches!(
            data,
            Data::CiVariables | Data::SecureFiles | Data::PipelineSchedules
        ) || (data == Data::Pipelines
            && self
                .source
                .has(&format!("projects/{source}/pipeline-variables.json")))
        {
            crate::ci::secrets::Key::verify_existing(&self.storage, self.db).await?;
        }
        self.rows(id, data, expected).await
    }

    /// Hash rows in a deterministic order. Only digests leave PostgreSQL, never
    /// job logs, secret payloads or package contents. Do not rely on cached checksums.
    async fn rows(&self, project: Uuid, data: Data, expected: u64) -> Result<String> {
        let sql = match data {
            Data::Uploads => {
                "SELECT u,r,ARRAY(SELECT sha256(c.contents) FROM project_upload_chunks c
                  WHERE c.upload_id=u.id ORDER BY c.chunk_no) AS chunks FROM project_uploads u
                  JOIN gitlab_upload_imports r ON r.upload_id=u.id WHERE u.project_id=$1"
            }
            Data::SecureFiles => {
                "SELECT s FROM ci_secure_files s WHERE s.project_id=$1 AND ciphertext IS NOT NULL AND source_project IS NOT NULL"
            }
            Data::GenericPackages | Data::NpmPackages => {
                // Registry GET updates last_downloaded_at, including the operator's byte check.
                "SELECT to_jsonb(p)-'last_downloaded_at' AS p,r,
                ARRAY(SELECT (f.id,f.path,sha256(f.data),f.sha256,f.created_at,f.pending_delete_at,i.source_file)
                      FROM generic_package_files f LEFT JOIN gitlab_generic_package_file_imports i ON i.file_id=f.id
                      WHERE f.package_id=p.id ORDER BY f.id) AS files,
                ARRAY(SELECT tag FROM npm_package_tags WHERE package_id=p.id ORDER BY tag) AS tags
                FROM generic_packages p JOIN gitlab_generic_package_imports r ON r.package_id=p.id
                WHERE p.project_id=$1 AND p.package_type=$2"
            }
            Data::CiVariables => {
                "SELECT v,r FROM ci_project_variables v JOIN gitlab_ci_variable_imports r
                ON r.variable_id=v.id WHERE v.project_id=$1"
            }
            Data::PipelineSchedules => {
                "SELECT s,r,ARRAY(SELECT v FROM ci_pipeline_schedule_variables v
                WHERE v.schedule_id=s.id ORDER BY v.id) AS variables FROM ci_pipeline_schedules s
                JOIN gitlab_ci_schedule_imports r ON r.schedule_id=s.id WHERE s.project_id=$1 AND NOT s.active"
            }
            Data::Pipelines => {
                "SELECT p,r,
                ARRAY(SELECT j FROM ci_jobs j WHERE j.pipeline_id=p.id ORDER BY j.id) AS jobs,
                ARRAY(SELECT (a.job_id,a.filename,a.file_type,sha256(a.data),a.digest,a.created_at,a.expires_at)
                    FROM ci_job_artifacts a JOIN ci_jobs j ON j.id=a.job_id
                    WHERE j.pipeline_id=p.id ORDER BY a.job_id,a.file_type) AS artifacts,
                ARRAY(SELECT v FROM ci_pipeline_variables v WHERE v.pipeline_id=p.id ORDER BY v.key) AS variables
                FROM ci_pipelines p JOIN gitlab_ci_pipeline_imports r ON r.pipeline_id=p.id
                WHERE p.project_id=$1 AND p.imported_history"
            }
            Data::DeployKeys => {
                let count: i64 = sqlx::query_scalar("SELECT count(*) FROM project_deploy_keys WHERE project_id=$1")
                    .bind(project).fetch_one(self.db).await?;
                ensure!(count as u64 == expected, "deploy key grants differ from the approved manifest");
                "SELECT d,k,r,g FROM project_deploy_keys d JOIN ssh_keys k ON k.id=d.key_id
                 JOIN gitlab_deploy_key_imports r ON r.key_id=k.id
                 JOIN gitlab_deploy_key_grant_imports g USING (source_instance,source_key)
                 JOIN gitlab_deploy_key_import_projects p USING (source_instance,source_project)
                 WHERE p.target_project=$1 AND d.project_id=$1 AND g.can_push=d.can_push"
            }
            Data::Snippets => {
                // Existing import receipts hash the project UUID.
                "SELECT to_jsonb(s) || jsonb_build_object('project_id',p.id) AS s
                 FROM snippets s JOIN forge_projects p ON p.api_id=s.project_id WHERE p.id=$1"
            }
            Data::ContainerRepositories => {
                "SELECT r FROM container_registry_repositories r WHERE project_id=$1"
            }
            _ => anyhow::bail!("unexpected database result stage"),
        };
        let query = format!(
            "SELECT sha256(convert_to(to_jsonb(row_data)::text,'UTF8')) FROM ({sql}) row_data ORDER BY 1"
        );
        let mut tx = self.db.begin().await?;
        sqlx::query("SET LOCAL TIME ZONE 'UTC'")
            .execute(&mut *tx)
            .await?;
        let mut rows = sqlx::query_scalar::<_, Vec<u8>>(&query).bind(project);
        if matches!(data, Data::GenericPackages | Data::NpmPackages) {
            rows = rows.bind(if data == Data::GenericPackages {
                "generic"
            } else {
                "npm"
            });
        }
        let hashes = rows.fetch_all(&mut *tx).await?;
        tx.commit().await?;
        ensure!(
            hashes.len() as u64 == expected,
            "{} count differs from the approved manifest",
            data.name()
        );
        Ok(sha256(&hashes.concat()))
    }
}

async fn verify_git(repo: &Path, tip: &str) -> Result<()> {
    // Wiki and snippet imports publish a single branch named main. A detached
    // HEAD or extra public refs can pass both rev-parse main and strict fsck.
    let head = git()
        .arg("--git-dir")
        .arg(repo)
        .args(["symbolic-ref", "--quiet", "--no-recurse", "HEAD"])
        .output()
        .await?;
    ensure!(
        head.status.success() && head.stdout == b"refs/heads/main\n",
        "imported repository HEAD changed"
    );
    let refs = git()
        .arg("--git-dir")
        .arg(repo)
        .args([
            "for-each-ref",
            "--count=2",
            "--format=%(objectname) %(refname)",
            "refs/heads/",
            "refs/tags/",
        ])
        .output()
        .await?;
    ensure!(
        refs.status.success() && refs.stdout == format!("{tip} refs/heads/main\n").as_bytes(),
        "imported repository refs changed"
    );
    crate::import::verify_objects(repo, "verify imported repository objects").await
}
