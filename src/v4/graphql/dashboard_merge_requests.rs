//! Data for CE’s personal and group merge request lists, including Search.
//! Count and page queries use the same permission, Git state and reviewer filters.
use super::{
    ApiRequest, DENIED, Time,
    blob_merge_requests::State,
    boards::label_lists::cards::{AssigneeWildcard, MilestoneWildcard},
    graphql_error,
    mr_list::{
        self, MergeRequestConnection, MergeRequestId, MergeRequestReviewState as Review,
        MergeRequestsResolverNegatedParams, Pagination, ReviewerWildcard, Sort, SubscriptionStatus,
        UnionedMergeRequestFilterInput, Window,
    },
};
use crate::{
    access::{Permission, internal},
    repository::Repo,
    reviews,
    v4::{approvals, merge_requests},
};
use async_graphql::{Context, Error, Result};
use sqlx::{Postgres, QueryBuilder};
use std::collections::HashMap;
use uuid::Uuid;

pub(super) enum Scope {
    Authored(bool),
    Assigned,
    AssigneeOrReviewer,
    Requested,
    Search { include_archived: bool },
    Source(Uuid),
    Group { id: i64, include_subgroups: bool },
}

#[derive(Default)]
pub(super) struct Filters {
    pub(super) state: Option<State>,
    pub(super) search: Option<String>,
    pub(super) search_in: Option<Vec<mr_list::IssuableSearchableField>>,
    pub(super) source_branches: Option<Vec<String>>,
    pub(super) target_branches: Option<Vec<String>>,
    pub(super) sort: Option<Sort>,
    pub(super) review_state: Option<Review>,
    pub(super) review_states: Option<Vec<Review>>,
    pub(super) ignored_reviewer_username: Option<String>,
    pub(super) reviewer_wildcard_id: Option<ReviewerWildcard>,
    pub(super) reviewer_username: Option<String>,
    pub(super) assignee_usernames: Option<Vec<String>>,
    pub(super) assignee_wildcard_id: Option<AssigneeWildcard>,
    pub(super) author_username: Option<String>,
    pub(super) approved_by: Option<Vec<String>>,
    pub(super) label_name: Option<Vec<String>>,
    pub(super) milestone_title: Option<String>,
    pub(super) milestone_wildcard_id: Option<MilestoneWildcard>,
    pub(super) my_reaction_emoji: Option<String>,
    pub(super) subscribed: Option<SubscriptionStatus>,
    pub(super) merged_before: Option<Time>,
    pub(super) merged_after: Option<Time>,
    pub(super) merged_by: Option<String>,
    pub(super) draft: Option<bool>,
    pub(super) not: Option<MergeRequestsResolverNegatedParams>,
    pub(super) or: Option<UnionedMergeRequestFilterInput>,
}

#[derive(sqlx::FromRow)]
struct Candidate {
    project_id: Uuid,
    id: Uuid,
    api_id: i64,
    source_branch: String,
    target_branch: String,
    reviewer: Option<String>,
    approved_sha: Option<String>,
    unapproved_sha: Option<String>,
    imported: bool,
    imported_approval: bool,
}

impl Candidate {
    fn review_state(&self, head: Option<&str>) -> Review {
        if (self.imported && self.imported_approval)
            || (head.is_some() && self.approved_sha.as_deref() == head)
        {
            Review::Approved
        } else if head.is_some() && self.unapproved_sha.as_deref() == head {
            Review::Unapproved
        } else {
            Review::Unreviewed
        }
    }
}

