use crate::{
    access::{WebError, WebResult, internal},
    repository::Repo,
};
use axum::http::StatusCode;
use regex::Regex;
use sqlx::{PgConnection, PgPool};
use std::sync::LazyLock;
use uuid::Uuid;

pub(super) async fn enabled(db: &PgPool, project: Uuid) -> WebResult<bool> {
    sqlx::query_scalar("SELECT EXISTS(SELECT FROM ci_catalog_projects WHERE project_id=$1)")
        .bind(project)
        .fetch_one(db)
        .await
        .map_err(internal)
}

pub(super) async fn set_enabled(
    db: &mut PgConnection,
    project: Uuid,
    description: &str,
    enabled: bool,
) -> WebResult<()> {
    if enabled {
        if description.trim().is_empty() {
            return Err(super::bad_request(
                "To set the project as a catalog resource, the project must have a description.",
            ));
        }
        sqlx::query("INSERT INTO ci_catalog_projects(project_id) VALUES($1) ON CONFLICT DO NOTHING")
            .bind(project)
            .execute(db)
            .await
    } else {
        sqlx::query("DELETE FROM ci_catalog_projects WHERE project_id=$1")
            .bind(project)
            .execute(db)
            .await
    }
    .map_err(internal)?;
    Ok(())
}

pub(super) async fn publish_release(
    db: &mut PgConnection,
    repo: &Repo,
    release: Uuid,
    tag: &str,
    sha: &str,
) -> WebResult<()> {
    let Some(description): Option<String> = sqlx::query_scalar(
        "SELECT p.description FROM ci_catalog_projects c JOIN forge_projects p ON p.id=c.project_id
         WHERE c.project_id=$1 FOR SHARE OF c",
    )
    .bind(repo.id)
    .fetch_optional(&mut *db)
    .await
    .map_err(internal)?
    else {
        return Ok(());
    };
    let invalid = |message| WebError(StatusCode::UNPROCESSABLE_ENTITY, message);
    if repo
        .output(&["cat-file", "-t", &format!("{sha}:README.md")], 32)
        .await?
        .as_deref()
        != Some(b"blob\n")
    {
        return Err(invalid("Project must have a README"));
    }
    if description.trim().is_empty() {
        return Err(invalid("Project must have a description"));
    }
    static TEMPLATE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^templates/[A-Za-z0-9_.-]+(?:/template)?\.yml$").unwrap());
    let entries = repo
        .read(&["ls-tree", "-rz", sha, "--", "templates"], 2 * 1024 * 1024)
        .await?;
    let count = entries
        .split(|byte| *byte == 0)
        .filter(|entry| {
            let Some(tab) = entry.iter().position(|byte| *byte == b'\t') else {
                return false;
            };
            matches!(entry.get(..7), Some(b"100644 " | b"100755 "))
                && std::str::from_utf8(&entry[tab + 1..]).is_ok_and(|path| TEMPLATE.is_match(path))
        })
        .take(101)
        .count();
    match count {
        0 => {
            return Err(invalid(
                "Project must contain components. Ensure you are using the correct directory structure",
            ));
        }
        101 => return Err(invalid("Release cannot contain more than 100 components")),
        _ => {}
    }
    let prefix = tag.starts_with('v');
    let mut version = semver::Version::parse(tag.strip_prefix('v').unwrap_or(tag))
        .map_err(|_| invalid("Semver must follow semantic version"))?;
    let number =
        |number| i32::try_from(number).map_err(|_| invalid("Semver must follow semantic version"));
    version.build = semver::BuildMetadata::EMPTY;
    let name = format!("{}{version}", if prefix { "v" } else { "" });
    sqlx::query(
        "INSERT INTO ci_catalog_versions(project_id,release_id,major,minor,patch,prerelease,version)
         VALUES($1,$2,$3,$4,$5,$6,$7)",
    )
    .bind(repo.id)
    .bind(release)
    .bind(number(version.major)?)
    .bind(number(version.minor)?)
    .bind(number(version.patch)?)
    .bind((!version.pre.is_empty()).then(|| version.pre.as_str()))
    .bind(name)
    .execute(db)
    .await
    .map_err(internal)?;
    Ok(())
}

pub(crate) struct ComponentRelease {
    pub catalog_enabled: bool,
    pub sha: Option<String>,
    pub version: Option<String>,
    pub range: bool,
}

pub(crate) async fn component_release<'c>(
    db: impl sqlx::PgExecutor<'c>,
    project: Uuid,
    reference: &str,
) -> Result<ComponentRelease, sqlx::Error> {
    static PARTIAL: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^([0-9]+)(?:\.([0-9]+))?$").unwrap());
    let (range, major, minor) = if reference == "~latest" {
        (true, None, None)
    } else if let Some(parts) = PARTIAL.captures(reference) {
        let number = |index| {
            parts
                .get(index)
                .map(|part| part.as_str().parse().unwrap_or(-1))
        };
        (true, number(1), number(2))
    } else {
        (false, None, None)
    };
    let (catalog_enabled, sha, version) = sqlx::query_as(
        "SELECT c.project_id IS NOT NULL,coalesce(v.commit_sha,r.commit_sha),v.version
         FROM forge_projects p
         LEFT JOIN ci_catalog_projects c ON c.project_id=p.id
         LEFT JOIN project_releases r ON r.project_id=p.id AND r.tag_name=$2
         LEFT JOIN LATERAL (
             SELECT release.commit_sha,v.version FROM ci_catalog_versions v
             JOIN project_releases release ON release.id=v.release_id
             WHERE v.project_id=c.project_id AND (
                 (NOT $3 AND v.release_id=r.id) OR
                 ($3 AND v.prerelease IS NULL AND ($4::int IS NULL OR v.major=$4)
                     AND ($5::int IS NULL OR v.minor=$5)))
             ORDER BY v.major DESC,v.minor DESC,v.patch DESC,release.created_at,release.tag_name
             LIMIT 1
         ) v ON true
         WHERE p.id=$1",
    )
    .bind(project)
    .bind(reference)
    .bind(range)
    .bind(major)
    .bind(minor)
    .fetch_one(db)
    .await?;
    Ok(ComponentRelease {
        catalog_enabled,
        sha,
        version,
        range,
    })
}
