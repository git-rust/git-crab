//! Page data for the CE release index, detail and editor.
use super::{
    ApiRequest, Project, ProjectObject, ScheduleOwner, Time,
    boards::label_lists::cards::CardMilestone,
    graphql_error,
    planning::{MilestoneConnection, connection},
    repository::last_commit::Commit,
};
use crate::{
    App,
    v4::{
        releases::{PublishedRelease, ReleaseFilter, read_page},
        web_repository::{markdown, stock_shell},
    },
};
use async_graphql::{
    Context, Enum, Error, ID, Result, SimpleObject,
    connection::{self, Connection, Edge, OpaqueCursor},
};
use serde::Deserialize;
use serde_json::Value;

#[derive(Clone, Copy, PartialEq, Eq, Enum, Default)]
pub(super) enum ReleaseSort {
    #[default]
    ReleasedAtDesc,
    ReleasedAtAsc,
    CreatedAtDesc,
    CreatedAtAsc,
}

impl ReleaseSort {
    fn order(self) -> &'static str {
        match self {
            Self::ReleasedAtDesc => "r.released_at DESC",
            Self::ReleasedAtAsc => "r.released_at ASC",
            Self::CreatedAtDesc => "r.created_at DESC",
            Self::CreatedAtAsc => "r.created_at ASC",
        }
    }
}

#[derive(SimpleObject, Deserialize)]
struct ReleaseSource {
    format: String,
    url: String,
}

#[derive(SimpleObject)]
struct ReleaseSourceConnection {
    nodes: Vec<ReleaseSource>,
}

#[derive(SimpleObject)]
pub(super) struct ReleaseAssetLink {
    id: ID,
    name: String,
    url: String,
    direct_asset_url: Option<String>,
    direct_asset_path: Option<String>,
    link_type: String,
}

impl ReleaseAssetLink {
    pub(super) fn from_data(link: &Value, direct_asset_path: Option<String>) -> Result<Self> {
        let id = link["id"]
            .as_i64()
            .ok_or_else(|| Error::new("Invalid release link ID"))?;
        Ok(Self {
            id: ID(format!("gid://gitlab/Releases::Link/{id}")),
            name: string(link, "name")?,
            url: string(link, "url")?,
            direct_asset_path,
            direct_asset_url: link["direct_asset_url"].as_str().map(str::to_owned),
            link_type: string(link, "link_type")?.to_ascii_uppercase(),
        })
    }
}

#[derive(SimpleObject)]
struct ReleaseAssetLinkConnection {
    nodes: Vec<ReleaseAssetLink>,
}

#[derive(SimpleObject)]
struct ReleaseAssets {
    count: usize,
    sources: ReleaseSourceConnection,
    links: ReleaseAssetLinkConnection,
}

#[derive(SimpleObject)]
struct ReleaseEvidence {
    id: ID,
    filepath: String,
    collected_at: Time,
    sha: String,
}

#[derive(SimpleObject)]
struct ReleaseEvidenceConnection {
    nodes: Vec<ReleaseEvidence>,
}

#[derive(SimpleObject)]
struct ReleaseLinks {
    self_url: String,
    edit_url: Option<String>,
    opened_issues_url: Option<String>,
    closed_issues_url: Option<String>,
    opened_merge_requests_url: Option<String>,
    merged_merge_requests_url: Option<String>,
    closed_merge_requests_url: Option<String>,
}

#[derive(SimpleObject)]
pub(super) struct Release {
    id: ID,
    name: String,
    tag_name: String,
    tag_path: String,
    description: String,
    description_html: String,
    created_at: Time,
    released_at: Time,
    upcoming_release: bool,
    historical_release: bool,
    links: ReleaseLinks,
    assets: ReleaseAssets,
    evidences: ReleaseEvidenceConnection,
    author: Option<ScheduleOwner>,
    commit: Option<Commit>,
    milestones: MilestoneConnection,
}

