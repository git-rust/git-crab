use super::{
    ApiRequest, ProjectObject, graphql_error, personal_access_tokens::Date, project_id::ProjectId,
    snippet_content::VisibilityLevelsEnum,
};
use crate::{
    access::internal,
    v4::{PROJECT_FIELDS, Project},
};
use async_graphql::{
    Context, Enum, Error, ID, Object, Result, ScalarType, SimpleObject, Value,
    connection::{self, CursorType, OpaqueCursor, PageInfo},
};
use chrono::DateTime;
use serde::{Deserialize, Serialize};
use sqlx::{FromRow, Row};
use std::collections::BTreeMap;
use uuid::Uuid;

#[derive(Enum, Clone, Copy, PartialEq, Eq)]
pub(super) enum AccessLevelEnum {
    NoAccess = 0,
    MinimalAccess = 5,
    Guest = 10,
    Planner = 15,
    Reporter = 20,
    SecurityManager = 25,
    Developer = 30,
    Maintainer = 40,
    Owner = 50,
    Admin = 60,
}

#[derive(Enum, Clone, Copy, PartialEq, Eq)]
pub(super) enum ProjectArchived {
    Only,
    Include,
    Exclude,
}

#[derive(Enum, Copy, Clone, Eq, PartialEq)]
pub(super) enum ProjectSort {
    NameAsc,
    NameDesc,
    CreatedAsc,
    CreatedDesc,
    UpdatedAsc,
    UpdatedDesc,
    LatestActivityAsc,
    LatestActivityDesc,
    StarsAsc,
    StarsDesc,
    IdAsc,
    IdDesc,
    Similarity,
    PathAsc,
    PathDesc,
    StorageSizeAsc,
    StorageSizeDesc,
    #[graphql(name = "created_asc", deprecation = "Use CREATED_ASC")]
    LegacyCreatedAsc,
    #[graphql(name = "created_desc", deprecation = "Use CREATED_DESC")]
    LegacyCreatedDesc,
    #[graphql(name = "updated_asc", deprecation = "Use UPDATED_ASC")]
    LegacyUpdatedAsc,
    #[graphql(name = "updated_desc", deprecation = "Use UPDATED_DESC")]
    LegacyUpdatedDesc,
}

impl ProjectSort {
    // Contributed and starred project lists keep their previous set of accepted sorts.
    pub(super) fn list_order(self) -> Result<String> {
        match self {
            Self::PathAsc
            | Self::PathDesc
            | Self::StorageSizeAsc
            | Self::StorageSizeDesc
            | Self::LegacyCreatedAsc
            | Self::LegacyCreatedDesc
            | Self::LegacyUpdatedAsc
            | Self::LegacyUpdatedDesc => Err(Error::new("Unsupported project list sort")),
            sort => Ok(async_graphql::InputType::to_value(&sort)
                .to_string()
                .to_ascii_lowercase()),
        }
    }
}

pub(super) enum UserScope {
    Group(i64),
    Starred,
    Contributed { include_personal: bool },
}

#[derive(Default)]
pub(super) struct Query {
    pub(super) scope: Option<UserScope>,
    pub(super) membership: Option<bool>,
    pub(super) search: Option<String>,
    pub(super) search_namespaces: Option<bool>,
    pub(super) topics: Option<Vec<String>>,
    pub(super) personal: Option<bool>,
    pub(super) sort: Option<String>,
    pub(super) namespace_path: Option<ID>,
    pub(super) ids: Option<Vec<ID>>,
    pub(super) full_paths: Option<Vec<String>>,
    pub(super) with_merge_requests_enabled: Option<bool>,
    pub(super) with_issues_enabled: Option<bool>,
    pub(super) archived: Option<ProjectArchived>,
    pub(super) min_access_level: Option<AccessLevelEnum>,
    pub(super) programming_language_name: Option<String>,
    pub(super) aimed_for_deletion: Option<bool>,
    pub(super) not_aimed_for_deletion: Option<bool>,
    pub(super) marked_for_deletion_on: Option<Date>,
    pub(super) active: Option<bool>,
    pub(super) visibility_level: Option<VisibilityLevelsEnum>,
}

#[derive(SimpleObject)]
struct ProjectEdge {
    cursor: String,
    node: Option<ProjectObject>,
}

pub(super) struct ProjectConnection {
    total: i64,
    edges: Vec<ProjectEdge>,
    page_info: PageInfo,
}

