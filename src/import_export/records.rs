use crate::diff_position::{ExportedDiff, Position};
use crate::{
    access,
    import_export::read_rows,
    import_outcomes::{OTHER_PARENT, OUTSIDE_PROJECT, Object, Skips},
    v4::metadata::Kind,
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};
use uuid::Uuid;

pub(crate) async fn advance_identity_sequence(
    db: &mut PgConnection,
    sequence: &str,
    largest: i64,
) -> Result<()> {
    let (last, called): (i64, bool) =
        sqlx::query_as(&format!("SELECT last_value,is_called FROM {sequence}"))
            .fetch_one(&mut *db)
            .await?;
    let next = last
        .checked_add(i64::from(called))
        .context("ID sequence exhausted")?;
    if next <= largest {
        let restart = largest
            .checked_add(1)
            .context("source ID leaves no next ID")?;
        sqlx::query(&format!("ALTER SEQUENCE {sequence} RESTART WITH {restart}"))
            .execute(db)
            .await?;
    }
    Ok(())
}

#[derive(Deserialize)]
pub(crate) struct Related {
    id: Option<i64>,
    project_id: Option<i64>,
    group_id: Option<i64>,
    #[serde(rename = "type")]
    kind: Option<String>,
}
#[derive(Deserialize)]
pub(crate) struct LabelLink {
    target_id: Option<i64>,
    target_type: Option<String>,
    label_id: Option<i64>,
    label: Option<Related>,
}
#[derive(Deserialize)]
struct NoteScope {
    project_id: Option<i64>,
    noteable_type: String,
    noteable_id: Option<i64>,
    confidential: Option<bool>,
    internal: Option<bool>,
    system: bool,
    #[serde(rename = "type")]
    kind: Option<String>,
}
#[derive(Deserialize)]
struct ExportedNote {
    id: i64,
    note: String,
    author_id: i64,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

#[derive(Serialize)]
pub(crate) struct Note {
    #[serde(skip)]
    pub thread: Option<SourceThread>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub individual_discussion_id: Option<String>,
    #[serde(skip)]
    pub internal: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub diff: Option<ExportedDiff>,
    pub body: String,
    pub author: Actor,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}
#[derive(Serialize)]
pub(crate) struct Actor {
    id: i64,
    pub username: String,
}

pub(crate) fn users(path: &Path) -> Result<BTreeMap<i64, String>> {
    let mut users = BTreeMap::new();
    read_rows(path, |line, _| {
        let text = std::str::from_utf8(line)?.trim_end_matches(['\r', '\n']);
        let (source, user) = text
            .split_once('\t')
            .context("expected source user ID, tab and local username")?;
        let id: i64 = source.parse()?;
        ensure!(
            id > 0 && access::valid_name(user),
            "invalid identity mapping"
        );
        ensure!(
            users.insert(id, user.to_owned()).is_none(),
            "duplicate source user {id}"
        );
        Ok(())
    })?;
    Ok(users)
}

pub(crate) fn actor(users: &BTreeMap<i64, String>, id: i64) -> Result<Actor> {
    let username = users
        .get(&id)
        .with_context(|| format!("no local username mapped for source user {id}"))?;
    Ok(Actor {
        id,
        username: username.clone(),
    })
}

/// Names a link from an issue or merge request to a label or milestone.
#[derive(Clone, Copy)]
pub(crate) struct Link {
    pub parent: Kind,
    pub parent_id: i64,
    pub relation: &'static str,
}

impl Link {
    pub fn object(self) -> Object {
        match self.parent {
            Kind::Issue => Object::IssueLinks,
            Kind::Review => Object::MergeRequestLinks,
        }
    }

