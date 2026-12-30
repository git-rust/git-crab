use super::{bad_request, labels, members};
use crate::access::WebResult;
use serde::Deserialize;
use sqlx::PgConnection;
use uuid::Uuid;

#[derive(Clone, Copy)]
pub(crate) enum Kind {
    Issue,
    Review,
}
impl Kind {
    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Issue => "Issue",
            Self::Review => "MergeRequest",
        }
    }
    pub(crate) fn note_limit(self) -> usize {
        match self {
            Self::Issue => 16384,
            Self::Review => 4096,
        }
    }
    // Only these two constants can become table and column prefixes in SQL.
    pub(crate) fn prefix(self) -> &'static str {
        match self {
            Self::Issue => "issue",
            Self::Review => "review",
        }
    }
}

#[derive(Default, Deserialize)]
pub(crate) struct ReviewMetadata {
    #[serde(flatten)]
    labels: labels::Changes,
    #[serde(skip)]
    pub(super) label_ids: Option<labels::ReviewLabels>,
    #[serde(flatten)]
    pub(super) assignment: members::Assignment,
    reviewer_ids: Option<super::reviewers::ReviewerIds>,
}
impl ReviewMetadata {
    pub(crate) fn for_push(add: Vec<String>, remove: Vec<String>, assignee: Option<i64>) -> Self {
        Self {
            labels: labels::Changes::for_push(add, remove),
            label_ids: None,
            assignment: members::Assignment::single(assignee),
            reviewer_ids: None,
        }
    }

    pub(crate) fn requested(&self) -> bool {
        self.label_ids.is_some()
            || self.labels.requested()
            || self.assignment.requested()
            || self.reviewer_ids.is_some()
    }

    pub(crate) async fn lock_labels(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
    ) -> WebResult<()> {
        if self.label_ids.is_some() || self.labels.requested() {
            labels::lock(conn, project).await?;
        }
        Ok(())
    }

    pub(crate) async fn apply(
        &self,
        conn: &mut PgConnection,
        project: Uuid,
        iid: i64,
        actor: &str,
    ) -> WebResult<()> {
        if let Some(reviewers) = &self.reviewer_ids {
            reviewers.apply(conn, project, iid, actor).await?;
        }
        if let Some(ids) = &self.label_ids {
            ids.apply(conn, project, iid).await?;
        } else {
            self.labels.apply(conn, project, Kind::Review, iid).await?;
        }
        self.assignment
            .apply(conn, project, Kind::Review, iid, actor)
            .await?;
        Ok(())
    }
}

#[derive(Default, Deserialize)]
pub(super) struct Filter {
    labels: Option<String>,
    pub(super) assignee_id: Option<String>,
    pub(super) assignee_username: Option<String>,
}
impl Filter {
    pub(super) fn labels(&self) -> (Option<bool>, Vec<&str>) {
        let requested = self.labels.as_deref().unwrap_or("").trim();
        match requested.to_ascii_lowercase().as_str() {
            "any" => (Some(true), vec![]),
            "none" => (Some(false), vec![]),
            "" => (None, vec![]),
            _ => (None, requested.split(',').map(str::trim).collect()),
        }
    }

    pub(super) fn assignee(&self) -> WebResult<(Option<bool>, Option<i64>)> {
        if self.assignee_id.is_some() && self.assignee_username.is_some() {
            return Err(bad_request("Supply assignee_id or assignee_username"));
        }
        account_id_filter(self.assignee_id.as_deref(), "Invalid assignee ID")
    }
}

pub(super) fn account_id_filter(
    id: Option<&str>,
    invalid: &'static str,
) -> WebResult<(Option<bool>, Option<i64>)> {
    Ok(match id {
        None | Some("") => (None, None),
        Some(value) if value.eq_ignore_ascii_case("any") => (Some(true), None),
        Some(value) if value.eq_ignore_ascii_case("none") => (Some(false), None),
        Some(value) => (None, Some(value.parse().map_err(|_| bad_request(invalid))?)),
    })
}