#[Object]
impl ProjectConnection {
    async fn count(&self, limit: Option<i32>) -> Result<i32> {
        if limit.is_some_and(|n| n <= 0) {
            return Err(Error::new("Count limit must be positive"));
        }
        let upper = limit.map_or(i64::MAX, |n| i64::from(n) + 1);
        Ok(self.total.min(upper).min(i64::from(i32::MAX)) as i32)
    }

    async fn nodes(&self) -> Option<Vec<Option<&ProjectObject>>> {
        Some(self.edges.iter().map(|edge| edge.node.as_ref()).collect())
    }

    async fn edges(&self) -> Option<Vec<Option<&ProjectEdge>>> {
        Some(self.edges.iter().map(Some).collect())
    }

    async fn page_info(&self) -> &PageInfo {
        &self.page_info
    }
}

// CE encodes a keyset as base64url JSON. The primary key is always last,
// including when an alphabetical sort has several identical project names.
#[derive(Deserialize, Serialize)]
struct Keyset {
    #[serde(flatten)]
    primary: BTreeMap<String, String>,
    id: String,
}

struct Order {
    key: &'static str,
    expression: &'static str,
    kind: &'static str,
    ascending: bool,
}

impl Order {
    fn new(sort: Option<&str>, search: &str) -> Self {
        let sort = sort.unwrap_or(if search.is_empty() {
            "id_desc"
        } else {
            "similarity"
        });
        let (field, ascending) = match sort.rsplit_once('_') {
            Some((field, "asc")) => (field, true),
            Some((field, "desc")) => (field, false),
            _ => (sort, false),
        };
        let (key, expression, kind) = match field {
            "id" => ("id", "p.api_id", "bigint"),
            "name" => ("name", "lower(p.display_name)", "text"),
            "path" => ("path", "p.name", "text"),
            "full_path" => ("project_full_path", "p.owner||'/'||p.name", "text"),
            "created" | "created_at" | "created_date" => {
                ("created_at", "pr.created_at", "timestamptz")
            }
            "updated" | "updated_at" => ("updated_at", "pr.updated_at", "timestamptz"),
            "latest_activity" => ("last_activity_at", "pr.last_activity_at", "timestamptz"),
            "stars" => (
                "star_count",
                "(SELECT count(*) FROM project_stars WHERE project_id=p.id)",
                "bigint",
            ),
            "similarity" if !search.is_empty() => (
                "similarity",
                "round((forge_project_similarity(p.name,$2) +
                0.7*forge_project_similarity(p.display_name,$2) +
                0.2*forge_project_similarity(coalesce(p.description,''),$2))::numeric,2)",
                "numeric",
            ),
            _ => return Self::new(None, ""),
        };
        Self {
            key,
            expression,
            kind,
            ascending,
        }
    }

    fn boundary(&self, cursor: String) -> Result<(String, i64)> {
        let invalid = || Error::new(format!("Invalid input: {cursor:?}"));
        let mut wire = OpaqueCursor::<Keyset>::decode_cursor(&cursor)
            .map_err(|_| invalid())?
            .0;
        let id = wire
            .id
            .parse::<i64>()
            .ok()
            .filter(|n| *n > 0)
            .ok_or_else(invalid)?;
        let value = if self.key == "id" {
            wire.id
        } else {
            wire.primary.remove(self.key).ok_or_else(invalid)?
        };
        let valid = match self.kind {
            "timestamptz" => DateTime::parse_from_str(&value, "%Y-%m-%d %H:%M:%S%.f %z").is_ok(),
            "bigint" => value.parse::<i64>().is_ok_and(|n| n >= 0),
            "numeric" => {
                value.len() <= 8 && value.parse::<f32>().is_ok_and(|n| (0.0..=1.9).contains(&n))
            }
            _ => !value.contains('\0'),
        };
        if !valid || !wire.primary.is_empty() {
            return Err(invalid());
        }
        Ok((value, id))
    }

    fn edge(&self, row: &sqlx::postgres::PgRow) -> sqlx::Result<ProjectEdge> {
        let project = Project::from_row(row)?;
        let mut primary = BTreeMap::new();
        if self.key != "id" {
            primary.insert(self.key.to_owned(), row.try_get("cursor_value")?);
        }
        let cursor = OpaqueCursor(Keyset {
            primary,
            id: project.api_id.to_string(),
        })
        .encode_cursor();
        Ok(ProjectEdge {
            cursor,
            node: Some(ProjectObject::new(project)),
        })
    }
}

