//! CE Basic Search uses the same visibility predicates for rows and sidebar counts.
use super::show::{Params, Scope};
use crate::{
    App,
    access::{WebResult, internal, missing},
    v4::{groups::VISIBLE_GROUPS, merge_requests, web_repository},
};
use axum::http::HeaderMap;
use serde_json::Value;
use sqlx::{
    Postgres, Row,
    postgres::{PgArguments, PgRow},
    query::Query,
};
use std::collections::{HashMap, HashSet};
use uuid::Uuid;

const PROJECTS: &str = "
    SELECT v.api_id AS id,v.owner||'/'||v.name AS path,v.display_name AS name,
        v.namespace,v.visibility::text AS visibility,coalesce(v.last_activity_at,v.created_at) AS updated_at,
        greatest(v.direct_level,v.group_level)::int AS access,
        (SELECT count(*) FROM project_stars WHERE project_id=v.id) AS stars
    FROM visible v
    WHERE strpos(lower(v.owner||'/'||v.name),lower($2))>0 OR strpos(lower(v.display_name),lower($2))>0
        OR strpos(lower(v.description),lower($2))>0";
const ITEMS: &str = "
    SELECT i.id,i.iid,v.owner||'/'||v.name AS path,i.title,left(i.description,320) AS description,
        i.author,i.created_at,i.updated_at,i.confidential,i.is_closed
    FROM visible v JOIN LATERAL forge_readable_issues($1,v.id) i ON true
    WHERE (strpos(lower(i.title),lower($2))>0 OR strpos(lower(i.description),lower($2))>0)
      AND ($6::text IS NULL OR i.is_closed=($6='closed'))
      AND ($7::boolean IS NULL OR i.confidential=$7)";
const REVIEWS: &str = "
    SELECT r.id,r.iid,v.owner||'/'||v.name AS path,r.title,left(r.description,320) AS description,
        r.author,r.created_at,r.updated_at,false AS confidential,false AS is_closed
    FROM visible v JOIN reviews r ON r.project_id=v.id
    WHERE forge_repository_code_readable(v.id,$1) AND forge_merge_requests_available(v.id,$1)
      AND (nullif($6::text,'') IS NULL OR r.source_branch=$6)
      AND (nullif($7::text,'') IS NULL OR r.target_branch=$7)
      AND (nullif($8::text,'') IS NULL OR r.source_branch<>$8)
      AND (nullif($9::text,'') IS NULL OR r.target_branch<>$9)
      AND (strpos(lower(r.title),lower($2))>0 OR strpos(lower(r.description),lower($2))>0)";
const MILESTONES: &str = "
    SELECT m.id,m.iid,m.title,left(m.description,320) AS description,
        coalesce(v.owner||'/'||v.name,'groups/'||g.full_path) AS path,
        coalesce(v.namespace||' / '||v.display_name,g.name) AS owner
    FROM project_milestones m LEFT JOIN visible v ON v.id=m.project_id
    LEFT JOIN namespace_membership gm ON gm.namespace_id=m.group_id AND gm.actor=$1
    LEFT JOIN namespaces g ON g.id=gm.namespace_id
    WHERE ((v.id IS NOT NULL AND forge_issues_available(v.id,$1)) OR
        ($4 IS NULL AND g.kind='group' AND NOT forge_group_pending_deletion(g.id)
         AND ($3 IS NULL OR $3=ANY(g.traversal_ids)) AND ($5 OR NOT forge_group_archived(g.id))))
      AND (strpos(lower(m.title),lower($2))>0 OR strpos(lower(m.description),lower($2))>0)";
const USERS: &str = "
    SELECT u.api_id AS id,u.username,coalesce(u.display_name,u.username) AS name,u.created_at
    FROM accounts u WHERE $1<>'' AND NOT u.blocked AND NOT u.resource_bot
      AND (strpos(lower(u.username),lower($2))>0 OR strpos(lower(u.display_name),lower($2))>0)
      AND ($3 IS NULL OR EXISTS (SELECT FROM namespace_membership gm WHERE gm.actor=u.username AND gm.namespace_id=$3))
      AND ($4 IS NULL OR EXISTS (SELECT FROM visible v JOIN project_membership m ON m.id=v.id AND m.actor=u.username))";

