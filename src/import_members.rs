use crate::{
    import_accounts,
    import_export::{read_rows, records},
    import_outcomes::{self, Action, Ledger, OUTSIDE_PROJECT, Object, Receipt, UNMAPPED_USER},
};
use anyhow::{Context, Result, ensure};
use chrono::{DateTime, NaiveDate, Utc};
use serde::Deserialize;
use serde_json::Value;
use sqlx::PgConnection;
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::Path,
};
use uuid::Uuid;

pub fn mapping(path: &Path) -> Result<BTreeMap<i64, String>> {
    let users = records::users(path)?;
    ensure!(
        users.values().collect::<BTreeSet<_>>().len() == users.len(),
        "multiple source accounts map to the same local user"
    );
    Ok(users)
}

/// Filter both source restrictions and current local blocks before granting
/// access. The read-only reconciliation transaction uses its own snapshot.
pub(crate) async fn access_mapping(
    conn: &mut PgConnection,
    path: &Path,
) -> Result<BTreeMap<i64, String>> {
    filtered_mapping(conn, path, true).await
}

async fn filtered_mapping(
    conn: &mut PgConnection,
    path: &Path,
    granting: bool,
) -> Result<BTreeMap<i64, String>> {
    let mut users = mapping(path)?;
    let lock = if granting { "FOR SHARE" } else { "" };
    let accounts: Vec<(String, bool)> = sqlx::query_as(&format!(
        "SELECT a.username,a.blocked OR EXISTS(SELECT FROM gitlab_account_imports i
            WHERE i.username=a.username AND i.restricted)
         FROM accounts a WHERE a.username=ANY($1) ORDER BY a.username {lock}"
    ))
    .bind(users.values().cloned().collect::<Vec<_>>())
    .fetch_all(conn)
    .await?;
    let restricted: BTreeSet<_> = accounts
        .into_iter()
        .filter_map(|(name, denied)| denied.then_some(name))
        .collect();
    users.retain(|_, username| !restricted.contains(username));
    Ok(users)
}

#[derive(Deserialize, Default)]
struct User {
    id: Option<i64>,
    state: Option<String>,
    bot: Option<bool>,
}
#[derive(Deserialize)]
pub(crate) struct Export {
    #[serde(default)]
    forge_import_restricted: bool,
    source_type: Option<String>,
    source_id: Option<i64>,
    id: Option<i64>,
    user_id: Option<i64>,
    user: Option<User>,
    access_level: Option<i32>,
    state: Option<Value>,
    requested_at: Option<Value>,
    created_at: Option<Value>,
    expires_at: Option<Value>,
    invite_token: Option<Value>,
    invite_email: Option<Value>,
    invite_accepted_at: Option<Value>,
    ldap: Option<bool>,
    r#override: Option<bool>,
    member_role_id: Option<Value>,
}

// Preserve each supported CE level exactly. Other local roles are not
// automatically eligible for import.
fn project_role(level: i32) -> Option<&'static str> {
    match level {
        10 => Some("guest"),
        20 => Some("reader"),
        30 => Some("writer"),
        40 => Some("maintainer"),
        _ => None,
    }
}

impl Export {
    pub(crate) fn eligible(&self, allow_owner: bool) -> bool {
        !self.forge_import_restricted
            && self.user_id.is_some_and(|id| id > 0)
            && self.user.as_ref().is_none_or(|u| {
                u.id.is_none_or(|id| Some(id) == self.user_id)
                    && u.state.as_deref().is_none_or(|s| s == "active")
                    && u.bot != Some(true)
            })
            && (self.access_level.and_then(project_role).is_some()
                || (allow_owner && self.access_level == Some(50)))
            && self
                .state
                .as_ref()
                .is_none_or(|s| s.as_i64() == Some(0) || s.as_str() == Some("active"))
            && self.requested_at.is_none()
            && self.invite_token.is_none()
            && (self.invite_email.is_none() || self.invite_accepted_at.is_some())
            && self.ldap != Some(true)
            && self.r#override != Some(true)
            && self.member_role_id.is_none()
    }

