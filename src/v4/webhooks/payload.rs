use crate::{
    App,
    access::{WebError, WebResult, internal},
};
use axum::http::StatusCode;
use chrono::{DateTime, SecondsFormat};
use serde_json::{Value, json};
use sqlx::{FromRow, PgConnection};
use uuid::Uuid;

#[derive(FromRow)]
pub(crate) struct Project {
    pub(crate) id: Uuid,
    pub(crate) api_id: i64,
    pub(crate) path: String,
    display_name: String,
    description: String,
    default_branch: String,
    namespace_name: String,
    visibility: String,
}

impl From<&crate::v4::Project> for Project {
    fn from(project: &crate::v4::Project) -> Self {
        Self {
            id: project.id,
            api_id: project.api_id,
            path: format!("{}/{}", project.owner, project.name),
            display_name: project.display_name.clone(),
            description: project.description.clone(),
            default_branch: project.default_branch.clone(),
            namespace_name: project.namespace_name.clone(),
            visibility: project.visibility.clone(),
        }
    }
}

impl Project {
    pub(crate) async fn load(db: &mut PgConnection, id: Uuid) -> WebResult<Self> {
        sqlx::query_as(
            "SELECT p.id,p.api_id,p.owner || '/' || p.name AS path,
                coalesce(p.display_name,p.name) AS display_name,p.description,p.default_branch,
                n.name AS namespace_name,p.visibility
             FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$1",
        )
        .bind(id)
        .fetch_one(db)
        .await
        .map_err(internal)
    }

    pub(crate) fn attributes(&self, app: &App) -> WebResult<Value> {
        let path = &self.path;
        let url = app.origin.join(path).map_err(internal)?;
        let http = format!("{url}.git");
        let ssh = app.ssh_info.as_ref().and_then(|info| {
            url.host()
                .map(|host| format!("ssh://git@{host}:{}/{path}.git", info.port))
        });
        let repo_url = ssh.as_deref().unwrap_or(&http);
        let visibility = match self.visibility.as_str() {
            "public" => 20,
            "internal" => 10,
            _ => 0,
        };
        let description = (!self.description.is_empty()).then_some(&self.description);
        Ok(json!({
            "id":self.api_id,"name":self.display_name,"description":description,
            "default_branch":self.default_branch,"path_with_namespace":path,"namespace":self.namespace_name,
            "visibility_level":visibility,"web_url":url.as_str(),"avatar_url":null,"ci_config_path":null,
            "git_ssh_url":ssh,"git_http_url":http,"homepage":url.as_str(),"url":repo_url,
            "ssh_url":ssh,"http_url":http,
        }))
    }
}

pub(crate) async fn project(app: &App, db: &mut PgConnection, id: Uuid) -> WebResult<Value> {
    Project::load(db, id).await?.attributes(app)
}

pub(crate) async fn user(app: &App, db: &mut PgConnection, username: &str) -> WebResult<Value> {
    let public_email = crate::v4::profiles::PUBLIC_EMAIL;
    let (id, name, email): (i64, String, Option<String>) = sqlx::query_as(&format!(
        "SELECT api_id,coalesce(display_name,username),{public_email} FROM accounts u WHERE username=$1"
    ))
    .bind(username)
    .fetch_one(db)
    .await
    .map_err(internal)?;
    Ok(json!({"id":id,"name":name,"username":username,
        "avatar_url":format!("{}api/v4/users/{id}/avatar", app.origin),
        "email":email.filter(|email| !email.is_empty()).as_deref().unwrap_or("[REDACTED]")}))
}

pub(crate) fn repository(project: &Value) -> Value {
    json!({"name":project["name"],"url":project["url"],"description":project["description"],"homepage":project["homepage"]})
}

pub(crate) async fn commit(
    repo: &crate::repository::Repo,
    project: &Value,
    head: &str,
) -> WebResult<Value> {
    let commits = match crate::v4::refs::commits(repo, &[head.to_owned()]).await {
        Ok(commits) => commits,
        Err(WebError(StatusCode::PAYLOAD_TOO_LARGE, _)) => {
            let row = bounded_commit(repo, head).await?;
            return commit_attributes(&row, project);
        }
        Err(error) => return Err(error),
    };
    let row = commits
        .get(head)
        .ok_or_else(|| internal("missing hook commit"))?;
    commit_attributes(row, project)
}

async fn bounded_commit(repo: &crate::repository::Repo, head: &str) -> WebResult<Value> {
    let raw = repo
        .git_prefix(
            &[
                "log",
                "--no-walk=unsorted",
                "--no-show-signature",
                "--format=%cI%x00%an%x00%ae%x00%B",
                head,
                "--",
            ],
            64 * 1024,
            |_| false,
        )
        .await?;
    let mut fields = raw.splitn(4, |byte| *byte == 0);
    let mut next = || String::from_utf8_lossy(fields.next().unwrap_or_default());
    let date = next();
    let author = next();
    let email = next();
    let message = next();
    let title: String = message
        .lines()
        .next()
        .unwrap_or_default()
        .chars()
        .take(100)
        .collect();
    eprintln!(
        "Truncated oversized webhook commit metadata for project {}",
        repo.id
    );
    Ok(
        json!({"id":head,"committed_date":date,"author_name":author,"author_email":email,
        "message":message,"title":title}),
    )
}

pub(crate) fn commit_attributes(row: &Value, project: &Value) -> WebResult<Value> {
    let head = row["id"]
        .as_str()
        .ok_or_else(|| internal("missing hook commit ID"))?;
    let url = project["web_url"]
        .as_str()
        .ok_or_else(|| internal("missing hook project URL"))?;
    let timestamp = row["committed_date"]
        .as_str()
        .and_then(|date| DateTime::parse_from_rfc3339(date).ok())
        .map(|date| date.to_rfc3339_opts(SecondsFormat::Secs, false));
    Ok(
        json!({"id":row["id"],"message":row["message"],"title":row["title"],
        "timestamp":timestamp,"url":format!("{url}/-/commit/{head}"),
        "author":{"name":row["author_name"],"email":row["author_email"]}}),
    )
}