fn project_id(id: ID) -> Result<i64> {
    ProjectId::parse(Value::String(id.0.clone()))
        .map(|gid| gid.number())
        .map_err(|_| {
            if id.starts_with("gid://gitlab/") {
                Error::new(format!("{} is not a valid ID for Project.", id.0))
            } else {
                Error::new(format!("{} is not a valid GitLab ID.", id.0))
            }
        })
}

// Only inspect the default branch of projects whose code this actor can read.
// Bound the number of Git processes and the size of each filename listing.
async fn language_matches(
    request: &ApiRequest,
    ids: Vec<Uuid>,
    language: &str,
) -> Result<Vec<Uuid>> {
    use crate::{
        access::Permission,
        repository::{LIST_LIMIT, Repo},
    };
    if ids.len() > 256 {
        return Err(Error::new(
            "Narrow the language filter to at most 256 projects",
        ));
    }
    let language = match language.to_ascii_lowercase().as_str() {
        "c++" => "cpp",
        "c#" => "csharp",
        "dockerfile" => "docker",
        "makefile" => "make",
        _ => language,
    };
    let mut matched = Vec::new();
    for id in ids {
        let repo = Repo::authorized(&request.app, request.actor.clone(), id, Permission::Read)
            .map_err(graphql_error)?;
        let Some(paths) = repo
            .output(&["ls-tree", "-rz", "--name-only", "HEAD", "--"], LIST_LIMIT)
            .await
            .map_err(graphql_error)?
        else {
            continue;
        };
        if paths
            .split(|&byte| byte == 0)
            .filter_map(|path| std::str::from_utf8(path).ok())
            .filter_map(super::repository::blob_language)
            .any(|value| value.eq_ignore_ascii_case(language))
        {
            matched.push(id);
        }
    }
    Ok(matched)
}

impl Query {
    pub(super) async fn load(
        self,
        ctx: &Context<'_>,
        after: Option<String>,
        before: Option<String>,
        first: Option<i32>,
        last: Option<i32>,
    ) -> Result<ProjectConnection> {
        let request = ctx.data::<ApiRequest>()?;
        if first.is_some() && last.is_some() {
            return Err(Error::new(
                "Can only provide either `first` or `last`, not both",
            ));
        }
        let present = |cursor: Option<String>| cursor.filter(|value| !value.is_empty());
        connection::query_with(
            present(after),
            present(before),
            first,
            last,
            |after: Option<String>, before: Option<String>, first, last| async move {
                let limit = first.or(last).unwrap_or(100).min(100);
                self.page(
                    request,
                    after,
                    before,
                    limit,
                    last.is_some() && first.is_none(),
                )
                .await
            },
        )
        .await
    }