    pub fn source_id(self, target: Option<i64>) -> String {
        let target = target.map_or_else(|| "unknown".to_owned(), |id| id.to_string());
        format!("{}:{}:{target}", self.parent_id, self.relation)
    }
}

pub(crate) fn relation(
    project: i64,
    flat: Option<i64>,
    nested: Option<Related>,
    link: Link,
    skips: &mut Skips,
) -> Result<Option<i64>> {
    let Some(nested) = nested else {
        ensure!(flat.is_none_or(|id| id > 0), "invalid relation ID");
        return Ok(flat);
    };
    if nested.group_id.is_some()
        || nested.project_id.is_some_and(|id| id != project)
        || nested.kind.as_deref() == Some("GroupLabel")
    {
        let source_id = link.source_id(nested.id.or(flat));
        skips.skip(link.object(), Some(source_id), OUTSIDE_PROJECT);
        return Ok(None);
    }
    ensure!(
        flat.zip(nested.id).is_none_or(|(a, b)| a == b),
        "inconsistent nested project relation ID"
    );
    let id = nested
        .id
        .or(flat)
        .filter(|v| *v > 0)
        .context("missing project relation ID")?;
    Ok(Some(id))
}

pub(crate) fn valid_text(value: &str, max: usize, required: bool) -> Result<()> {
    ensure!(
        value.len() <= max && !value.contains('\0') && (!required || !value.trim().is_empty()),
        "invalid title, description or note text"
    );
    Ok(())
}

pub(crate) fn labels(
    links: Vec<LabelLink>,
    project: i64,
    parent: i64,
    kind: Kind,
    skips: &mut Skips,
) -> Result<BTreeSet<i64>> {
    let name = Link {
        parent: kind,
        parent_id: parent,
        relation: "label",
    };
    let mut labels = BTreeSet::new();
    for link in links {
        if link.target_id.is_some_and(|v| v != parent)
            || link
                .target_type
                .as_deref()
                .is_some_and(|v| v != kind.name())
        {
            let source_id = name.source_id(link.label_id);
            skips.skip(name.object(), Some(source_id), OTHER_PARENT);
            continue;
        }
        if let Some(id) = relation(project, link.label_id, link.label, name, skips)? {
            labels.insert(id);
        }
    }
    Ok(labels)
}
#[derive(Serialize)]
pub(crate) struct SourceThread {
    pub id: String,
    pub resolved_at: Option<DateTime<Utc>>,
    pub resolved_by: Option<Actor>,
}
fn discussion_id(raw: &Value) -> Result<String> {
    let id = raw["discussion_id"]
        .as_str()
        .context("missing source discussion ID")?;
    ensure!(
        id.len() == 40 && id.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid source discussion ID"
    );
    Ok(id.to_ascii_lowercase())
}

fn source_thread(raw: &Value, users: &BTreeMap<i64, String>) -> Result<SourceThread> {
    let id = discussion_id(raw)?;
    let resolved_at: Option<DateTime<Utc>> = serde_json::from_value(raw["resolved_at"].clone())?;
    let resolver: Option<i64> = serde_json::from_value(raw["resolved_by_id"].clone())?;
    ensure!(
        resolved_at.is_some() || resolver.is_none(),
        "invalid source discussion resolution"
    );
    Ok(SourceThread {
        id,
        resolved_at,
        resolved_by: resolver.map(|id| actor(users, id)).transpose()?,
    })
}

pub(crate) fn notes(
    input: Vec<Value>,
    users: &BTreeMap<i64, String>,
    project: i64,
    parent: i64,
    kind: Kind,
    note_ids: &mut BTreeSet<i64>,
    skips: &mut Skips,
) -> Result<BTreeMap<i64, Note>> {
    let mut notes = BTreeMap::new();
    for raw in input {
        let scope: NoteScope = serde_json::from_value(raw.clone())?;
        let internal = scope.confidential == Some(true) || scope.internal == Some(true);
        let object = match kind {
            Kind::Issue => Object::IssueNotes,
            Kind::Review => Object::MergeRequestNotes,
        };
        let source_id = raw["id"].as_i64().map(|id| id.to_string());
        if scope.project_id.is_some_and(|id| id != project) {
            skips.skip(object, source_id, OUTSIDE_PROJECT);
            continue;
        }
        if scope.noteable_type != kind.name() || scope.noteable_id.is_some_and(|id| id != parent) {
            skips.skip(object, source_id, OTHER_PARENT);
            continue;
        }
        if scope.system {
            skips.unsupported(object, source_id, "system_note");
            continue;
        }
        if internal && !matches!(kind, Kind::Issue) {
            skips.unsupported(object, source_id, "internal_merge_request_note");
            continue;
        }
        if scope.kind.as_deref().is_some_and(|note| {
            !matches!(note, "Note" | "DiscussionNote")
                && !(note == "DiffNote" && matches!(kind, Kind::Review))
        }) {
            skips.unsupported(object, source_id, "unsupported_note_type");
            continue;
        }
        let diff = if scope.kind.as_deref() == Some("DiffNote") {
            let Some(value) = raw.get("position").filter(|v| {
                matches!(v["position_type"].as_str(), Some("text" | "file"))
                    && v["line_range"].is_null()
                    && raw["original_position"]["line_range"].is_null()
            }) else {
                skips.unsupported(object, source_id, "unsupported_diff_position");
                continue;
            };
            let position: Position = serde_json::from_value(value.clone())?;
            position.validate()?;
            let original: Option<Position> =
                serde_json::from_value(raw["original_position"].clone())?;
            if let Some(p) = &original {
                ensure!(
                    p.position_type == position.position_type,
                    "original and current diff position types differ"
                );
                p.validate()?;
            }
            let thread = source_thread(&raw, users)?;
            Some(ExportedDiff {
                discussion_id: thread.id,
                position,
                original_position: original,
                resolved_at: thread.resolved_at,
                resolved_by: thread.resolved_by,
            })
        } else {
            None
        };
        let thread =
            if scope.kind.as_deref() == Some("DiscussionNote") && !raw["discussion_id"].is_null() {
                Some(source_thread(&raw, users)?)
            } else {
                None
            };
        let individual_discussion_id =
            if diff.is_none() && thread.is_none() && !raw["discussion_id"].is_null() {
                Some(discussion_id(&raw)?)
            } else {
                None
            };
        let note: ExportedNote = serde_json::from_value(raw)?;
        ensure!(
            note.id > 0 && note_ids.insert(note.id),
            "invalid or duplicate source note ID"
        );
        valid_text(&note.note, kind.note_limit(), true)?;
        notes.insert(
            note.id,
            Note {
                diff,
                thread,
                individual_discussion_id,
                internal,
                body: note.note,
                author: actor(users, note.author_id)?,
                created_at: note.created_at,
                updated_at: note.updated_at,
            },
        );
    }
    Ok(notes)
}
pub(crate) async fn milestone(
    db: &mut PgConnection,
    project: Uuid,
    source: i64,
    id: Option<i64>,
) -> Result<Option<i64>> {
    let Some(id) = id else {
        return Ok(None);
    };
    sqlx::query_scalar::<_,i64>("SELECT m.id FROM gitlab_milestone_imports x JOIN project_milestones m ON m.id=x.milestone_id
        WHERE x.target_project=$1 AND x.source_project=$2 AND x.source_milestone=$3 AND m.project_id=$1 FOR KEY SHARE OF m")
        .bind(project).bind(source).bind(id).fetch_optional(db).await?
        .with_context(||format!("source milestone {id} has no live mapping; import the project milestones first")).map(Some)
}

pub(crate) async fn apply_metadata(
    db: &mut PgConnection,
    project: Uuid,
    source: i64,
    iid: i64,
    kind: Kind,
    labels: BTreeSet<i64>,
    assignee: Option<Actor>,
) -> Result<()> {
    let prefix = kind.prefix();
    for label in labels {
        let inserted=sqlx::query(&format!("INSERT INTO {prefix}_labels(project_id,{prefix}_iid,label_id)
                SELECT $1,$2,l.id FROM gitlab_label_imports x JOIN project_labels l ON l.id=x.label_id
                WHERE x.target_project=$1 AND x.source_project=$3 AND x.source_label=$4 AND l.project_id=$1"))
                .bind(project).bind(iid).bind(source).bind(label).execute(&mut *db).await?;
        ensure!(
            inserted.rows_affected() == 1,
            "source label {label} has no live mapping; import the project labels first"
        );
    }
    if let Some(actor) = assignee {
        sqlx::query("SELECT username FROM accounts WHERE username=$1 FOR NO KEY UPDATE")
            .bind(&actor.username)
            .execute(&mut *db)
            .await?;
        let inserted=sqlx::query(&format!("INSERT INTO {prefix}_assignees(project_id,{prefix}_iid,member_name,owner_name)
                SELECT id,$2,CASE WHEN role<>'owner' THEN actor END,CASE WHEN role='owner' THEN actor END
                FROM project_access WHERE id=$1 AND actor=$3"))
                .bind(project).bind(iid).bind(actor.username).execute(&mut *db).await?;
        ensure!(
            inserted.rows_affected() == 1,
            "mapped assignee is not a target project member"
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn diff_notes_never_reduce_a_line_range_to_one_line() {
        let users = BTreeMap::from([(2, "reviewer".to_owned())]);
        let position = json!({
            "base_sha": "a".repeat(40), "start_sha": "a".repeat(40), "head_sha": "b".repeat(40),
            "position_type": "text", "old_path": "review.txt", "new_path": "review.txt",
            "new_line": 2, "line_range": null
        });
        let note = json!({
            "id": 91, "noteable_type": "MergeRequest", "noteable_id": 61, "project_id": 8,
            "type": "DiffNote", "discussion_id": "d".repeat(40), "author_id": 2, "system": false,
            "note": "Check this", "created_at": "2026-01-02T03:04:05Z", "updated_at": "2026-01-02T03:04:05Z",
            "position": position, "original_position": position
        });
        let mut skips = Skips::default();
        let mut input = vec![note.clone()];
        for (id, key) in [(92, "position"), (93, "original_position")] {
            let mut ranged = note.clone();
            ranged["id"] = json!(id);
            ranged[key]["line_range"] = json!({
                "start": {"type": "new", "new_line": 1}, "end": {"type": "new", "new_line": 2}
            });
            input.push(ranged);
        }
        let parsed = notes(
            input,
            &users,
            8,
            61,
            Kind::Review,
            &mut BTreeSet::new(),
            &mut skips,
        )
        .unwrap();
        assert_eq!(parsed.into_keys().collect::<Vec<_>>(), [91]);
        assert_eq!(
            skips.count_reason(Object::MergeRequestNotes, "unsupported_diff_position"),
            2
        );
    }
}
