use super::super::{
    DISPLAYABLE, FIELDS, FileRow, PROJECT, Package, PackagePipelines, TABLES, detailed_package,
    find_pipeline, project_pipelines,
};
use super::{ApiRequest, Packages, Rows, Window, auth, graphql_error};
use crate::access::{Permission, WebResult, internal, missing};
use async_graphql::{
    Context, Error, ID, Object, Result, SimpleObject,
    connection::{Connection, Edge},
};
use serde::Deserialize;
use serde_json::Value;

mod metadata;
use metadata::{PackageDependencyLink, PackageMetadata};
const PACKAGE: &str = "gid://gitlab/Packages::Package/";
pub(super) const FILE: &str = "gid://gitlab/Packages::PackageFile/";

#[derive(Deserialize, serde::Serialize)]
#[serde(transparent)]
pub(in crate::v4) struct PackageId(String);
async_graphql::scalar!(PackageId, "PackagesPackageID");
impl PackageId {
    pub(super) fn number(&self) -> Result<i64> {
        self.0
            .strip_prefix(PACKAGE)
            .and_then(|id| id.parse().ok())
            .filter(|id| *id > 0)
            .ok_or_else(|| Error::new("Invalid package ID"))
    }
}
pub(super) async fn lookup(req: &ApiRequest, id: i64, level: Permission) -> WebResult<auth::Grant> {
    let project:i64=sqlx::query_scalar("SELECT pr.api_id FROM generic_packages p JOIN forge_projects pr ON pr.id=p.project_id WHERE p.id=$1")
        .bind(id).fetch_optional(&req.app.db).await.map_err(internal)?.ok_or_else(missing)?;
    auth::grant(&req.app, &req.headers, &project.to_string(), level).await
}

pub(in crate::v4) async fn detail(ctx: &Context<'_>, id: PackageId) -> Result<Node> {
    let req = ctx.data::<ApiRequest>()?;
    let id = id.number()?;
    let mut access = lookup(req, id, Permission::Read)
        .await
        .map_err(graphql_error)?;
    let row = detailed_package(&mut access, id)
        .await
        .map_err(graphql_error)?;
    let can_delete = access.role.is_some_and(|role| role >= Permission::Maintain);
    let public: bool = sqlx::query_scalar(
        "SELECT visibility='public' AND package_registry_level='enabled' FROM forge_projects WHERE id=$1",
    )
    .bind(row.project_id)
    .fetch_one(&mut *access.tx)
    .await
    .map_err(|e| graphql_error(internal(e)))?;
    let available = project_pipelines(&req.app, &mut access, row.latest_pipeline_id)
        .await
        .map_err(graphql_error)?;
    access
        .tx
        .commit()
        .await
        .map_err(|e| graphql_error(internal(e)))?;
    let mut node = Node::new(row, can_delete, &available);
    node.public = public;
    Ok(node)
}

pub(in crate::v4) struct Node {
    row: Package,
    pipeline: Option<Value>,
    can_delete: bool,
    public: bool,
}
impl Node {
    pub(super) fn new(row: Package, can_delete: bool, available: &PackagePipelines) -> Self {
        let pipeline = find_pipeline(&row, available).cloned();
        Self {
            row,
            pipeline,
            can_delete,
            public: false,
        }
    }
    fn owner(&self) -> PackageProject {
        let path = self.row.project_path.rsplit('/').next().unwrap_or_default();
        PackageProject {
            id: ID(format!("gid://gitlab/Project/{}", self.row.project_api_id)),
            path: path.into(),
            name: self.row.project_name.clone(),
            full_path: self.row.project_path.clone(),
            web_path: format!("/{}", self.row.project_path),
        }
    }
    fn url(&self, ctx: &Context<'_>, format: &str) -> Result<String> {
        Ok(format!(
            "{}api/v4/projects/{}/packages/{format}",
            ctx.data::<ApiRequest>()?.app.origin,
            self.row.project_api_id
        ))
    }
}
#[derive(SimpleObject)]
struct PackageProject {
    id: ID,
    path: String,
    name: String,
    full_path: String,
    web_path: String,
}
#[derive(SimpleObject)]
struct PackageTag {
    id: ID,
    name: String,
}
#[derive(SimpleObject)]
struct PackageLinks {
    web_path: Option<String>,
}
#[derive(SimpleObject)]
struct PackagePermissions {
    destroy_package: bool,
}
#[derive(SimpleObject)]
struct PackageAuthor {
    id: ID,
    name: String,
}
#[derive(SimpleObject)]
struct PackagePipeline {
    id: ID,
    sha: String,
    r#ref: String,
    commit_path: String,
    path: String,
    created_at: String,
    user: PackageAuthor,
    project: PackageProject,
}
#[derive(SimpleObject)]
struct PackageFile {
    id: ID,
    file_name: String,
    file_sha1: Option<String>,
    file_md5: Option<String>,
    file_sha256: String,
    size: i32,
    created_at: String,
    download_path: String,
}

