use super::{
    NewReview, Review, ReviewEdit, check_text, insert_record, lock_review, may_edit, object,
    rotate_generation,
};
use crate::{
    App,
    access::{Permission, WebError, WebResult, internal, missing},
    repository::Repo,
    v4::metadata::ReviewMetadata,
};
use axum::http::StatusCode;
use serde::{Deserialize, Serialize};
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Clone, Default, Serialize, Deserialize)]
pub(crate) struct Options {
    create: bool,
    title: Option<String>,
    description: Option<String>,
    target: Option<String>,
    target_project: Option<String>,
    draft: Option<bool>,
    remove_source_branch: Option<bool>,
    squash: Option<bool>,
    labels: Vec<String>,
    unlabel: Vec<String>,
}

fn bad(reason: &'static str) -> WebError {
    WebError(StatusCode::BAD_REQUEST, reason)
}

impl Options {
    pub(crate) fn parse(values: &[String]) -> Result<Option<Self>, &'static str> {
        let mut opts = Self::default();
        let mut seen = false;
        let mut bytes = 0usize;
        for value in values {
            let Some(key) = value
                .strip_prefix("merge_request.")
                .or_else(|| value.strip_prefix("mr."))
            else {
                continue;
            };
            bytes += key.len();
            if bytes > 64 * 1024 {
                return Err("Merge request push options are too long");
            }
            let (key, value) = key
                .split_once('=')
                .map_or((key, None), |(key, value)| (key, Some(value)));
            let text = || {
                value
                    .filter(|s| !s.is_empty())
                    .ok_or("Expected a merge request option value")
            };
            let flag = || match value {
                None | Some("" | "true" | "1") => Ok(true),
                Some("false" | "0") => Ok(false),
                _ => Err("Invalid boolean merge request option"),
            };
            match key {
                "create" => opts.create = flag()?,
                "title" => opts.title = Some(text()?.into()),
                "description" => opts.description = Some(text()?.replace("\\n", "\n")),
                "target" => opts.target = Some(text()?.into()),
                "target_project" => opts.target_project = Some(text()?.into()),
                "remove_source_branch" => opts.remove_source_branch = Some(flag()?),
                "draft" => opts.draft = Some(flag()?),
                "squash" => opts.squash = Some(flag()?),
                "label" => opts.labels.push(text()?.into()),
                "unlabel" => opts.unlabel.push(text()?.into()),
                _ => return Err("Unsupported merge request push option; merge request unchanged"),
            }
            seen = true;
        }
        Ok(seen.then_some(opts))
    }

    pub(crate) async fn apply(
        &self,
        app: &App,
        conn: &mut PgConnection,
        project: Uuid,
        actor: &str,
        branch: &str,
        sha: &str,
    ) -> WebResult<()> {
        let (default,path,is_fork,user_id,role):(String,String,bool,i64,String)=sqlx::query_as(
            "SELECT p.default_branch,p.owner||'/'||p.name,EXISTS(SELECT FROM project_forks WHERE project_id=p.id),u.api_id,p.role
             FROM project_access p JOIN accounts u ON u.username=p.actor WHERE p.id=$1 AND p.actor=$2")
            .bind(project).bind(actor).fetch_optional(&mut *conn).await.map_err(internal)?.ok_or_else(missing)?;
        let role = crate::push_access::lock_membership(
            conn,
            project,
            actor,
            Permission::from_role(&role)?,
        )
        .await?;
        if role < Permission::Write {
            return Err(WebError(
                StatusCode::FORBIDDEN,
                "Write access is required for merge request push options",
            ));
        }
        if self.target_project.as_ref().is_some_and(|p| p != &path)
            || is_fork && self.target_project.is_none()
        {
            return Err(bad(
                "Cross-project merge request push options are unavailable",
            ));
        }
        if branch == default && self.target.is_none() {
            return Ok(());
        }
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended(jsonb_build_array($1::uuid,$2::text)::text,732))")
            .bind(project).bind(branch).execute(&mut *conn).await.map_err(internal)?;
        let repo = Repo::authorized(app, actor.to_owned(), project, role)?;
        let source_ref = format!("refs/heads/{branch}");
        let current = object(&repo, &source_ref).await?.ok_or_else(missing)?;
        if current != sha
            && repo
                .output(&["merge-base", "--is-ancestor", sha, &current], 64)
                .await?
                .is_none()
        {
            return Err(bad("Pushed branch history was replaced"));
        }
        let existing = open_review(conn, &repo, branch).await?;
        if existing.is_none() && !self.create {
            return Err(bad(
                "merge_request.create is required to open a new merge request",
            ));
        }
        let target = self
            .target
            .as_deref()
            .or_else(|| existing.as_ref().map(|r| r.target_branch.as_str()))
            .unwrap_or(&default);
        if target == branch
            || target.len() > 1024
            || target.contains('\0')
            || repo
                .output(&["check-ref-format", &format!("refs/heads/{target}")], 64)
                .await?
                .is_none()
        {
            return Err(bad("Invalid merge request target branch"));
        }
        let target_oid = object(&repo, &format!("refs/heads/{target}"))
            .await?
            .ok_or_else(missing)?;
        let metadata = ReviewMetadata::for_push(
            self.labels.clone(),
            self.unlabel.clone(),
            existing.is_none().then_some(user_id),
        );
        if let Some(review) = existing {
            if !may_edit(&repo, &review) {
                return Err(WebError(StatusCode::FORBIDDEN, "Merge request edit denied"));
            }
            let before = super::webhook::before(app, conn, &repo, review.id).await?;
            let edit = ReviewEdit {
                description_is_null: false,
                title: self.title.clone(),
                description: self.description.clone(),
                draft: self.draft,
                squash: self.squash,
                remove_source_branch: self.remove_source_branch,
            };
            metadata.lock_labels(conn, project).await?;
            if let Some(target) = &self.target
                && target != &review.target_branch
            {
                crate::review_sources::check_open_pair(
                    conn,
                    &repo,
                    repo.id,
                    branch,
                    target,
                    Some(review.id),
                )
                .await?;
            }
            if edit.requested() {
                edit.apply(conn, &repo, &review, true, false).await?;
            } else if !rotate_generation(&repo, review.id, true).await? {
                return Err(bad("Merge request is no longer open"));
            }
            if let Some(target) = &self.target {
                sqlx::query("UPDATE reviews SET target_branch=$2 WHERE id=$1")
                    .bind(review.id)
                    .bind(target)
                    .execute(&mut *conn)
                    .await
                    .map_err(internal)?;
            }
            edit.refresh_closing_candidates(conn, &repo, &review, self.target.is_some())
                .await?;
            metadata
                .apply(conn, project, review.iid, &repo.actor)
                .await?;
            sqlx::query(
                "UPDATE reviews SET updated_at=greatest(updated_at,clock_timestamp()),
                    updated_by_id=(SELECT api_id FROM accounts WHERE username=$2) WHERE id=$1",
            )
            .bind(review.id)
            .bind(&repo.actor)
            .execute(&mut *conn)
            .await
            .map_err(internal)?;
            if let Some(before) = before {
                super::webhook::enqueue(
                    app,
                    conn,
                    &repo,
                    review.id,
                    &repo.actor,
                    super::webhook::Change::Update(before),
                )
                .await?;
            }
        } else {
            let title = match &self.title {
                Some(title) => title.clone(),
                None => {
                    let count = repo
                        .read(
                            &["rev-list", "--count", &format!("{target_oid}..{sha}"), "--"],
                            64,
                        )
                        .await?;
                    if count == b"1\n" {
                        String::from_utf8_lossy(
                            &repo
                                .read(&["show", "-s", "--format=%s", sha, "--"], 65536)
                                .await?,
                        )
                        .trim()
                        .to_string()
                    } else {
                        branch.replace(['-', '_'], " ")
                    }
                }
            };
            check_text(&title, 256)?;
            if self
                .description
                .as_ref()
                .is_some_and(|d| d.len() > 65536 || d.contains('\0'))
            {
                return Err(bad("Invalid description"));
            }
            let new = NewReview {
                title,
                description: self.description.clone(),
                source_branch: branch.into(),
                target_branch: target.to_owned(),
                target_project_id: None,
                milestone_id: None,
                draft: self.draft,
                remove_source_branch: self.remove_source_branch.unwrap_or(false),
                squash: self.squash,
                metadata,
            };
            insert_record(app, conn, &repo, new, Uuid::new_v4(), repo.id).await?;
        }
        Ok(())
    }
}