impl Release {
    pub(super) fn from_row(app: &App, project: &Project, row: PublishedRelease) -> Result<Self> {
        let path = format!("{}/{}", project.owner, project.name);
        let mut data = row.data;
        let tag_name = string(&data, "tag_name")?;
        let tag_path =
            stock_shell::with_path(&app.origin, path.split('/').chain(["-", "tags", &tag_name]))
                .map_err(graphql_error)?;
        let self_url = string(&data["_links"], "self")?;
        let description = string(&data, "description")?;
        let created_at = serde_json::from_value(data["created_at"].take())?;
        let released_at = serde_json::from_value(data["released_at"].take())?;
        let author = &data["author"];
        let author = author["id"]
            .as_i64()
            .zip(author["username"].as_str())
            .map(|(id, name)| {
                ScheduleOwner::account(
                    app,
                    id,
                    name.to_owned(),
                    author["name"].as_str().unwrap_or(name).to_owned(),
                )
            });
        let sha = string(&data["commit"], "id")?;
        let commit = Commit::from_metadata(&sha, project.id, &path, &data["commit"]);
        let milestones = data["milestones"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|m| CardMilestone::from_data(&path, m))
            .collect();
        let sources: Vec<ReleaseSource> = serde_json::from_value(data["assets"]["sources"].take())?;
        let mut links = vec![];
        for link in data["assets"]["links"].as_array().into_iter().flatten() {
            let path = link["id"]
                .as_i64()
                .and_then(|id| row.paths.get(&id).cloned());
            links.push(ReleaseAssetLink::from_data(link, path)?);
        }
        let filtered = |collection: &str, state: &str| -> Result<Option<String>> {
            if !project.code_visible() {
                return Ok(None);
            }
            let mut url =
                stock_shell::with_path(&app.origin, path.split('/').chain(["-", collection]))
                    .map_err(graphql_error)?;
            url.query_pairs_mut()
                .append_pair("release_tag", &tag_name)
                .append_pair("scope", "all")
                .append_pair("state", state);
            Ok(Some(url.to_string()))
        };
        let navigation = ReleaseLinks {
            edit_url: row.editable.then(|| format!("{self_url}/edit")),
            self_url,
            opened_issues_url: filtered("issues", "opened")?,
            closed_issues_url: filtered("issues", "closed")?,
            opened_merge_requests_url: filtered("merge_requests", "opened")?,
            merged_merge_requests_url: filtered("merge_requests", "merged")?,
            closed_merge_requests_url: filtered("merge_requests", "closed")?,
        };
        Ok(Self {
            id: ID(format!("gid://gitlab/Release/{}", row.id)),
            name: string(&data, "name")?,
            tag_name,
            tag_path: tag_path.path().to_owned(),
            description_html: markdown::render_with_uploads(&description, Some(project.api_id)),
            description,
            historical_release: released_at < created_at,
            created_at: Time::millis(created_at),
            released_at: Time::millis(released_at),
            upcoming_release: data["upcoming_release"] == true,
            links: navigation,
            assets: ReleaseAssets {
                count: sources.len() + links.len(),
                sources: ReleaseSourceConnection { nodes: sources },
                links: ReleaseAssetLinkConnection { nodes: links },
            },
            evidences: ReleaseEvidenceConnection { nodes: vec![] },
            author,
            commit,
            milestones: connection(milestones, 0, false),
        })
    }
}

fn string(data: &Value, key: &str) -> Result<String> {
    data[key]
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| Error::new("Invalid release metadata"))
}

pub(super) type ReleaseConnection = Connection<OpaqueCursor<i64>, Release>;

impl ProjectObject {
    pub(super) async fn release_page(
        &self,
        ctx: &Context<'_>,
        tag: Option<String>,
        sort: ReleaseSort,
        window: impl FnOnce(i64) -> (i64, i64),
    ) -> Result<ReleaseConnection> {
        let req = ctx.data::<ApiRequest>()?;
        let path = format!("{}/{}", self.0.owner, self.0.name);
        let (total, start, rows) = read_page(
            &req.app,
            &req.headers,
            &path,
            &ReleaseFilter {
                tag,
                order: sort.order(),
                edit_links: true,
                ..Default::default()
            },
            window,
        )
        .await
        .map_err(graphql_error)?;
        let mut result = Connection::new(start > 0, start + (rows.len() as i64) < total);
        for (i, row) in rows.into_iter().enumerate() {
            result.edges.push(Edge::new(
                OpaqueCursor(start + i as i64 + 1),
                Release::from_row(&req.app, &self.0, row)?,
            ));
        }
        Ok(result)
    }
}

pub(super) async fn list(
    project: &ProjectObject,
    ctx: &Context<'_>,
    sort: Option<ReleaseSort>,
    after: Option<String>,
    before: Option<String>,
    first: Option<i32>,
    last: Option<i32>,
) -> Result<ReleaseConnection> {
    connection::query(
        after,
        before,
        first,
        last,
        |after, before, first, last| async move {
            project
                .release_page(ctx, None, sort.unwrap_or_default(), |total| {
                    super::boards::window(
                        total,
                        after,
                        before,
                        first.map(|v: usize| v.min(100)),
                        last.map(|v: usize| v.min(100)),
                    )
                })
                .await
        },
    )
    .await
}
