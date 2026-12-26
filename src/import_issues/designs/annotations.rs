//! CE 19.6.2 project/import_export.yml nests DiffNotes only under
//! issues.designs, not under the duplicate design in each version action.
//! DiffDiscussion#reply_attributes repeats both positions on every reply.
use super::{
    BTreeMap, BTreeSet, DateTime, Deserialize, PgConnection, Result, Serialize, Utc, Uuid, Version,
    records,
};
use anyhow::{Context, ensure};
use serde_json::Value;

#[derive(Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Position {
    position_type: String,
    old_path: Option<String>,
    new_path: String,
    head_sha: String,
    start_sha: String,
    base_sha: String,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
}

impl Position {
    fn validate(&self, path: &str) -> Result<()> {
        ensure!(
            self.position_type == "image"
                && self.new_path == path
                && self.old_path.as_deref().is_none_or(|old| old == path)
                && self.start_sha == self.base_sha
                && self.width > 0
                && self.height > 0
                && (0..=self.width).contains(&self.x)
                && (0..=self.height).contains(&self.y),
            "invalid design annotation path or coordinates"
        );
        Ok(())
    }
}

#[derive(Deserialize)]
struct Exported {
    id: Option<i64>,
    project_id: i64,
    noteable_type: String,
    #[serde(rename = "type")]
    kind: String,
    system: bool,
    confidential: Option<bool>,
    internal: Option<bool>,
    resolved_by_push: Option<bool>,
    discussion_id: String,
    position: Position,
    original_position: Position,
    author_id: i64,
    note: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    updated_by_id: Option<i64>,
    last_edited_at: Option<DateTime<Utc>>,
    resolved_by_id: Option<i64>,
    resolved_at: Option<DateTime<Utc>>,
}

#[derive(Serialize)]
struct Comment {
    id: Option<i64>,
    author: records::Actor,
    body: String,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    editor: Option<records::Actor>,
    last_edited_at: Option<DateTime<Utc>>,
}

#[derive(Serialize)]
pub(super) struct Thread {
    design: i64,
    position: Position,
    original: Position,
    resolved_at: Option<DateTime<Utc>>,
    resolver_id: Option<i64>,
    resolver: Option<String>,
    notes: Vec<Comment>,
}

impl Thread {
    pub(super) fn collect(
        design: &mut super::Design,
        iid: i64,
        users: &BTreeMap<i64, String>,
        ids: &mut BTreeSet<i64>,
        threads: &mut BTreeMap<String, Self>,
    ) -> Result<()> {
        ensure!(design.notes.len() <= 5000, "too many design notes");
        let path = format!("designs/issue-{iid}/{}", design.filename);
        for raw in std::mem::take(&mut design.notes) {
            ensure!(
                [
                    "noteable_id",
                    "line_code",
                    "commit_id",
                    "st_diff",
                    "change_position"
                ]
                .iter()
                .all(|key| raw[*key].is_null())
                    && (raw["events"].is_null()
                        || raw["events"].as_array().is_some_and(Vec::is_empty)),
                "unsupported design note history or parent"
            );
            let note: Exported = serde_json::from_value(raw)?;
            ensure!(
                note.id.is_none_or(|id| id > 0 && ids.insert(id)),
                "invalid or duplicate design note ID"
            );
            ensure!(
                note.project_id == design.project_id
                    && note.noteable_type == "DesignManagement::Design"
                    && note.kind == "DiffNote"
                    && !note.system
                    && note.confidential != Some(true)
                    && note.internal != Some(true)
                    && note.resolved_by_push != Some(true),
                "unsupported design note scope or visibility"
            );
            ensure!(
                note.discussion_id.len() == 40
                    && note
                        .discussion_id
                        .bytes()
                        .all(|v| v.is_ascii_hexdigit() && !v.is_ascii_uppercase()),
                "invalid design discussion identifier"
            );
            ensure!(
                note.created_at <= note.updated_at
                    && note.updated_by_id.is_some() == note.last_edited_at.is_some()
                    && note
                        .last_edited_at
                        .is_none_or(|at| (note.created_at..=note.updated_at).contains(&at))
                    && note.resolved_at.is_some() == note.resolved_by_id.is_some(),
                "invalid design note edit or resolution"
            );
            records::valid_text(&note.note, 16384, true)?;
            note.position.validate(&path)?;
            note.original_position.validate(&path)?;
            ensure!(
                note.position.base_sha == note.original_position.base_sha
                    && note.position.head_sha == note.original_position.head_sha
                    && note.position.old_path == note.original_position.old_path,
                "design annotation changed its revision or path"
            );
            let comment = Comment {
                id: note.id,
                body: note.note,
                author: records::actor(users, note.author_id)?,
                created_at: note.created_at,
                updated_at: note.updated_at,
                editor: note
                    .updated_by_id
                    .map(|id| records::actor(users, id))
                    .transpose()?,
                last_edited_at: note.last_edited_at,
            };
            if let Some(thread) = threads.get_mut(&note.discussion_id) {
                ensure!(
                    thread.design == design.iid
                        && thread.position == note.position
                        && thread.original == note.original_position
                        && thread.resolved_at == note.resolved_at
                        && thread.resolver_id == note.resolved_by_id,
                    "inconsistent design discussion history"
                );
                thread.notes.push(comment);
            } else {
                threads.insert(
                    note.discussion_id,
                    Self {
                        design: design.iid,
                        position: note.position,
                        original: note.original_position,
                        resolved_at: note.resolved_at,
                        resolver_id: note.resolved_by_id,
                        resolver: note
                            .resolved_by_id
                            .map(|id| records::actor(users, id).map(|a| a.username))
                            .transpose()?,
                        notes: vec![comment],
                    },
                );
            }
        }
        Ok(())
    }

