use super::designs;
use crate::{
    import_export::{
        read_rows,
        records::{
            self, Actor, LabelLink, Link, Note, Related, actor, relation, users, valid_text,
        },
    },
    import_outcomes::{OUTSIDE_PROJECT, Object, Skips},
    v4::metadata::Kind,
};
use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, NaiveDate, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

pub(super) struct Batch {
    pub rows: BTreeMap<i64, Issue>,
    pub high_iid: Option<i64>,
    pub restricted_iids: Vec<i64>,
    pub skips: Skips,
}

#[derive(Deserialize)]
struct Scope {
    id: Option<i64>,
    project_id: Option<i64>,
}
#[derive(Deserialize)]
struct Visibility {
    iid: i64,
    confidential: bool,
    discussion_locked: Option<bool>,
    issue_type: Option<String>,
    work_item_type: Option<WorkItemType>,
    service_desk_reply_to: Option<String>,
}
impl Visibility {
    /// Why this issue cannot keep its meaning or its audience in the target.
    fn restriction(&self, include_confidential: bool) -> Option<&'static str> {
        if self.confidential && !include_confidential {
            Some("confidential_issue")
        } else if self.discussion_locked == Some(true) {
            Some("locked_discussion")
        } else if self.service_desk_reply_to.is_some() {
            Some("service_desk_issue")
        } else if self
            .work_item_type
            .as_ref()
            .is_some_and(|kind| kind.name != "Issue")
            || self
                .issue_type
                .as_deref()
                .is_some_and(|kind| kind != "issue")
        {
            Some("unsupported_work_item_type")
        } else {
            None
        }
    }
}
#[derive(Deserialize)]
struct WorkItemType {
    name: String,
}
#[derive(Deserialize)]
struct Exported {
    id: i64,
    iid: i64,
    imported: Option<bool>,
    imported_from: Option<Value>,
    title: String,
    description: Option<String>,
    state: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    author_id: i64,
    closed_at: Option<DateTime<Utc>>,
    closed_by_id: Option<i64>,
    start_date: Option<NaiveDate>,
    due_date: Option<NaiveDate>,
    milestone_id: Option<i64>,
    milestone: Option<Related>,
    assignee_id: Option<i64>,
    #[serde(default)]
    issue_assignees: Vec<Assignee>,
    #[serde(default)]
    label_links: Vec<LabelLink>,
    #[serde(default)]
    notes: Vec<Value>,
    #[serde(default)]
    resource_state_events: Vec<Value>,
    #[serde(default)]
    zoom_meetings: Vec<Meeting>,
    #[serde(default)]
    designs: Vec<designs::Design>,
    #[serde(default)]
    design_versions: Vec<designs::Version>,
}
#[derive(Deserialize)]
struct Assignee {
    issue_id: Option<i64>,
    user_id: i64,
}
#[derive(Deserialize)]
struct Meeting {
    project_id: i64,
    issue_id: Option<i64>,
    #[serde(deserialize_with = "meeting_status")]
    issue_status: String,
    url: String,
}

fn meeting_status<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<String, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Status {
        Name(String),
        Id(u8),
    }
    match Status::deserialize(deserializer)? {
        Status::Name(name) => Ok(name),
        Status::Id(1) => Ok("added".into()),
        Status::Id(2) => Ok("removed".into()),
        Status::Id(_) => Err(serde::de::Error::custom("unknown Zoom meeting status")),
    }
}

fn import_source(value: Option<&Value>, imported: Option<bool>) -> Result<Option<&'static str>> {
    // CE 19.6.2 Import::HasImportSource exposes integer IDs in SQL and names in REST.
    const SOURCES: &[&str] = &[
        "none",
        "gitlab_migration",
        "gitlab_project",
        "gitlab_group",
        "github",
        "bitbucket",
        "bitbucket_server",
        "fogbugz",
        "gitea",
        "git",
        "manifest",
        "custom_template",
        "jira",
        "offline_transfer",
    ];
    let source = match value {
        None => return Ok(imported.map(|flag| if flag { "gitlab_project" } else { "none" })),
        Some(Value::String(name)) => SOURCES.iter().find(|&&source| source == name),
        Some(id) => id
            .as_u64()
            .and_then(|id| SOURCES.get(usize::try_from(id).ok()?)),
    }
    .copied()
    .context("unknown CE issue import source")?;
    ensure!(
        imported.is_none_or(|flag| flag == (source != "none")),
        "conflicting CE issue import flag and source"
    );
    Ok(Some(source))
}

#[test]
fn ce_issue_import_source() {
    use serde_json::json;
    assert_eq!(import_source(None, None).unwrap(), None);
    assert_eq!(import_source(None, Some(false)).unwrap(), Some("none"));
    assert_eq!(import_source(Some(&json!(0)), None).unwrap(), Some("none"));
    for source in [json!(4), json!("github")] {
        assert_eq!(
            import_source(Some(&source), Some(true)).unwrap(),
            Some("github")
        );
    }
    assert!(import_source(Some(&json!("none")), Some(true)).is_err());
    for source in [json!(-1), json!(14), json!("unknown"), json!(true)] {
        assert!(import_source(Some(&source), None).is_err());
    }
}

