//! Direct access on the target, compared with the approved snapshot.

use super::{
    Finding, Source,
    steps::{self, Stage, Step, Subject},
};
use crate::import_members::{Batch, Budget, Grant};
use anyhow::{Result, ensure};
use chrono::NaiveDate;
use sqlx::PgPool;
use std::collections::BTreeMap;

/// Group memberships that cannot produce a grant if `excluded` users receive no access.
pub(super) fn source_findings(
    source: &Source,
    excluded: impl Fn(i64) -> bool,
) -> Result<Vec<Finding>> {
    let mut findings = Vec::new();
    for (id, root) in source.groups() {
        let file = format!("groups/{root}/{id}/members.ndjson");
        if !source.has(&file) {
            continue;
        }
        let path = source.file(&file)?.path;
        let batch = Batch::read(&path, id, true, &BTreeMap::new(), &mut Budget::default())?;
        for (member, user) in batch.skipped() {
            if user.is_none_or(&excluded) {
                findings.push(Finding::group_member(id, member, user));
            }
        }
    }
    Ok(findings)
}

/// Importers write a grant and its receipt in one transaction, so both must match at any time.
/// Projects shared with a group count as grants, because no importer creates a share.
const LIVE_DIFFERENCES: &str = "
    WITH target_projects AS (
        SELECT p.id,p.api_id,'project '||p.api_id AS place,n.personal_owner
        FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.api_id=ANY($1)
    ), target_groups AS (
        SELECT g.namespace_id AS id,'group '||g.source_group AS place,
               g.namespace_id=g.root_namespace_id AS root
        FROM gitlab_group_nodes g WHERE g.source_group=ANY($2)
    ), expected AS (
        SELECT t.place,x.username AS holder,x.access_level AS level,x.expires_at,x.source_created_at
        FROM gitlab_member_imports x JOIN target_projects t ON t.id=x.project_id
        WHERE t.personal_owner IS DISTINCT FROM x.username
        UNION ALL
        SELECT t.place,x.username,x.access_level,x.expires_at,x.group_source_created_at
        FROM gitlab_member_imports x JOIN target_groups t ON t.id=x.namespace_id
        WHERE NOT (t.root AND x.username IS NOT DISTINCT FROM $3)
        UNION ALL
        SELECT t.place,$3::text,50,NULL::date,NULL::timestamptz FROM target_groups t WHERE t.root
    ), live AS (
        SELECT t.place,m.username AS holder,forge_project_member_level(m.role) AS level,m.expires_at,m.created_at
        FROM members m JOIN target_projects t ON t.id=m.project_id
        UNION ALL
        SELECT t.place,m.username,m.access_level,m.expires_at,m.created_at
        FROM group_members m JOIN target_groups t ON t.id=m.namespace_id
        UNION ALL
        SELECT t.place,'group '||n.full_path,l.group_access,l.expires_at,NULL::timestamptz
        FROM project_group_links l JOIN target_projects t ON t.api_id=l.project_id
        JOIN namespaces n ON n.id=l.group_id
    )
    SELECT holder||' in '||place
    FROM (SELECT * FROM expected WHERE forge_membership_active(expires_at)) e
    FULL JOIN (SELECT * FROM live WHERE forge_membership_active(expires_at)) l USING (place,holder)
    WHERE (e.level,e.expires_at) IS DISTINCT FROM (l.level,l.expires_at)
       OR (e.source_created_at IS NOT NULL AND e.source_created_at IS DISTINCT FROM l.created_at)
    ORDER BY place,holder";

const RECEIPTS: &str = "
    SELECT 'project '||p.api_id AS place,x.source_container,x.source_member,x.source_user,
           x.username,x.access_level,x.expires_at,x.source_created_at
    FROM gitlab_member_imports x JOIN forge_projects p ON p.id=x.project_id WHERE p.api_id=ANY($1)
    UNION ALL
    SELECT 'group '||g.source_group,x.source_container,x.source_member,x.source_user,
           x.username,x.access_level,x.expires_at,x.group_source_created_at
    FROM gitlab_member_imports x JOIN gitlab_group_nodes g USING (namespace_id)
    WHERE g.source_group=ANY($2)
    ORDER BY place,source_member";

#[derive(sqlx::FromRow)]
struct Receipt {
    place: String,
    source_container: i64,
    source_member: i64,
    #[sqlx(flatten)]
    grant: Grant,
}