    pub(super) fn verify(&mut self, versions: &[Version]) -> Result<()> {
        // Versions are already ordered by verified Git ancestry. A revision
        // can also display an unchanged design, provided it was not deleted.
        let mut visible = false;
        for version in versions {
            if let Some(action) = version
                .actions
                .iter()
                .find(|action| action.design.iid == self.design)
            {
                visible = action.event != "deletion";
            }
            if version.sha == self.position.head_sha {
                ensure!(
                    visible && version.parent == self.position.base_sha,
                    "unverified design annotation revision"
                );
                // Portable CE notes may omit IDs. A timestamp tie without
                // those IDs cannot distinguish the thread starter from a reply.
                self.notes.sort_by_key(|note| (note.created_at, note.id));
                ensure!(
                    self.notes
                        .windows(2)
                        .all(|pair| pair[0].created_at != pair[1].created_at
                            || (pair[0].id.is_some() && pair[1].id.is_some())),
                    "ambiguous design note order requires original note IDs"
                );
                return Ok(());
            }
        }
        anyhow::bail!("design annotation belongs to an unknown revision")
    }

    pub(super) async fn save(
        &self,
        db: &mut PgConnection,
        issue: i64,
        source_thread: &str,
        designs: &BTreeMap<i64, i64>,
        versions: &BTreeMap<&str, i64>,
    ) -> Result<()> {
        let version = versions
            .get(self.position.head_sha.as_str())
            .context("missing design revision")?;
        let design = designs.get(&self.design).context("missing design")?;
        let id = Uuid::new_v4();
        let p = &self.position;
        let o = &self.original;
        sqlx::query(
            "INSERT INTO issue_design_discussions(id,issue_id,design_id,version_id,
            x,y,width,height,original_x,original_y,original_width,original_height,had_old_path,
            resolved_at,resolved_by,source_thread)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)",
        )
        .bind(id)
        .bind(issue)
        .bind(design)
        .bind(version)
        .bind(p.x)
        .bind(p.y)
        .bind(p.width)
        .bind(p.height)
        .bind(o.x)
        .bind(o.y)
        .bind(o.width)
        .bind(o.height)
        .bind(p.old_path.is_some())
        .bind(self.resolved_at)
        .bind(&self.resolver)
        .bind(source_thread)
        .execute(&mut *db)
        .await?;
        for note in &self.notes {
            sqlx::query("INSERT INTO issue_design_notes(discussion_id,author,body,created_at,updated_at,editor,last_edited_at,imported)
                VALUES($1,$2,$3,$4,$5,$6,$7,true)")
                .bind(id).bind(&note.author.username).bind(&note.body)
                .bind(note.created_at).bind(note.updated_at)
                .bind(note.editor.as_ref().map(|a|&a.username)).bind(note.last_edited_at)
                .execute(&mut *db).await?;
        }
        Ok(())
    }
}

#[test]
fn portable_design_notes_without_ids_need_unambiguous_history() {
    use serde_json::json;

    let first = "2026-03-01T10:00:00Z";
    let last = "2026-03-01T10:01:00Z";
    let parent = "0".repeat(40);
    let path = "designs/issue-5/image.png";
    let position = json!({"position_type":"image","new_path":path,"old_path":null,
        "head_sha":"c".repeat(40),"base_sha":parent,"start_sha":parent,
        "x":12,"y":1,"width":100,"height":120});
    let note = json!({"project_id":2,"noteable_type":"DesignManagement::Design",
        "type":"DiffNote","author_id":1,"author":{"name":"Not a mapping"},
        "system":false,"discussion_id":"e".repeat(40),"position":position,
        "original_position":position,"created_at":first,"updated_at":last,"note":"First"});
    let read = |reply: Value, event: &str| -> Result<Thread> {
        let mut design: super::Design =
            serde_json::from_value(json!({"iid":8,"project_id":2,"filename":"image.png"}))?;
        let mut version: Version =
            serde_json::from_value(json!({"sha":"c".repeat(40),"created_at":first,
            "author_id":1,"actions":[{"event":event,"design":design}]}))?;
        version.parent = parent.clone();
        design.notes = vec![reply, note.clone()];
        let mut threads = BTreeMap::new();
        let users = BTreeMap::from([(1, "mapped".to_string())]);
        Thread::collect(&mut design, 5, &users, &mut BTreeSet::new(), &mut threads)?;
        let mut thread = threads.pop_first().unwrap().1;
        thread.verify(&[version])?;
        Ok(thread)
    };
    let mut reply = note.clone();
    reply["note"] = json!("Reply");
    assert!(read(reply.clone(), "creation").is_err());
    reply["created_at"] = json!(last);
    let thread = read(reply.clone(), "creation").unwrap();
    assert_eq!(thread.notes[0].body, "First");
    assert_eq!(thread.notes[0].author.username, "mapped");
    assert_eq!(thread.notes[1].body, "Reply");
    assert!(read(reply.clone(), "deletion").is_err());
    reply["position"]["x"] = json!(17);
    assert!(read(reply.clone(), "creation").is_err());
    reply["position"]["x"] = json!(12.1);
    assert!(read(reply, "creation").is_err());
}