#[Object(name = "Package")]
impl Node {
    async fn id(&self) -> ID {
        ID(format!("{PACKAGE}{}", self.row.id))
    }
    async fn name(&self) -> &str {
        &self.row.name
    }
    async fn version(&self) -> &str {
        &self.row.version
    }
    async fn package_type(&self) -> String {
        self.row.package_type.to_ascii_uppercase()
    }
    async fn status(&self) -> String {
        self.row.status.to_ascii_uppercase()
    }
    async fn status_message(&self) -> Option<&str> {
        None
    }
    async fn created_at(&self) -> String {
        self.row.created_at.to_rfc3339()
    }
    async fn updated_at(&self, ctx: &Context<'_>) -> Result<String> {
        let req = ctx.data::<ApiRequest>()?;
        let modified:chrono::DateTime<chrono::Utc>=sqlx::query_scalar(
            "SELECT coalesce(max(created_at),$2) FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL")
            .bind(self.row.id).bind(self.row.created_at).fetch_one(&req.app.db).await.map_err(|e|graphql_error(internal(e)))?;
        Ok(modified.to_rfc3339())
    }
    async fn last_downloaded_at(&self) -> Option<String> {
        self.row.last_downloaded_at.map(|date| date.to_rfc3339())
    }
    async fn public_package(&self) -> bool {
        self.public
    }
    async fn protection_rule_exists(&self, ctx: &Context<'_>) -> Result<bool> {
        let req = ctx.data::<ApiRequest>()?;
        if !req.app.package_delete_protection {
            return Ok(false);
        }
        sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM package_protection_rules r
             WHERE r.project_id=$1 AND r.package_type=$2
             AND $3 ILIKE replace(replace(replace(r.package_name_pattern, '%',chr(92)||'%'),'_',chr(92)||'_'),'*','%')
             AND r.minimum_access_level_for_delete IS NOT NULL)")
            .bind(self.row.project_id).bind(&self.row.package_type).bind(&self.row.name)
            .fetch_one(&req.app.db).await.map_err(|e|graphql_error(internal(e)))
    }
    async fn project(&self) -> PackageProject {
        self.owner()
    }
    async fn npm_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "npm/")
    }
    async fn pypi_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "pypi/simple")
    }
    async fn pypi_setup_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "pypi")
    }
    async fn nuget_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "nuget/index.json")
    }
    async fn maven_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "maven")
    }
    async fn conan_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "conan")
    }
    async fn composer_url(&self, ctx: &Context<'_>) -> Result<String> {
        self.url(ctx, "composer")
    }
    async fn composer_config_repository_url(&self, ctx: &Context<'_>) -> Result<String> {
        Ok(format!(
            "{}api/v4/group/{}/-/packages/composer/packages.json",
            ctx.data::<ApiRequest>()?.app.origin,
            self.row.project_path.split('/').next().unwrap_or_default()
        ))
    }
    #[graphql(name = "_links")]
    async fn links(&self) -> PackageLinks {
        PackageLinks {
            web_path: self
                .row
                .has_details()
                .then(|| format!("/{}/-/packages/{}", self.row.project_path, self.row.id)),
        }
    }
    async fn user_permissions(&self) -> PackagePermissions {
        PackagePermissions {
            destroy_package: self.can_delete,
        }
    }
    async fn tags(&self, first: Option<i32>) -> Result<Connection<usize, PackageTag>> {
        let mut tags = Connection::new(false, false);
        for (i, tag) in self
            .row
            .tags
            .as_array()
            .into_iter()
            .flatten()
            .take(usize::try_from(first.unwrap_or(100))?)
            .enumerate()
        {
            tags.edges.push(Edge::new(
                i,
                PackageTag {
                    id: ID(format!("gid://gitlab/Packages::Tag/{}", tag["id"])),
                    name: tag["name"].as_str().unwrap_or_default().into(),
                },
            ));
        }
        Ok(tags)
    }
    async fn pipelines(&self, first: Option<i32>) -> Connection<usize, PackagePipeline> {
        let mut pipeline = Connection::new(false, false);
        if let Some(data) = &self.pipeline
            && first.unwrap_or(1) > 0
        {
            let sha = data["sha"].as_str().unwrap_or_default().to_owned();
            let path = data["web_url"].as_str().unwrap_or_default().to_owned();
            let prefix = path.split("/-/pipelines/").next().unwrap_or_default();
            pipeline.edges.push(Edge::new(
                0,
                PackagePipeline {
                    id: ID(format!("gid://gitlab/Ci::Pipeline/{}", data["id"])),
                    commit_path: format!("{prefix}/-/commit/{sha}"),
                    sha,
                    path,
                    r#ref: data["ref"].as_str().unwrap_or_default().into(),
                    created_at: data["created_at"].as_str().unwrap_or_default().into(),
                    user: PackageAuthor {
                        id: ID(format!("gid://gitlab/User/{}", data["user"]["id"])),
                        name: data["user"]["name"].as_str().unwrap_or_default().into(),
                    },
                    project: self.owner(),
                },
            ));
        }
        pipeline
    }

    async fn metadata(&self, ctx: &Context<'_>) -> Result<Option<PackageMetadata>> {
        metadata::load(ctx, &self.row).await
    }
    async fn dependency_links(
        &self,
        ctx: &Context<'_>,
    ) -> Result<Connection<usize, PackageDependencyLink>> {
        metadata::dependencies(ctx, &self.row).await
    }
    async fn package_files(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<Rows<PackageFile>> {
        let window = Window::new(first, last, after, before)?;
        let req = ctx.data::<ApiRequest>()?;
        let total=sqlx::query_scalar("SELECT count(*) FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL")
            .bind(self.row.id).fetch_one(&req.app.db).await.map_err(|e|graphql_error(internal(e)))?;
        let files:Vec<FileRow>=sqlx::query_as(
            "SELECT id,package_id,path,pipeline_id,created_at,octet_length(data) AS size,sha256,sha1,metadata->>'md5' AS md5
             FROM generic_package_files WHERE package_id=$1 AND pending_delete_at IS NULL ORDER BY id LIMIT $2 OFFSET $3")
            .bind(self.row.id).bind(window.limit).bind(window.offset).fetch_all(&req.app.db).await.map_err(|e|graphql_error(internal(e)))?;
        let prefix = format!(
            "/api/v4/projects/{}/packages/{}/package_files",
            self.row.project_api_id, self.row.id
        );
        Ok(window.results(
            total,
            files.into_iter().map(|file| PackageFile {
                id: ID(format!("{FILE}{}", file.id)),
                file_name: file.path,
                file_sha1: file.sha1,
                file_sha256: file.sha256,
                file_md5: file.md5,
                size: file.size,
                created_at: file.created_at.to_rfc3339(),
                download_path: format!("{prefix}/{}/download", file.id),
            }),
        ))
    }
    async fn versions(
        &self,
        ctx: &Context<'_>,
        first: Option<i32>,
        last: Option<i32>,
        after: Option<String>,
        before: Option<String>,
    ) -> Result<Packages> {
        let window = Window::new(first, last, after, before)?;
        let req = ctx.data::<ApiRequest>()?;
        let filter = format!(
            "{TABLES} {PROJECT} AND p.name=$2 AND p.package_type=$3 AND p.version<>$4 AND {DISPLAYABLE}"
        );
        let total = sqlx::query_scalar(&format!("SELECT count(*) {filter}"))
            .bind(self.row.project_id)
            .bind(&self.row.name)
            .bind(&self.row.package_type)
            .bind(&self.row.version)
            .fetch_one(&req.app.db)
            .await
            .map_err(|e| graphql_error(internal(e)))?;
        let rows: Vec<Package> = if ctx.look_ahead().field("nodes").exists() {
            sqlx::query_as(&format!(
                "SELECT {FIELDS} {filter} ORDER BY p.version,p.id LIMIT $5 OFFSET $6"
            ))
            .bind(self.row.project_id)
            .bind(&self.row.name)
            .bind(&self.row.package_type)
            .bind(&self.row.version)
            .bind(window.limit)
            .bind(window.offset)
            .fetch_all(&req.app.db)
            .await
            .map_err(|e| graphql_error(internal(e)))?
        } else {
            Vec::new()
        };
        Ok(window.results(
            total,
            rows.into_iter().map(|row| Node {
                row,
                can_delete: self.can_delete,
                pipeline: None,
                public: self.public,
            }),
        ))
    }
}