    pub(crate) fn personal_owner(&self) -> Option<i64> {
        self.user_id.filter(|_| {
            self.access_level == Some(50) && self.expires_at.is_none() && self.eligible(true)
        })
    }
}
/// Parse source timestamps only for eligible mapped grants.
pub(crate) fn membership_created_at(value: Option<&Value>) -> Result<Option<DateTime<Utc>>> {
    let Some(value) = value else {
        return Ok(None);
    };
    let invalid = "expected a GitLab membership creation timestamp";
    let text = value.as_str().context(invalid)?;
    let instant = DateTime::parse_from_rfc3339(text)
        .context(invalid)?
        .with_timezone(&Utc);
    // Chrono discards digits past nanoseconds. Inspect the input before comparing receipts.
    let extra_precision = text.split_once('.').is_some_and(|(_, fraction)| {
        fraction
            .bytes()
            .take_while(u8::is_ascii_digit)
            .skip(6)
            .any(|digit| digit != b'0')
    });
    ensure!(
        instant.timestamp_subsec_nanos() < 1_000_000_000 && !extra_precision,
        "membership creation time must have PostgreSQL microsecond precision"
    );
    Ok(Some(instant))
}

enum Candidate {
    Restricted {
        /// The source user, if this grant belongs to the owner of a personal project.
        personal_owner: Option<i64>,
    },
    Unmapped(i64),
    Mapped(Grant),
}
/// A direct membership that the importers can apply.
#[derive(PartialEq, Eq, sqlx::FromRow)]
pub(crate) struct Grant {
    pub source_user: i64,
    pub username: String,
    pub access_level: i32,
    pub expires_at: Option<NaiveDate>,
    pub source_created_at: Option<DateTime<Utc>>,
}
#[derive(Default)]
pub struct Batch {
    /// Source IDs of memberships in other groups or projects, if the export has them.
    foreign: Vec<Option<i64>>,
    entries: BTreeMap<i64, Candidate>,
}
#[derive(Default)]
pub struct Budget {
    bytes: u64,
    rows: usize,
}
impl Batch {
    pub fn read(
        path: &Path,
        source: i64,
        group: bool,
        users: &BTreeMap<i64, String>,
        budget: &mut Budget,
    ) -> Result<Self> {
        let meta = fs::symlink_metadata(path)?;
        budget.bytes += meta.len();
        ensure!(
            meta.is_file() && budget.bytes <= 64 * 1024 * 1024,
            "expected regular membership files totaling at most 64 MiB"
        );
        let mut batch = Self::default();
        let kind = if group { "Namespace" } else { "Project" };
        read_rows(path, |line, _| {
            budget.rows += 1;
            ensure!(
                budget.rows <= 50_000,
                "more than 50,000 memberships in export"
            );
            let member: Export = serde_json::from_slice(line)?;
            if member.source_id != Some(source) || member.source_type.as_deref() != Some(kind) {
                batch.foreign.push(member.id);
                return Ok(());
            }
            let id = member
                .id
                .filter(|id| *id > 0)
                .context("scoped membership has no positive ID")?;
            let restricted = Candidate::Restricted {
                personal_owner: member.personal_owner(),
            };
            let candidate = if !member.eligible(group) {
                restricted
            } else if let (Some(source_user), Some(level)) = (member.user_id, member.access_level) {
                match users.get(&source_user) {
                    Some(user) => Candidate::Mapped(Grant {
                        source_user,
                        username: user.clone(),
                        access_level: level,
                        source_created_at: membership_created_at(member.created_at.as_ref())?,
                        expires_at: member
                            .expires_at
                            .map(serde_json::from_value)
                            .transpose()
                            .context(
                                "expected a GitLab membership expiration date in YYYY-MM-DD format",
                            )?,
                    }),
                    None => Candidate::Unmapped(source_user),
                }
            } else {
                restricted
            };
            ensure!(
                batch.entries.insert(id, candidate).is_none(),
                "duplicate source membership {id}"
            );
            Ok(())
        })?;
        Ok(batch)
    }

