use super::{
    ApiRequest, Time,
    boards::{
        label_lists::{LabelObject, cards::CardMilestone},
        window,
    },
    graphql_error, internal,
    personal_access_tokens::Date,
};
use crate::v4::{group_planning::Scope, issues};
use async_graphql::{
    Context, Enum, Error, ID, InputObject, OutputType, Result,
    connection::{self, Connection, Edge, OpaqueCursor},
};
use sqlx::{FromRow, Postgres, QueryBuilder, postgres::PgRow};

pub(super) type LabelConnection = Connection<OpaqueCursor<i64>, LabelObject>;
pub(super) type MilestoneConnection = Connection<OpaqueCursor<i64>, CardMilestone>;

pub(super) struct Page {
    pub after: Option<String>,
    pub before: Option<String>,
    pub first: Option<i32>,
    pub last: Option<i32>,
}

fn db_error(error: sqlx::Error) -> Error {
    graphql_error(internal(error))
}

pub(super) fn connection<T: OutputType>(
    nodes: Vec<T>,
    start: i64,
    has_next: bool,
) -> Connection<OpaqueCursor<i64>, T> {
    let mut page = Connection::new(start > 0, has_next);
    page.edges.extend(
        nodes
            .into_iter()
            .enumerate()
            .map(|(i, node)| Edge::new(OpaqueCursor(start + i as i64 + 1), node)),
    );
    page
}

pub(super) fn assigned_labels(labels: Vec<LabelObject>) -> LabelConnection {
    connection(labels, 0, false)
}

const ISSUABLES: &str = "(forge_issues_available(p.id,$1) OR
    (forge_repository_code_readable(p.id,$1) AND forge_merge_requests_available(p.id,$1)))";
const GROUP_VISIBLE: &str = "(g.visibility='public' OR
    (g.visibility='internal' AND forge_can_read_internal($1)) OR
    EXISTS(SELECT FROM namespace_membership m WHERE m.namespace_id=g.id AND m.actor=$1))";

struct Catalog {
    scope: Scope,
    labels: bool,
    ancestors: bool,
    descendants: bool,
    only_groups: bool,
}

impl Catalog {
    fn query(&self, actor: &str, fields: &str) -> QueryBuilder<'static, Postgres> {
        let table = if self.labels {
            "project_labels"
        } else {
            "milestone_details"
        };
        let mut q = QueryBuilder::new(format!("SELECT {fields} FROM {table} x WHERE "));
        // $1 always binds the viewer, including for descendant visibility checks.
        q.push_bind(actor.to_owned()).push(" IS NOT NULL AND (");
        match self.scope {
            Scope::Project(id) => {
                q.push("x.project_id=").push_bind(id);
                if self.ancestors {
                    q.push(" OR forge_project_in_group($2,x.group_id)");
                } else if self.labels {
                    q.push(" OR x.group_id=(SELECT namespace_id FROM forge_projects WHERE id=$2)");
                }
            }
            Scope::Group(id) => {
                q.push("x.group_id IN (SELECT g.id FROM namespaces g JOIN namespaces parent ON parent.id=")
                    .push_bind(id)
                    .push(format!(" WHERE {GROUP_VISIBLE} AND (g.id=parent.id"));
                if self.ancestors {
                    q.push(" OR g.id=ANY(parent.traversal_ids)");
                }
                if self.descendants {
                    q.push(" OR parent.id=ANY(g.traversal_ids)");
                }
                q.push("))");
                // Group label searches include projects by default. Milestone
                // searches opt into both subgroups and projects together.
                if !self.only_groups && (self.labels || self.descendants) {
                    q.push(format!(
                        " OR x.project_id IN (SELECT p.id FROM forge_visible_projects($1) p
                        JOIN forge_projects pr ON pr.id=p.id WHERE {ISSUABLES} AND "
                    ));
                    if self.descendants {
                        q.push("forge_project_in_group(p.id,$2)");
                    } else {
                        q.push("p.namespace_id=$2");
                    }
                    if self.labels {
                        q.push(" AND NOT pr.archived AND NOT forge_group_archived(p.namespace_id)");
                    }
                    q.push(")");
                }
            }
        }
        q.push(")");
        q
    }
}