impl Params {
    pub(super) async fn context(&self, app: &App, actor: &str) -> WebResult<(Value, Value)> {
        let group = if let Some(id) = self.group_id {
            sqlx::query_scalar(&format!(
                "SELECT jsonb_build_object('id',n.id,'name',n.name,
                'full_path',n.full_path,'full_name',n.name) {VISIBLE_GROUPS}
                AND n.kind='group' AND n.id=$2 AND NOT forge_group_pending_deletion(n.id)"
            ))
            .bind(actor)
            .bind(id)
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?
        } else {
            Value::Null
        };
        let project = if let Some(id) = self.project_id {
            sqlx::query_scalar(
                "SELECT jsonb_build_object('id',p.api_id,'name',p.display_name,
                'full_path',p.owner||'/'||p.name,'namespace_id',p.namespace_id,
                'name_with_namespace',n.name||' / '||p.display_name)
                FROM forge_visible_projects($1) p JOIN namespaces n ON n.id=p.namespace_id
                WHERE p.api_id=$2 AND ($3::bigint IS NULL OR $3=ANY(n.traversal_ids))",
            )
            .bind(actor)
            .bind(id)
            .bind(self.group_id)
            .fetch_optional(&app.db)
            .await
            .map_err(internal)?
            .ok_or_else(missing)?
        } else {
            Value::Null
        };
        Ok((group, project))
    }

    fn query(&self, scope: Scope) -> String {
        let groups;
        let select = match scope {
            Scope::Projects => PROJECTS,
            Scope::WorkItems => ITEMS,
            Scope::MergeRequests => REVIEWS,
            Scope::Milestones => MILESTONES,
            Scope::Users => USERS,
            Scope::Groups => {
                groups=format!("SELECT n.id,n.name,n.full_path AS path,
                    coalesce((SELECT d.description FROM namespace_details d WHERE d.namespace_id=n.id),'') AS description,
                    (SELECT count(*) FROM visible v WHERE v.namespace_id=n.id) AS projects,
                    (SELECT count(*) FROM group_members m WHERE m.namespace_id=n.id AND forge_membership_active(m.expires_at)) AS members
                    {VISIBLE_GROUPS} AND n.kind='group' AND NOT forge_group_pending_deletion(n.id)
                    AND ($3 IS NULL OR $3=ANY(n.traversal_ids)) AND ($5 OR NOT forge_group_archived(n.id))
                    AND (strpos(lower(n.name),lower($2))>0 OR strpos(lower(n.full_path),lower($2))>0)");
                &groups
            }
        };
        format!("WITH visible AS (
            SELECT v.*,p.last_activity_at,p.created_at,n.name AS namespace
            FROM forge_visible_projects($1) v JOIN namespaces n ON n.id=v.namespace_id JOIN forge_projects p ON p.id=v.id
            WHERE ($3::bigint IS NULL OR $3=ANY(n.traversal_ids)) AND ($4::bigint IS NULL OR v.api_id=$4)
              AND ($5::boolean OR NOT (p.archived OR forge_group_archived(n.id)))
              AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(n.id)
        ), matched AS ({select})")
    }

    fn bind<'a>(
        &'a self,
        statement: &'a str,
        actor: &'a str,
        scope: Scope,
    ) -> Query<'a, Postgres, PgArguments> {
        let q = sqlx::query(statement)
            .bind(actor)
            .bind(self.term())
            .bind(self.group_id)
            .bind(self.project_id)
            .bind(self.include_archived.unwrap_or_default());
        if scope == Scope::MergeRequests {
            q.bind(&self.source_branch)
                .bind(&self.target_branch)
                .bind(&self.not_source_branch)
                .bind(&self.not_target_branch)
        } else if scope == Scope::WorkItems {
            q.bind(
                self.state
                    .as_deref()
                    .filter(|s| matches!(*s, "opened" | "closed")),
            )
            .bind(match self.confidential.as_deref() {
                Some("yes") => Some(true),
                Some("no") => Some(false),
                _ => None,
            })
        } else {
            q
        }
    }

    pub(super) async fn find(
        &self,
        app: &App,
        headers: &HeaderMap,
        actor: &str,
        scope: Scope,
        count_only: bool,
    ) -> WebResult<Matches> {
        let mut result = Matches::default();
        if self.term().is_empty() {
            return Ok(result);
        }
        let base = self.query(scope);
        let mut predicate = "";
        let mut selected = Vec::new();
        let state = self
            .state
            .as_deref()
            .filter(|s| matches!(*s, "opened" | "merged" | "closed"));
        if scope == Scope::MergeRequests
            && let Some(state) = state
        {
            // Live MR states are Git refs. Collect them only for matching repositories.
            let sql = format!("{base} SELECT DISTINCT path FROM matched");
            let roots = self
                .bind(&sql, actor, scope)
                .fetch_all(&app.db)
                .await
                .map_err(internal)?;
            result.read_states(app, headers, &roots).await?;
            selected.extend(
                result.states.iter().filter_map(|(id, value)| {
                    (state == "opened" || *value == state).then_some(*id)
                }),
            );
            predicate = if state == "opened" {
                "WHERE NOT id=ANY($10)"
            } else {
                "WHERE id=ANY($10)"
            };
        }
        let order = match scope {
            Scope::Projects | Scope::Groups | Scope::Users => "lower(name),id",
            Scope::Milestones => "lower(title),id",
            _ => "updated_at DESC,id",
        };
        let offset = i64::from(self.page().saturating_sub(1)) * 20;
        let sql = if count_only {
            format!("{base} SELECT count(*) AS total FROM matched {predicate}")
        } else {
            format!(
                "{base} SELECT *,count(*) OVER() AS total FROM matched {predicate} ORDER BY {order} LIMIT 20 OFFSET {offset}"
            )
        };
        let mut query = self.bind(&sql, actor, scope);
        if !predicate.is_empty() {
            query = query.bind(&selected);
        }
        let rows = query.fetch_all(&app.db).await.map_err(internal)?;
        result.total = rows.first().map_or(0, |row| row.get("total"));
        if !count_only {
            if scope == Scope::MergeRequests && state.is_none() {
                result.read_states(app, headers, &rows).await?;
            }
            result.rows = rows;
        }
        Ok(result)
    }
}

#[derive(Default)]
pub(super) struct Matches {
    pub total: i64,
    pub rows: Vec<PgRow>,
    pub states: HashMap<Uuid, &'static str>,
}

impl Matches {
    async fn read_states(
        &mut self,
        app: &App,
        headers: &HeaderMap,
        rows: &[PgRow],
    ) -> WebResult<()> {
        let mut seen = HashSet::new();
        for row in rows {
            let path: &str = row.get("path");
            if seen.insert(path) {
                let (owner, name) = path.rsplit_once('/').ok_or_else(missing)?;
                let repo = web_repository::open(app, headers, owner, name).await?;
                self.states
                    .extend(merge_requests::states(&app.db, &repo).await?);
            }
        }
        Ok(())
    }
}