    async fn page(
        self,
        request: &ApiRequest,
        after: Option<String>,
        before: Option<String>,
        limit: usize,
        backwards: bool,
    ) -> Result<ProjectConnection> {
        let search = self.search.as_deref().unwrap_or("").trim();
        let order = Order::new(self.sort.as_deref(), search);
        let (after_value, after_id) = after
            .map(|value| order.boundary(value))
            .transpose()?
            .unzip();
        let (before_value, before_id) = before
            .map(|value| order.boundary(value))
            .transpose()?
            .unzip();
        let (after, before) = if order.ascending {
            (">", "<")
        } else {
            ("<", ">")
        };
        let cursor = match order.kind {
            "timestamptz" => {
                "to_char(p.ordering AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS.US000 +0000')"
            }
            "numeric" => "trim_scale(p.ordering)::text",
            _ => "p.ordering::text",
        };
        // Filter before counting, cursor pagination and the optional language scan.
        let mut filters = include_str!("project_filters.sql").to_owned();
        match self.scope {
            Some(UserScope::Group(id)) => {
                filters.push_str(&format!(" AND forge_project_in_group(p.id,{id})"))
            }
            Some(UserScope::Starred) => filters.push_str(
                " AND EXISTS(SELECT FROM project_stars WHERE project_id=p.id AND username=$1)",
            ),
            Some(UserScope::Contributed { include_personal }) => {
                filters.push_str(concat!(
                    " AND p.id IN (",
                    include_str!("../dashboard/contributions.sql"),
                    ")"
                ));
                if !include_personal {
                    filters.push_str(" AND NOT (n.kind='user' AND p.owner=$1)");
                }
            }
            None => (),
        }
        let sql = format!(
            include_str!("projects.sql"),
            filters = filters,
            sort = order.expression,
            kind = order.kind,
            project_fields = PROJECT_FIELDS,
            cursor = cursor,
            after = after,
            before = before,
            direction = if order.ascending != backwards {
                "ASC"
            } else {
                "DESC"
            },
            tie_breaker = if backwards { "ASC" } else { "DESC" }
        );
        if self
            .full_paths
            .as_ref()
            .is_some_and(|paths| paths.len() > 50)
        {
            return Err(Error::new("You cannot provide more than 50 full_paths"));
        }
        let paths = self
            .full_paths
            .filter(|paths| !paths.is_empty())
            .map(|paths| {
                paths
                    .into_iter()
                    .map(|path| path.to_lowercase())
                    .collect::<Vec<_>>()
            });
        let ids = self
            .ids
            .map(|ids| ids.into_iter().map(project_id).collect::<Result<Vec<_>>>())
            .transpose()?;
        let topics = self
            .topics
            .unwrap_or_default()
            .into_iter()
            .map(|topic| topic.trim().to_owned())
            .filter(|topic| !topic.is_empty())
            .collect::<Vec<_>>();
        let member = self
            .min_access_level
            .map(|level| level as i32)
            .or_else(|| self.membership.unwrap_or(false).then_some(0));
        let archived = match self.archived {
            Some(ProjectArchived::Only) => Some(true),
            Some(ProjectArchived::Exclude) => Some(false),
            _ => None,
        };
        let db_error = |error| graphql_error(internal(error));
        let namespace = self
            .namespace_path
            .map(|path| path.0)
            .filter(|path| !path.is_empty());
        let language_sql;
        let filtered = |sql| {
            sqlx::query::<sqlx::Postgres>(sql)
                .bind(&request.actor)
                .bind(search)
                .bind(self.search_namespaces.unwrap_or(false))
                .bind(member)
                .bind(&topics)
                .bind(self.personal.unwrap_or(false) && !request.actor.is_empty())
                .bind(&namespace)
                .bind(&ids)
                .bind(&paths)
                .bind(self.with_merge_requests_enabled.unwrap_or(false))
                .bind(archived)
                .bind(self.aimed_for_deletion.unwrap_or(false))
                .bind(self.not_aimed_for_deletion.unwrap_or(false))
                .bind(self.marked_for_deletion_on.as_ref().map(|date| date.0))
                .bind(self.active)
                .bind(self.visibility_level.map(VisibilityLevelsEnum::value))
                .bind(self.with_issues_enabled.unwrap_or(false))
        };
        let language_ids = if let Some(language) = self
            .programming_language_name
            .as_deref()
            .map(str::trim)
            .filter(|language| !language.is_empty())
        {
            language_sql = format!(
                "SELECT p.id {filters} AND forge_repository_code_readable(p.id,$1) LIMIT 257"
            );
            let ids = filtered(&language_sql)
                .try_map(|row| row.try_get("id"))
                .fetch_all(&request.app.db)
                .await
                .map_err(db_error)?;
            Some(language_matches(request, ids, language).await?)
        } else {
            None
        };
        let rows = filtered(&sql)
            .bind(after_value)
            .bind(after_id)
            .bind(before_value)
            .bind(before_id)
            .bind((limit + 1) as i64)
            .bind(language_ids)
            .fetch_all(&request.app.db)
            .await
            .map_err(db_error)?;
        let total = rows[0].try_get("total").map_err(db_error)?;
        let mut edges = Vec::with_capacity(rows.len());
        for row in rows {
            if row
                .try_get::<Option<i64>, _>("api_id")
                .map_err(db_error)?
                .is_some()
            {
                edges.push(order.edge(&row).map_err(db_error)?);
            }
        }
        let extra = edges.len() > limit;
        edges.truncate(limit);
        if backwards {
            edges.reverse();
        }
        let page_info = PageInfo {
            has_previous_page: after_id.is_some() || (backwards && extra),
            has_next_page: before_id.is_some() || (!backwards && extra),
            start_cursor: edges.first().map(|edge| edge.cursor.clone()),
            end_cursor: edges.last().map(|edge| edge.cursor.clone()),
        };
        Ok(ProjectConnection {
            total,
            edges,
            page_info,
        })
    }
}