    /// Scoped memberships that cannot produce a grant. A missing user ID means
    /// the membership itself is restricted, regardless of account mapping.
    pub(crate) fn skipped(&self) -> impl Iterator<Item = (i64, Option<i64>)> {
        self.entries
            .iter()
            .filter_map(|(&id, candidate)| match candidate {
                Candidate::Restricted { .. } => Some((id, None)),
                Candidate::Unmapped(user) => Some((id, Some(*user))),
                Candidate::Mapped(_) => None,
            })
    }

    /// The memberships of mapped users by source ID.
    pub(crate) fn grants(self) -> BTreeMap<i64, Grant> {
        self.entries
            .into_iter()
            .filter_map(|(id, candidate)| match candidate {
                Candidate::Mapped(grant) => Some((id, grant)),
                Candidate::Restricted { .. } | Candidate::Unmapped(_) => None,
            })
            .collect()
    }
}
#[derive(Default)]
pub struct Report {
    imported: usize,
    previous: usize,
    local: usize,
    foreign: usize,
    restricted: usize,
    expired: usize,
    unmapped: usize,
}
impl Report {
    pub fn print(&self) {
        println!(
            "Memberships: {} imported, {} previously imported, {} existing direct roles preserved, {} foreign, {} restricted or unsupported, {} unmapped, {} expired.",
            self.imported,
            self.previous,
            self.local,
            self.foreign,
            self.restricted,
            self.unmapped,
            self.expired
        );
    }
}
pub enum Target {
    Group(i64),
    Project(Uuid),
}