impl Filters {
    fn append(&self, query: &mut QueryBuilder<'_, Postgres>, scope: Scope) -> Result<()> {
        match scope {
            Scope::Authored(true) => query.push(" AND (r.author=$1 OR r.assignee_name=$1)"),
            Scope::Authored(false) => query.push(" AND r.author=$1"),
            Scope::Assigned => query.push(" AND r.assignee_name=$1"),
            Scope::AssigneeOrReviewer => query.push(" AND (r.assignee_name=$1 OR v.username=$1)"),
            Scope::Requested => query.push(" AND v.username=$1"),
            Scope::Source(id) => query
                .push(" AND coalesce((SELECT s.source_project_id FROM review_sources s WHERE s.review_id=r.id),r.project_id)=")
                .push_bind(id),
            Scope::Group {
                id,
                include_subgroups: true,
            } => query
                .push(" AND forge_project_in_group(r.project_id,")
                .push_bind(id)
                .push(")"),
            Scope::Group {
                id,
                include_subgroups: false,
            } => query.push(" AND p.namespace_id=").push_bind(id),
            Scope::Search { .. } => &mut *query,
        };
        if let Some(search) = self
            .search
            .as_deref()
            .map(str::trim)
            .filter(|term| !term.is_empty())
        {
            use mr_list::IssuableSearchableField::{Description, Title};
            let fields = self.search_in.as_deref().unwrap_or_default();
            query
                .push(" AND ((")
                .push_bind(fields.is_empty() || fields.contains(&Title))
                .push(" AND strpos(lower(r.title),lower(")
                .push_bind(search.to_owned())
                .push("))>0) OR (")
                .push_bind(fields.is_empty() || fields.contains(&Description))
                .push(" AND strpos(lower(r.description),lower(")
                .push_bind(search.to_owned())
                .push("))>0))");
        }
        for (field, branches) in [
            ("r.source_branch", &self.source_branches),
            ("r.target_branch", &self.target_branches),
        ] {
            if let Some(branches) = branches
                && !branches.is_empty()
            {
                query
                    .push(" AND ")
                    .push(field)
                    .push("=ANY(")
                    .push_bind(branches.clone())
                    .push(")");
            }
        }
        if let Some(value) = self.draft {
            query
                .push(" AND (forge_ready_title(r.title)<>r.title)=")
                .push_bind(value);
        }
        if let Some(value) = &self.author_username {
            query.push(" AND r.author=").push_bind(value.clone());
        }
        if let Some(names) = &self.assignee_usernames
            && !names.is_empty()
        {
            query
                .push(" AND r.assignee_name=ANY(")
                .push_bind(names.clone())
                .push(")");
        }
        if let Some(wildcard) = self.assignee_wildcard_id {
            query.push(match wildcard {
                AssigneeWildcard::Any => " AND r.assignee_name IS NOT NULL",
                AssigneeWildcard::None => " AND r.assignee_name IS NULL",
                AssigneeWildcard::Me => " AND r.assignee_name=$1",
            });
        }
        if let Some(value) = &self.reviewer_username {
            query.push(" AND v.username=").push_bind(value.clone());
        }
        if let Some(wildcard) = self.reviewer_wildcard_id {
            query
                .push(" AND (v.username IS NOT NULL)=")
                .push_bind(wildcard == ReviewerWildcard::Any);
        }
        if let Some(value) = &self.merged_by {
            query.push(" AND merged.actor=").push_bind(value.clone());
        }
        if let Some(value) = &self.merged_after {
            query
                .push(" AND coalesce(h.merged_at,merged.created_at)>=")
                .push_bind(value.0);
        }
        if let Some(value) = &self.merged_before {
            query
                .push(" AND coalesce(h.merged_at,merged.created_at)<=")
                .push_bind(value.0);
        }
        if let Some(names) = &self.label_name {
            query.push(" AND r.labels @> ").push_bind(names.clone());
        }
        if let Some(value) = &self.milestone_title {
            query
                .push(" AND r.milestone_title=")
                .push_bind(value.clone());
        }
        if let Some(wildcard) = self.milestone_wildcard_id {
            query.push(match wildcard {
                MilestoneWildcard::Any => " AND r.milestone_id IS NOT NULL",
                MilestoneWildcard::None => " AND r.milestone_id IS NULL",
                MilestoneWildcard::Started => {
                    " AND (r.milestone->>'start_date')::date<=current_date"
                }
                MilestoneWildcard::Upcoming => {
                    " AND (r.milestone->>'start_date')::date>current_date"
                }
            });
        }
        if let Some(emoji) = &self.my_reaction_emoji {
            query.push(" AND EXISTS(SELECT FROM review_awards WHERE review_id=r.api_id AND username=$1 AND name=").push_bind(emoji.clone()).push(")");
        }
        if let Some(value) = self.subscribed {
            query.push(" AND EXISTS(SELECT FROM thread_subscriptions WHERE project_id=r.project_id AND review_iid=r.iid AND username=$1 AND subscribed=").push_bind(value==SubscriptionStatus::ExplicitlySubscribed).push(")");
        }
        if let Some(not) = &self.not {
            if let Some(name) = &not.author_username {
                query.push(" AND r.author<>").push_bind(name.clone());
            }
            if let Some(names) = &not.assignee_usernames {
                query
                    .push(" AND coalesce(r.assignee_name,'')<>ALL(")
                    .push_bind(names.clone())
                    .push(")");
            }
            if let Some(name) = &not.reviewer_username {
                query
                    .push(" AND v.username IS DISTINCT FROM ")
                    .push_bind(name.clone());
            }
            if let Some(names) = not.label_name.as_ref().or(not.labels.as_ref()) {
                query.push(" AND NOT r.labels && ").push_bind(names.clone());
            }
            if let Some(title) = &not.milestone_title {
                query
                    .push(" AND r.milestone_title IS DISTINCT FROM ")
                    .push_bind(title.clone());
            }
            if let Some(emoji) = &not.my_reaction_emoji {
                query.push(" AND NOT EXISTS(SELECT FROM review_awards WHERE review_id=r.api_id AND username=$1 AND name=").push_bind(emoji.clone()).push(")");
            }
            for (field, branches) in [
                ("r.source_branch", &not.source_branches),
                ("r.target_branch", &not.target_branches),
            ] {
                if let Some(branches) = branches
                    && !branches.is_empty()
                {
                    query
                        .push(" AND ")
                        .push(field)
                        .push("<>ALL(")
                        .push_bind(branches.clone())
                        .push(")");
                }
            }
            if not.only_reviewer.unwrap_or_default() || not.release_tag.is_some() {
                return Err(Error::new("This merge request exclusion is unavailable"));
            }
        }
        if let Some(names) = self
            .or
            .as_ref()
            .and_then(|or| or.assignee_usernames.as_ref())
            && !names.is_empty()
        {
            query
                .push(" AND r.assignee_name=ANY(")
                .push_bind(names.clone())
                .push(")");
        }
        if matches!(scope, Scope::Source(_)) {
            query.push(" ORDER BY r.api_id DESC");
            return Ok(());
        }
        query
            .push(" ORDER BY ")
            .push(match self.sort.unwrap_or(Sort::UpdatedDesc) {
                Sort::UpdatedDesc | Sort::LegacyUpdatedDesc => "t.updated_at DESC",
                Sort::UpdatedAsc | Sort::LegacyUpdatedAsc => "t.updated_at ASC",
                Sort::CreatedDesc | Sort::LegacyCreatedDesc => "r.created_at DESC",
                Sort::CreatedAsc | Sort::LegacyCreatedAsc => "r.created_at ASC",
                Sort::MergedAtDesc => "coalesce(h.merged_at,merged.created_at) DESC NULLS LAST",
                Sort::MergedAtAsc => "coalesce(h.merged_at,merged.created_at) ASC NULLS LAST",
                Sort::TitleDesc => "r.title DESC",
                Sort::TitleAsc => "r.title ASC",
                Sort::MilestoneDueAsc => "r.milestone->>'due_date' ASC NULLS LAST",
                Sort::MilestoneDueDesc => "r.milestone->>'due_date' DESC NULLS LAST",
                Sort::PopularityDesc => {
                    "(SELECT count(*) FROM review_awards WHERE review_id=r.api_id) DESC"
                }
                Sort::PopularityAsc => {
                    "(SELECT count(*) FROM review_awards WHERE review_id=r.api_id) ASC"
                }
                _ => return Err(Error::new("This merge request sort is unavailable")),
            })
            .push(",r.api_id DESC");
        Ok(())
    }