async fn open_review(
    conn: &mut PgConnection,
    repo: &Repo,
    branch: &str,
) -> WebResult<Option<Review>> {
    let ids:Vec<Uuid>=sqlx::query_scalar(
        "SELECT r.id FROM reviews r WHERE r.project_id=$1 AND r.source_branch=$2 AND r.imported_state IS NULL
         AND NOT EXISTS(SELECT FROM review_sources s WHERE s.review_id=r.id) ORDER BY r.iid DESC")
        .bind(repo.id).bind(branch).fetch_all(&mut *conn).await.map_err(internal)?;
    for id in ids {
        let review = lock_review(conn, repo.id, id).await?;
        if object(repo, &format!("refs/forge/closed/{id}"))
            .await?
            .is_none()
            && object(repo, &format!("refs/forge/merged/{id}/head"))
                .await?
                .is_none()
        {
            return Ok(Some(review));
        }
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::Options;
    #[test]
    fn merge_request_options_keep_label_boundaries_and_replace_scalars() {
        let args = [
            "ci.skip",
            "merge_request.create",
            "merge_request.label=good first issue",
            "mr.label=review",
            "merge_request.title=First",
            "merge_request.title=Second",
            "merge_request.description=a\\nb",
        ]
        .map(str::to_owned);
        let opts = Options::parse(&args).unwrap().unwrap();
        assert!(opts.create);
        assert_eq!(opts.labels, ["good first issue", "review"]);
        assert_eq!(opts.title.as_deref(), Some("Second"));
        assert_eq!(opts.description.as_deref(), Some("a\nb"));
        assert!(Options::parse(&["merge_request.target".into()]).is_err());
        assert!(
            Options::parse(&[
                "merge_request.create".into(),
                "merge_request.auto_merge".into()
            ])
            .is_err()
        );
    }
}