#[test]
fn ce_zoom_meeting_status() {
    use serde_json::json;
    for (status, expected) in [
        (json!(1), "added"),
        (json!(2), "removed"),
        (json!("added"), "added"),
        (json!("removed"), "removed"),
    ] {
        let meeting: Meeting = serde_json::from_value(json!({
            "project_id": 5, "issue_id": 40, "issue_status": status,
            "url": "https://zoom.us/j/123456789"
        }))
        .unwrap();
        assert_eq!(meeting.issue_status, expected);
    }
    let unknown = json!({
        "project_id": 5, "issue_id": 40, "issue_status": 3,
        "url": "https://zoom.us/j/123456789"
    });
    assert!(serde_json::from_value::<Meeting>(unknown).is_err());
}

fn active_meeting(project: i64, issue: i64, meetings: Vec<Meeting>) -> Result<Option<String>> {
    let mut active = None;
    for meeting in meetings {
        ensure!(
            meeting.project_id == project && meeting.issue_id.is_none_or(|id| id == issue),
            "Zoom meeting belongs to a different project or issue"
        );
        match meeting.issue_status.as_str() {
            "removed" => continue,
            "added" => {
                ensure!(
                    crate::v4::issues::resources::zoom_url(&meeting.url)
                        == Some(meeting.url.as_str()),
                    "invalid Zoom meeting URL"
                );
                ensure!(
                    active.replace(meeting.url).is_none(),
                    "multiple active Zoom meetings"
                );
            }
            _ => bail!("unknown Zoom meeting status"),
        }
    }
    Ok(active)
}

#[derive(Serialize)]
pub(super) struct Issue {
    // Compare provenance separately so old receipt fingerprints remain valid.
    #[serde(skip)]
    pub imported_from: Option<&'static str>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub confidential: bool,
    #[serde(skip)]
    pub meeting: Option<String>,
    #[serde(skip)]
    pub designs: designs::Collection,
    pub iid: i64,
    pub title: String,
    pub description: String,
    #[serde(skip)]
    pub description_is_null: bool,
    pub closed: bool,
    pub author: Actor,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub closed_at: Option<DateTime<Utc>>,
    pub closed_by: Option<Actor>,
    // Keep the receipt fingerprint of issues without a start date.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub start_date: Option<NaiveDate>,
    pub due_date: Option<NaiveDate>,
    pub milestone: Option<i64>,
    pub labels: BTreeSet<i64>,
    pub assignee: Option<Actor>,
    pub notes: BTreeMap<i64, Note>,
    #[serde(skip)]
    pub internal_notes: BTreeMap<i64, Note>,
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    pub state_events: BTreeMap<i64, StateEvent>,
}

#[derive(Deserialize)]
struct ExportedStateEvent {
    source_commit: Option<String>,
    id: i64,
    issue_id: i64,
    user_id: i64,
    state: String,
    created_at: DateTime<Utc>,
}

#[derive(Serialize)]
pub(super) struct StateEvent {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_commit: Option<String>,
    pub author: Actor,
    pub state: String,
    pub created_at: DateTime<Utc>,
}

fn state_events(
    input: Vec<Value>,
    users: &BTreeMap<i64, String>,
    issue_id: i64,
    ids: &mut BTreeSet<i64>,
    skips: &mut Skips,
) -> Result<BTreeMap<i64, StateEvent>> {
    let mut events = BTreeMap::new();
    for raw in input {
        // The CE project export omits the event ID, issue ID and source MR ID.
        // Only a record enriched from the same source snapshot can attest to all three.
        if raw.get("id").is_none()
            || raw.get("issue_id").is_none()
            || raw.get("source_commit").is_none()
            || raw.get("source_merge_request_id") != Some(&Value::Null)
            || !raw["merge_request_id"].is_null()
            || !raw["epic_id"].is_null()
            || raw["close_after_error_tracking_resolve"].as_bool() != Some(false)
            || raw["close_auto_resolve_prometheus_alert"].as_bool() != Some(false)
        {
            let source_id = raw["id"].as_i64().map(|id| id.to_string());
            skips.unsupported(Object::IssueStateEvents, source_id, "incomplete_provenance");
            continue;
        }
        if !raw["source_commit"].is_null()
            && (raw["state"] != "closed"
                || !raw["source_commit"].as_str().is_some_and(|sha| {
                    sha.len() == 40
                        && sha.bytes().all(|b| b.is_ascii_hexdigit())
                        && sha.bytes().any(|b| b != b'0')
                }))
        {
            skips.unsupported(
                Object::IssueStateEvents,
                raw["id"].as_i64().map(|id| id.to_string()),
                "ambiguous_commit_origin",
            );
            continue;
        }
        let row: ExportedStateEvent = serde_json::from_value(raw)?;
        ensure!(
            row.issue_id == issue_id,
            "state event belongs to a different issue"
        );
        ensure!(
            row.id > 0 && ids.insert(row.id),
            "invalid or duplicate source state event ID"
        );
        ensure!(
            matches!(row.state.as_str(), "closed" | "reopened"),
            "unsupported source issue state event"
        );
        events.insert(
            row.id,
            StateEvent {
                source_commit: row.source_commit.map(|sha| sha.to_ascii_lowercase()),
                author: actor(users, row.user_id)?,
                state: row.state,
                created_at: row.created_at,
            },
        );
    }
    Ok(events)
}