impl Page {
    async fn read<T, R>(
        self,
        ctx: &Context<'_>,
        catalog: Catalog,
        fields: &'static str,
        order: &'static str,
        filter: impl Fn(&mut QueryBuilder<'static, Postgres>) + Send + Sync,
        decode: fn(R) -> Result<T>,
    ) -> Result<Option<Connection<OpaqueCursor<i64>, T>>>
    where
        T: OutputType,
        R: for<'r> FromRow<'r, PgRow> + Send + Unpin,
    {
        let request = ctx.data::<ApiRequest>()?;
        let mut tx = issues::snapshot(&request.app.db)
            .await
            .map_err(graphql_error)?;
        let visible = match catalog.scope {
            Scope::Project(id) => sqlx::query_scalar::<_, bool>(&format!(
                "SELECT EXISTS(SELECT FROM forge_visible_projects($1) p WHERE p.id=$2 AND {ISSUABLES})"
            )).bind(&request.actor).bind(id).fetch_one(&mut *tx).await,
            Scope::Group(id) => sqlx::query_scalar::<_, bool>(&format!(
                "SELECT EXISTS(SELECT FROM namespaces g WHERE g.id=$2 AND g.kind='group' AND {GROUP_VISIBLE})"
            )).bind(&request.actor).bind(id).fetch_one(&mut *tx).await,
        }.map_err(db_error)?;
        if !visible {
            return Ok(None);
        }
        connection::query(
            self.after,
            self.before,
            self.first,
            self.last,
            |after, before, first, last| async move {
                let mut count = catalog.query(&request.actor, "count(*)");
                filter(&mut count);
                let total = count
                    .build_query_scalar::<i64>()
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(db_error)?;
                let (start, end) = window(total, after, before, first, last);
                let mut rows = catalog.query(&request.actor, fields);
                filter(&mut rows);
                rows.push(" ORDER BY ")
                    .push(order)
                    .push(" LIMIT ")
                    .push_bind(end - start)
                    .push(" OFFSET ")
                    .push_bind(start);
                let data = rows
                    .build_query_as::<R>()
                    .fetch_all(&mut *tx)
                    .await
                    .map_err(db_error)?;
                tx.commit().await.map_err(db_error)?;
                let nodes = data.into_iter().map(decode).collect::<Result<Vec<_>>>()?;
                Ok::<_, Error>(connection(nodes, start, end < total))
            },
        )
        .await
        .map(Some)
    }
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
pub(super) enum LabelSearchFieldList {
    Title,
    Description,
}

pub(super) fn search_fields() -> Vec<LabelSearchFieldList> {
    vec![
        LabelSearchFieldList::Title,
        LabelSearchFieldList::Description,
    ]
}

// Gitlab::SQL::Pattern requires all terms in one column. A single short
// milestone term falls back to an exact match. Quote SQL wildcards literally.
fn search_patterns(input: &str, minimum: usize) -> Vec<String> {
    let escape = |s: &str| {
        s.replace('\\', "\\\\")
            .replace('%', "\\%")
            .replace('_', "\\_")
    };
    let query = input.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut rest = query.as_str();
    let mut patterns = Vec::new();
    while !rest.is_empty() {
        let (term, tail) = rest
            .strip_prefix('"')
            .and_then(|s| s.split_once('"'))
            .filter(|(term, tail)| !term.is_empty() && (tail.is_empty() || tail.starts_with(' ')))
            .unwrap_or_else(|| rest.split_once(' ').unwrap_or((rest, "")));
        rest = tail.trim_start();
        if term.chars().count() >= minimum {
            patterns.push(format!("%{}%", escape(term)));
        }
    }
    if patterns.is_empty() && !query.is_empty() {
        patterns.push(escape(&query));
    }
    patterns
}

#[derive(FromRow)]
pub(super) struct StoredLabel {
    id: i64,
    group_id: Option<i64>,
    name: String,
    color: String,
    description: String,
    archived: bool,
}

impl From<StoredLabel> for LabelObject {
    fn from(row: StoredLabel) -> Self {
        Self::new(
            row.id,
            row.group_id,
            row.name,
            row.color,
            row.description,
            row.archived,
        )
    }
}

pub(super) struct Labels {
    pub title: Option<String>,
    pub search_term: Option<String>,
    pub search_in: Vec<LabelSearchFieldList>,
    pub archived: Option<bool>,
    pub include_ancestor_groups: Option<bool>,
    pub include_descendant_groups: Option<bool>,
    pub only_group_labels: Option<bool>,
}

impl Labels {
    pub(super) async fn read(
        self,
        ctx: &Context<'_>,
        scope: Scope,
        page: Page,
    ) -> Result<Option<LabelConnection>> {
        if self.title.is_some() && self.search_term.is_some() {
            return Err(Error::new("title and searchTerm are mutually exclusive"));
        }
        let terms = search_patterns(self.search_term.as_deref().unwrap_or_default(), 1);
        let catalog = Catalog {
            scope,
            labels: true,
            ancestors: self.include_ancestor_groups.unwrap_or_default(),
            descendants: self.include_descendant_groups.unwrap_or_default(),
            only_groups: self.only_group_labels.unwrap_or_default(),
        };
        page.read(
            ctx,
            catalog,
            "x.id,x.group_id,x.name,x.color,x.description,x.archived",
            "x.name COLLATE \"C\",x.id",
            |q| {
                if let Some(archived) = self.archived {
                    q.push(" AND x.archived=").push_bind(archived);
                }
                if let Some(title) = &self.title {
                    q.push(" AND x.name=").push_bind(title.clone());
                }
                if !terms.is_empty() {
                    // CE 19.6.2 disables the fuzzy_label_search flag by default.
                    // Its resolver uses substring matching even with fuzzySearch.
                    let fields: &[&str] = match self.search_in.as_slice() {
                        [LabelSearchFieldList::Title] => &["x.name"],
                        [LabelSearchFieldList::Description] => &["x.description"],
                        _ => &["x.name", "x.description"],
                    };
                    q.push(" AND (");
                    for (i, field) in fields.iter().enumerate() {
                        if i > 0 {
                            q.push(" OR ");
                        }
                        q.push(format!("{field} ILIKE ALL("))
                            .push_bind(terms.clone())
                            .push(")");
                    }
                    q.push(")");
                }
            },
            |row: StoredLabel| Ok(row.into()),
        )
        .await
    }
}

#[derive(Enum, Clone, Copy, Eq, PartialEq)]
#[graphql(rename_items = "lowercase")]
pub(super) enum MilestoneStateEnum {
    Active,
    Closed,
}

#[derive(InputObject)]
pub(super) struct Timeframe {
    start: Date,
    end: Date,
}

#[derive(Enum, Clone, Copy, Eq, PartialEq, Default)]
pub(super) enum MilestoneSort {
    #[default]
    DueDateAsc,
    DueDateDesc,
    ExpiredLastDueDateAsc,
    ExpiredLastDueDateDesc,
    CreatedAsc,
    CreatedDesc,
    UpdatedAsc,
    UpdatedDesc,
    #[graphql(name = "created_asc")]
    LegacyCreatedAsc,
    #[graphql(name = "created_desc")]
    LegacyCreatedDesc,
    #[graphql(name = "updated_asc")]
    LegacyUpdatedAsc,
    #[graphql(name = "updated_desc")]
    LegacyUpdatedDesc,
}

impl MilestoneSort {
    fn order(self) -> &'static str {
        match self {
            Self::DueDateAsc => "x.due_date ASC NULLS LAST,x.id DESC",
            Self::DueDateDesc => "x.due_date DESC NULLS LAST,x.id DESC",
            Self::ExpiredLastDueDateAsc => {
                "CASE WHEN x.due_date IS NULL THEN 1 WHEN x.due_date >= CURRENT_DATE THEN 0 ELSE 2 END,x.due_date ASC,x.id DESC"
            }
            Self::ExpiredLastDueDateDesc => {
                "CASE WHEN x.due_date IS NULL THEN 1 WHEN x.due_date >= CURRENT_DATE THEN 0 ELSE 2 END,x.due_date DESC,x.id DESC"
            }
            Self::CreatedAsc | Self::LegacyCreatedAsc => "x.created_at ASC,x.id DESC",
            Self::CreatedDesc | Self::LegacyCreatedDesc => "x.created_at DESC,x.id DESC",
            Self::UpdatedAsc | Self::LegacyUpdatedAsc => "x.updated_at ASC,x.id DESC",
            Self::UpdatedDesc | Self::LegacyUpdatedDesc => "x.updated_at DESC,x.id DESC",
        }
    }
}

pub(super) struct Milestones {
    pub ids: Option<Vec<ID>>,
    pub title: Option<String>,
    pub search_title: Option<String>,
    pub state: Option<MilestoneStateEnum>,
    pub sort: Option<MilestoneSort>,
    pub include_ancestors: Option<bool>,
    pub include_descendants: Option<bool>,
    pub timeframe: Option<Timeframe>,
    pub containing_date: Option<Time>,
}

impl Milestones {
    pub(super) async fn read(
        self,
        ctx: &Context<'_>,
        scope: Scope,
        page: Page,
    ) -> Result<Option<MilestoneConnection>> {
        let ids = self
            .ids
            .unwrap_or_default()
            .into_iter()
            .map(|id| {
                id.strip_prefix("gid://gitlab/Milestone/")
                    .and_then(|v| v.parse::<i64>().ok())
                    .filter(|id| *id > 0)
                    .ok_or_else(|| Error::new("Invalid milestone global ID"))
            })
            .collect::<Result<Vec<_>>>()?;
        let title = self.title.filter(|s| !s.trim().is_empty());
        let terms = search_patterns(self.search_title.as_deref().unwrap_or_default(), 2);
        let mut ranges = Vec::new();
        if let Some(range) = self.timeframe {
            if range.start.0 > range.end.0 {
                return Err(Error::new("start must be before end"));
            }
            ranges.push((range.start.0, range.end.0));
        }
        if let Some(date) = self.containing_date {
            ranges.push((date.0.date_naive(), date.0.date_naive()));
        }
        let catalog = Catalog {
            scope,
            labels: false,
            ancestors: self.include_ancestors.unwrap_or_default(),
            descendants: self.include_descendants.unwrap_or_default(),
            only_groups: false,
        };
        let fields = "x.data,(SELECT n.full_path||'/'||p.name FROM forge_projects p
            JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=x.project_id)";
        page.read(
            ctx,
            catalog,
            fields,
            self.sort.unwrap_or_default().order(),
            |q| {
                if !ids.is_empty() || title.is_some() {
                    q.push(" AND (x.id=ANY(")
                        .push_bind(ids.clone())
                        .push(") OR x.title=")
                        .push_bind(title.clone())
                        .push(")");
                }
                if !terms.is_empty() {
                    q.push(" AND x.title ILIKE ALL(")
                        .push_bind(terms.clone())
                        .push(")");
                }
                if let Some(state) = self.state {
                    q.push(" AND x.state=").push_bind(match state {
                        MilestoneStateEnum::Active => "active",
                        MilestoneStateEnum::Closed => "closed",
                    });
                }
                for &(start, end) in &ranges {
                    q.push(
                        " AND (x.start_date IS NOT NULL OR x.due_date IS NOT NULL)
                    AND (x.start_date IS NULL OR x.start_date<=",
                    )
                    .push_bind(end)
                    .push(") AND (x.due_date IS NULL OR x.due_date>=")
                    .push_bind(start)
                    .push(")");
                }
            },
            |(data, path): (serde_json::Value, Option<String>)| {
                CardMilestone::from_data(path.as_deref().unwrap_or_default(), &data)
                    .ok_or_else(|| Error::new("Invalid milestone data"))
            },
        )
        .await
    }
}