/// A project or group together with the memberships that its approved export contains.
struct Approved {
    source: i64,
    /// The step that imports the memberships.
    step: Step,
    grants: BTreeMap<i64, Grant>,
    skipped: Vec<Finding>,
}

pub(super) struct Check<'a> {
    pub db: &'a PgPool,
    pub source: &'a Source,
    pub users: &'a BTreeMap<i64, String>,
    pub group_owner: Option<&'a str>,
}

impl Check<'_> {
    /// Refuse access that the approved snapshot does not explain, and access that is missing.
    /// `done` tells whether a step finished. Until then its receipts may be absent.
    pub async fn run(&self, done: impl Fn(Step) -> bool) -> Result<Vec<Finding>> {
        let projects: Vec<_> = self.source.projects.keys().copied().collect();
        let groups: Vec<_> = self.source.namespaces.keys().copied().collect();
        let receipts: Vec<Receipt> = sqlx::query_as(RECEIPTS)
            .bind(&projects)
            .bind(&groups)
            .fetch_all(self.db)
            .await?;
        let today: NaiveDate =
            sqlx::query_scalar("SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date")
                .fetch_one(self.db)
                .await?;
        let mut approved = self.approved()?;
        let mut unexplained = Vec::new();
        for receipt in receipts {
            let grant = approved
                .get_mut(&receipt.place)
                .filter(|place| place.source == receipt.source_container)
                .and_then(|place| place.grants.remove(&receipt.source_member));
            if grant.as_ref() != Some(&receipt.grant) {
                unexplained.push(format!("{} in {}", receipt.grant.username, receipt.place));
            }
        }
        // The importers leave out a membership that has already expired.
        let missing = approved
            .iter()
            .filter(|(_, place)| done(place.step))
            .flat_map(|(name, place)| place.grants.values().map(move |grant| (name, grant)))
            .filter(|(_, grant)| grant.expires_at.is_none_or(|day| day > today))
            .map(|(name, grant)| format!("{} in {name}", grant.username));
        unexplained.extend(missing);
        ensure_none(
            &unexplained,
            "imported memberships",
            "the approved snapshot",
        )?;

        let differences: Vec<String> = sqlx::query_scalar(LIVE_DIFFERENCES)
            .bind(projects)
            .bind(groups)
            .bind(self.group_owner)
            .fetch_all(self.db)
            .await?;
        ensure_none(&differences, "direct grants", "the import")?;
        Ok(approved
            .into_values()
            .filter(|place| done(place.step))
            .flat_map(|place| place.skipped)
            .collect())
    }

    fn approved(&self) -> Result<BTreeMap<String, Approved>> {
        let projects = self.source.projects.keys().map(|&id| {
            let step = Step {
                subject: Subject::Project(id),
                stage: Stage::ProjectMembers,
            };
            let file = steps::relation(id, step.stage);
            Ok((format!("project {id}"), self.read(id, step, &file)?))
        });
        let groups = self.source.groups().map(|(id, root)| {
            let step = Step {
                subject: Subject::Group(root),
                stage: Stage::Groups,
            };
            let file = format!("groups/{root}/{id}/members.ndjson");
            Ok((format!("group {id}"), self.read(id, step, &file)?))
        });
        projects.chain(groups).collect()
    }

    /// A project or group without an export has no approved memberships.
    fn read(&self, source: i64, step: Step, file: &str) -> Result<Approved> {
        let mut skipped = Vec::new();
        let grants = if self.source.has(file) {
            let path = self.source.file(file)?.path;
            let group = matches!(step.subject, Subject::Group(_));
            let batch = Batch::read(&path, source, group, self.users, &mut Budget::default())?;
            // The project audit already reconciles skips against its manifest.
            if group {
                for (member, user) in batch.skipped() {
                    skipped.push(Finding::group_member(source, member, user));
                }
            }
            batch.grants()
        } else {
            BTreeMap::new()
        };
        Ok(Approved {
            source,
            step,
            grants,
            skipped,
        })
    }
}

fn ensure_none(differences: &[String], what: &str, reference: &str) -> Result<()> {
    ensure!(
        differences.is_empty(),
        "{} {what} differ from {reference}, first {}; restore them or start again on a clean target",
        differences.len(),
        differences[..differences.len().min(5)].join(", ")
    );
    Ok(())
}