    async fn matches(&self, request: &ApiRequest, repo: &Repo, row: &Candidate) -> Result<bool> {
        let not = self.not.as_ref();
        let excludes = not
            .and_then(|n| n.review_states.as_deref())
            .unwrap_or_default();
        let excluded_votes = not
            .and_then(|n| n.approved_by.as_deref())
            .unwrap_or_default();
        let votes = self.approved_by.as_deref().unwrap_or_default();
        let states = self.review_states.as_deref().unwrap_or_default();
        let union = self
            .or
            .as_ref()
            .and_then(|o| o.review_states.as_deref())
            .unwrap_or_default();
        let reviewer = row
            .reviewer
            .as_deref()
            .filter(|name| Some(*name) != self.ignored_reviewer_username.as_deref());
        let filter_state = self.review_state.is_some()
            || !states.is_empty()
            || !excludes.is_empty()
            || !union.is_empty();
        let filter_votes = !votes.is_empty() || !excluded_votes.is_empty();
        // An approval is valid only for the current source revision. The same
        // reader supports fork refs, merge receipts and imported archives.
        let head = if filter_votes
            || (filter_state && (row.approved_sha.is_some() || row.unapproved_sha.is_some()))
        {
            reviews::status(
                &request.app.db,
                repo,
                row.id,
                &row.source_branch,
                &row.target_branch,
            )
            .await
            .map_err(graphql_error)?
            .revisions
            .map(|r| r.head)
        } else {
            None
        };
        if filter_votes {
            let mut db = request
                .app
                .db
                .acquire()
                .await
                .map_err(internal)
                .map_err(graphql_error)?;
            let (approvers, _) = approvals::votes(
                &mut db,
                row.id,
                head.as_deref(),
                row.imported,
                &request.actor,
            )
            .await
            .map_err(graphql_error)?;
            let approved = |username: &String| {
                approvers
                    .iter()
                    .any(|entry| entry["user"]["username"].as_str() == Some(username.as_str()))
            };
            if !votes.iter().all(approved) || excluded_votes.iter().any(approved) {
                return Ok(false);
            }
        }
        let state = reviewer.map(|_| row.review_state(head.as_deref()));
        if self.review_state.is_some_and(|s| Some(s) != state)
            || (!states.is_empty() && !state.is_some_and(|s| states.contains(&s)))
            || state.is_some_and(|s| excludes.contains(&s))
        {
            return Ok(false);
        }
        if let Some(or) = &self.or
            && (or.reviewer_wildcard.is_some()
                || or.only_reviewer_username.is_some()
                || !union.is_empty())
        {
            return Ok(or
                .reviewer_wildcard
                .is_some_and(|f| (f == ReviewerWildcard::Any) == reviewer.is_some())
                || or
                    .only_reviewer_username
                    .as_deref()
                    .is_some_and(|name| Some(name) == reviewer)
                || state.is_some_and(|s| union.contains(&s)));
        }
        Ok(true)
    }