pub(super) fn read(
    path: &Path,
    identities: &Path,
    project: i64,
    include_confidential: bool,
) -> Result<Batch> {
    let users = users(identities)?;
    let mut batch = Batch {
        rows: BTreeMap::new(),
        high_iid: None,
        restricted_iids: Vec::new(),
        skips: Skips::default(),
    };
    let mut iids = BTreeSet::new();
    let mut note_ids = BTreeSet::new();
    let mut state_event_ids = BTreeSet::new();
    read_rows(path, |line, _| {
        let scope: Scope = serde_json::from_slice(line)?;
        let source_id = scope.id.map(|id| id.to_string());
        if scope.project_id != Some(project) {
            batch.skips.skip(Object::Issues, source_id, OUTSIDE_PROJECT);
            return Ok(());
        }
        let visibility: Visibility = serde_json::from_slice(line)?;
        ensure!(
            (1..i64::MAX).contains(&visibility.iid) && iids.insert(visibility.iid),
            "invalid or duplicate source issue IID"
        );
        if let Some(reason) = visibility.restriction(include_confidential) {
            batch.skips.unsupported(Object::Issues, source_id, reason);
            batch.restricted_iids.push(visibility.iid);
            return Ok(());
        }
        let row: Exported = serde_json::from_slice(line)?;
        ensure!(row.id > 0, "invalid source issue ID");
        let description_is_null = row.description.is_none();
        let description = row.description.unwrap_or_default();
        valid_text(&row.title, 255, true)?;
        valid_text(&description, 65536, false)?;
        let closed = match row.state.as_str() {
            "closed" => true,
            "opened" => false,
            _ => bail!("unknown issue state"),
        };
        ensure!(
            closed || (row.closed_at.is_none() && row.closed_by_id.is_none()),
            "open issue has conflicting closure metadata"
        );
        ensure!(
            row.start_date.zip(row.due_date).is_none_or(|(a, b)| a <= b),
            "issue due date precedes start date"
        );
        let mut assignee = row.assignee_id;
        for a in row.issue_assignees {
            ensure!(
                a.issue_id.is_none_or(|v| v == row.id),
                "assignee belongs to a different issue"
            );
            ensure!(
                assignee.is_none_or(|v| v == a.user_id),
                "multiple assignees are unsupported"
            );
            assignee = Some(a.user_id);
        }
        let labels = records::labels(
            row.label_links,
            project,
            row.id,
            Kind::Issue,
            &mut batch.skips,
        )?;
        let notes = records::notes(
            row.notes,
            &users,
            project,
            row.id,
            Kind::Issue,
            &mut note_ids,
            &mut batch.skips,
        )?;
        let (internal_notes, notes) = notes.into_iter().partition(|(_, note)| note.internal);
        let issue = Issue {
            imported_from: import_source(row.imported_from.as_ref(), row.imported)?,
            confidential: visibility.confidential,
            meeting: active_meeting(project, row.id, row.zoom_meetings)?,
            designs: designs::Collection::new(
                project,
                row.iid,
                row.designs,
                row.design_versions,
                &users,
                &mut note_ids,
            )?,
            iid: row.iid,
            title: row.title,
            description,
            description_is_null,
            closed,
            author: actor(&users, row.author_id)?,
            created_at: row.created_at,
            updated_at: row.updated_at,
            closed_at: row.closed_at,
            closed_by: row.closed_by_id.map(|id| actor(&users, id)).transpose()?,
            start_date: row.start_date,
            due_date: row.due_date,
            milestone: relation(
                project,
                row.milestone_id,
                row.milestone,
                Link {
                    parent: Kind::Issue,
                    parent_id: row.id,
                    relation: "milestone",
                },
                &mut batch.skips,
            )?,
            labels,
            assignee: assignee.map(|id| actor(&users, id)).transpose()?,
            notes,
            internal_notes,
            state_events: state_events(
                row.resource_state_events,
                &users,
                row.id,
                &mut state_event_ids,
                &mut batch.skips,
            )?,
        };
        ensure!(
            batch.rows.insert(row.id, issue).is_none(),
            "duplicate source issue ID"
        );
        Ok(())
    })?;
    batch.high_iid = iids.last().copied();
    Ok(batch)
}