pub async fn apply(
    conn: &mut PgConnection,
    target: Target,
    source: i64,
    batch: Batch,
    report: &mut Report,
) -> Result<()> {
    let (group, project) = match target {
        Target::Group(id) => (Some(id), None),
        Target::Project(id) => (None, Some(id)),
    };
    // An unchanged receipt stays valid even when its source grant has since expired.
    #[derive(sqlx::FromRow)]
    struct Receipt {
        source_member: i64,
        source_container: i64,
        #[sqlx(flatten)]
        grant: Grant,
    }
    let today: NaiveDate =
        sqlx::query_scalar("SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date")
            .fetch_one(&mut *conn)
            .await?;
    let receipts: Vec<Receipt> = sqlx::query_as(
        "SELECT source_member,source_container,source_user,username,access_level,expires_at,
                coalesce(group_source_created_at,source_created_at) AS source_created_at
         FROM gitlab_member_imports WHERE namespace_id=$1 OR project_id=$2",
    )
    .bind(group)
    .bind(project)
    .fetch_all(&mut *conn)
    .await?;
    let mut previous = BTreeMap::new();
    for receipt in receipts {
        ensure!(
            receipt.source_container == source,
            "target already has memberships from a different source"
        );
        previous.insert(receipt.source_member, receipt.grant);
    }
    report.foreign += batch.foreign.len();
    for (member, candidate) in batch.entries {
        let grant = match candidate {
            Candidate::Restricted { .. } => {
                ensure!(
                    !previous.contains_key(&member),
                    "membership {member} changed eligibility after import; review the local grant"
                );
                report.restricted += 1;
                continue;
            }
            Candidate::Unmapped(_) => {
                report.unmapped += 1;
                continue;
            }
            Candidate::Mapped(grant) => grant,
        };
        if let Some(old) = previous.get(&member) {
            ensure!(
                old == &grant,
                "membership {member} changed since import; review the local grant"
            );
            report.previous += 1;
            continue;
        }
        let Grant {
            source_user: user,
            username: name,
            access_level: level,
            expires_at,
            source_created_at: created_at,
        } = grant;
        if expires_at.is_some_and(|day| day <= today) {
            report.expired += 1;
            continue;
        }
        let added=match target {
            Target::Group(id)=>sqlx::query("INSERT INTO group_members(namespace_id,username,access_level,expires_at,created_at)
                 VALUES($1,$2,$3,$4,coalesce($5,statement_timestamp()))
                 ON CONFLICT(namespace_id,username) DO UPDATE SET access_level=excluded.access_level,
                     expires_at=excluded.expires_at,created_at=excluded.created_at
                 WHERE NOT forge_membership_active(group_members.expires_at)")
                .bind(id).bind(&name).bind(level).bind(expires_at).bind(created_at).execute(&mut *conn).await?,
            Target::Project(id)=>{
                let role = project_role(level).context("unsupported project level")?;
                sqlx::query("INSERT INTO members(project_id,username,role,expires_at,created_at)
                    SELECT $1,$2,$3,$4,coalesce($5,statement_timestamp())
                    WHERE NOT EXISTS(SELECT FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id WHERE p.id=$1 AND n.personal_owner=$2)
                    ON CONFLICT(project_id,username) DO UPDATE SET role=excluded.role,expires_at=excluded.expires_at,
                        created_at=excluded.created_at,created_by_id=NULL
                    WHERE NOT forge_membership_active(members.expires_at)")
                    .bind(id).bind(&name).bind(role).bind(expires_at).bind(created_at).execute(&mut *conn).await?
            }
        };
        sqlx::query(
            "INSERT INTO gitlab_member_imports(namespace_id,project_id,source_container,
                source_member,source_user,username,access_level,expires_at,source_created_at,group_source_created_at)
             VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
        )
        .bind(group)
        .bind(project)
        .bind(source)
        .bind(member)
        .bind(user)
        .bind(&name)
        .bind(level)
        .bind(expires_at)
        .bind(project.and(created_at))
        .bind(group.and(created_at))
        .execute(&mut *conn)
        .await
        .context("record mapped membership; each local account must have one source membership per target")?;
        if added.rows_affected() == 1 {
            report.imported += 1;
        } else {
            report.local += 1;
        }
    }
    Ok(())
}

#[derive(clap::Args)]
pub struct ProjectOptions {
    #[command(flatten)]
    target: crate::import_export::Options,
    /// TSV mapping source user IDs to existing local accounts.
    #[arg(long)]
    users: std::path::PathBuf,
}
pub async fn project(db: &sqlx::PgPool, options: ProjectOptions) -> Result<()> {
    let target = options.target;
    let mut tx = db.begin().await?;
    crate::v4::groups::lock(&mut tx)
        .await
        .map_err(|err| anyhow::anyhow!(err.1))?;
    import_accounts::lock(&mut tx).await?;
    let users = access_mapping(&mut tx, &options.users).await?;
    let batch = Batch::read(
        &target.source,
        target.source_project,
        false,
        &users,
        &mut Budget::default(),
    )?;
    let id = target.target(&mut tx).await?;
    let mut report = Report::default();
    apply(
        &mut tx,
        Target::Project(id),
        target.source_project,
        batch,
        &mut report,
    )
    .await?;
    tx.commit().await?;
    report.print();
    Ok(())
}

/// Compare exported direct memberships with their receipts and the live grants.
pub(crate) async fn reconcile(
    db: &mut PgConnection,
    target: Uuid,
    project: i64,
    source: &Path,
    users: &Path,
    ledger: &mut Ledger,
) -> Result<()> {
    #[derive(sqlx::FromRow)]
    struct Row {
        source_member: i64,
        #[sqlx(flatten)]
        grant: Grant,
        account: i64,
        created_at: Option<DateTime<Utc>>,
        level: Option<i32>,
        live_expires_at: Option<NaiveDate>,
    }
    let parsed = filtered_mapping(db, users, false).await.and_then(|users| {
        let batch = Batch::read(source, project, false, &users, &mut Budget::default())?;
        Ok((users, batch))
    });
    let Some((users, batch)) = ledger.accept(&[Object::ProjectMembers], parsed) else {
        return Ok(());
    };
    for id in batch.foreign {
        ledger.classify(
            Object::ProjectMembers,
            id.map(|id| id.to_string()),
            Action::Skipped,
            OUTSIDE_PROJECT,
        );
    }
    let (today, owner): (NaiveDate, Option<String>) = sqlx::query_as(
        "SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date,
                (SELECT n.personal_owner FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
                 WHERE p.id=$1)",
    )
    .bind(target)
    .fetch_one(&mut *db)
    .await?;
    let rows: Vec<Row> = sqlx::query_as(
        "SELECT x.source_member,x.source_user,x.username,x.access_level,x.expires_at,x.source_created_at,
                a.api_id AS account,m.created_at,m.expires_at AS live_expires_at,
                forge_project_member_level(m.role) AS level
         FROM gitlab_member_imports x JOIN accounts a ON a.username=x.username
         LEFT JOIN members m ON m.project_id=x.project_id AND m.username=x.username
         WHERE x.project_id=$1 AND x.source_container=$2",
    )
    .bind(target)
    .bind(project)
    .fetch_all(db)
    .await?;
    let mut rows: BTreeMap<_, _> = rows
        .into_iter()
        .map(|row| (row.source_member, row))
        .collect();
    for (id, candidate) in batch.entries {
        let (action, reason) = match candidate {
            Candidate::Restricted { personal_owner } => {
                let mapped = personal_owner.and_then(|user| users.get(&user));
                if mapped.is_some() && mapped == owner.as_ref() {
                    (Action::Verified, "personal_project_owner")
                } else {
                    (Action::Unsupported, "restricted_membership")
                }
            }
            Candidate::Unmapped(_) => (Action::Unsupported, UNMAPPED_USER),
            Candidate::Mapped(grant)
                if grant.expires_at.is_some_and(|day| day <= today) && !rows.contains_key(&id) =>
            {
                (Action::Skipped, "source_membership_expired")
            }
            Candidate::Mapped(grant) => {
                let receipt = rows.remove(&id).map(|row| Receipt {
                    source_matches: row.grant == grant,
                    live: row.level.map(|live| {
                        let matches = live == grant.access_level
                            && row.live_expires_at == grant.expires_at
                            && grant
                                .source_created_at
                                .is_none_or(|date| Some(date) == row.created_at);
                        (import_outcomes::Target::new(row.account, None), matches)
                    }),
                });
                ledger.record(Object::ProjectMembers, id, None, receipt);
                continue;
            }
        };
        ledger.classify(Object::ProjectMembers, Some(id.to_string()), action, reason);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::Export;
    use serde_json::{Value, json};

    #[test]
    fn guest_import_still_requires_an_eligible_direct_grant() {
        let eligible = |row: Value, group| {
            let member: Export = serde_json::from_value(row).unwrap();
            member.eligible(group)
        };
        let guest = json!({"user_id": 7, "access_level": 10, "state": 0});
        for group in [false, true] {
            assert!(eligible(guest.clone(), group));
            for (key, value) in [
                ("forge_import_restricted", json!(true)),
                ("access_level", json!(15)),
                ("user", json!({"id": 8})),
                ("user", json!({"id": 7, "state": "blocked"})),
                ("user", json!({"id": 7, "bot": true})),
                ("state", json!(1)),
                ("requested_at", json!("2026-01-01")),
                ("invite_token", json!("pending")),
                ("ldap", json!(true)),
                ("override", json!(true)),
                ("member_role_id", json!(1)),
            ] {
                let mut row = guest.clone();
                row[key] = value;
                assert!(!eligible(row, group), "{key} for group={group}");
            }
        }
    }
}