    pub(super) async fn list(
        &self,
        ctx: &Context<'_>,
        username: Option<&str>,
        scope: Scope,
        paging: Pagination,
    ) -> Result<MergeRequestConnection> {
        let request = ctx.data::<ApiRequest>()?;
        if (request.actor.is_empty() && !matches!(scope, Scope::Group { .. } | Scope::Source(_)))
            || username.is_some_and(|u| u != request.actor)
        {
            return Err(Error::new(DENIED));
        }
        let window = Window::new(paging)?;
        let mut query=QueryBuilder::<Postgres>::new(
            "SELECT r.id,r.api_id,r.project_id,r.source_branch,r.target_branch,
             v.username AS reviewer,v.unapproved_sha,a.head_sha AS approved_sha,
             h.review_id IS NOT NULL AS imported,
             EXISTS(SELECT FROM gitlab_review_approvals WHERE review_id=r.id AND username=v.username) AS imported_approval
             FROM forge_readable_projects(");
        query.push_bind(&request.actor).push(") access
             JOIN review_details r ON r.project_id=access.id JOIN reviews t ON t.id=r.id
             JOIN forge_projects p ON p.id=access.id
             LEFT JOIN review_reviewers v ON v.project_id=r.project_id AND v.review_iid=r.iid
               AND EXISTS(SELECT FROM forge_readable_projects(v.username) visible WHERE visible.id=r.project_id)
             LEFT JOIN review_approvals a ON a.review_id=r.id AND a.username=v.username
             LEFT JOIN gitlab_review_history h ON h.review_id=r.id
             LEFT JOIN review_activity merged ON merged.review_id=r.id AND merged.action='accepted'
             WHERE forge_merge_requests_available(p.id,$1) AND forge_repository_code_readable(p.id,$1)
               AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)");
        query.push(match scope {
            Scope::Search {
                include_archived: true,
            } => "",
            Scope::Search {
                include_archived: false,
            } => " AND NOT p.archived AND NOT forge_group_archived(p.namespace_id)",
            _ => " AND NOT p.archived",
        });
        self.append(&mut query, scope)?;
        let candidates = query
            .build_query_as::<Candidate>()
            .fetch_all(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        let mut project_states = HashMap::new();
        let mut ids = Vec::new();
        let state = self.state.unwrap_or(State::Opened);
        for row in candidates {
            // Cache Git refs, not repository permits. A namespace may span
            // more repositories than the server's concurrent transfer limit.
            let repo = Repo::authorized(
                &request.app,
                request.actor.clone(),
                row.project_id,
                Permission::Read,
            )
            .map_err(graphql_error)?;
            let states = match project_states.entry(row.project_id) {
                std::collections::hash_map::Entry::Occupied(e) => e.into_mut(),
                std::collections::hash_map::Entry::Vacant(e) => {
                    let states = merge_requests::states(&request.app.db, &repo)
                        .await
                        .map_err(graphql_error)?;
                    e.insert(states)
                }
            };
            let current = match states.get(&row.id) {
                Some(&"merged") => State::Merged,
                Some(_) => State::Closed,
                None => State::Opened,
            };
            if (state == State::All || state == current)
                && self.matches(request, &repo, &row).await?
            {
                ids.push(row.api_id);
            }
        }
        let total = ids.len() as i64;
        let (offset, size) = window.bounds(total);
        let mut nodes = Vec::new();
        let fields = ctx.look_ahead();
        if fields.field("nodes").exists()
            || fields.field("edges").exists()
            || fields.field("pageInfo").exists()
        {
            for id in ids.into_iter().skip(offset as usize).take(size as usize) {
                if let Some(node) = mr_list::by_id(ctx, MergeRequestId(id)).await? {
                    nodes.push(node);
                }
            }
        }
        Ok(MergeRequestConnection::page(total, offset, nodes))
    }
}

#[test]
fn historical_vote_cannot_approve_a_live_review() {
    let mut row = Candidate {
        project_id: Uuid::nil(),
        id: Uuid::nil(),
        api_id: 1,
        source_branch: "topic".into(),
        target_branch: "main".into(),
        reviewer: Some("reviewer".into()),
        approved_sha: Some("old".into()),
        unapproved_sha: None,
        imported: false,
        imported_approval: true,
    };
    assert!(matches!(row.review_state(Some("new")), Review::Unreviewed));
    assert!(matches!(row.review_state(Some("old")), Review::Approved));
    row.imported = true;
    assert!(matches!(row.review_state(None), Review::Approved));
}
