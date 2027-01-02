use super::issues;
use crate::App;
use serde_json::Value;

#[derive(sqlx::FromRow)]
pub(super) struct Visible {
    #[sqlx(flatten)]
    issue: issues::Issue,
    project_path: String,
    api_id: i64,
    editable: bool,
    metadata: bool,
    deletable: bool,
    pub(super) linkable: bool,
}
impl Visible {
    pub(super) fn group_json(&self, app: &App, group_path: &str) -> Value {
        let mut body = self.json(app);
        let prefix = match self.project_path.rsplit_once('/') {
            Some((namespace, slug)) if namespace == group_path => slug,
            _ => self.project_path.as_str(),
        };
        body["references"]["relative"] = Value::String(format!("{prefix}#{}", self.issue.iid));
        body["_links"] = self.issue.links(app, self.api_id);
        body
    }

    pub(super) fn json(&self, app: &App) -> Value {
        self.issue.json_at(
            app,
            &self.project_path,
            self.api_id,
            self.editable,
            self.metadata,
            self.deletable,
        )
    }
}

pub(super) const FIELDS: &str = "i.*, p.owner || '/' || p.name AS project_path, p.api_id,
    (greatest(p.direct_level,p.group_level,0)>=30 OR
        (greatest(p.direct_level,p.group_level,0)>0 AND i.author=$1)) AS editable,
    greatest(p.direct_level,p.group_level,0)>=30 AS metadata,
    (greatest(p.direct_level,p.group_level,0)>=50 OR (i.author=$1 AND greatest(p.direct_level,p.group_level,0)>0)) AS deletable,
    (greatest(p.direct_level,p.group_level,0)>=20 AND NOT project.archived AND project.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(project.namespace_id)) AS linkable";
pub(super) const VISIBLE: &str = "JOIN forge_visible_projects($1) p ON p.id=raw.project_id
    JOIN forge_projects project ON project.id=p.id
    JOIN LATERAL forge_readable_issues($1,p.id) i ON i.id=raw.id";
