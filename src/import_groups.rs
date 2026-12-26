use crate::{import_accounts, import_export, import_members, namespaces, v4::groups};
use anyhow::{Context, Result, bail, ensure};
use clap::Args;
use serde::{Deserialize, Serialize};
use sqlx::{PgConnection, PgPool};
use std::{
    collections::BTreeMap,
    fs,
    io::Read,
    path::{Path, PathBuf},
};

#[derive(Args)]
pub struct Options {
    /// Existing local account to own the imported tree.
    #[arg(long)]
    owner: String,
    /// Extracted tree/groups directory in a GitLab group export.
    #[arg(long)]
    source: PathBuf,
    #[arg(long, value_parser=clap::value_parser!(i64).range(1..))]
    source_root: i64,
    /// Optionally import active direct memberships using a source-user-ID to local-username TSV.
    #[arg(long)]
    users: Option<PathBuf>,
    /// Override the root slug.
    #[arg(long)]
    path: Option<String>,
    /// Optional destination group owned by the local account.
    #[arg(long)]
    parent: Option<String>,
    /// Require the original namespace IDs for the entire tree. Stop the server first.
    #[arg(long, requires = "source_instance")]
    preserve_source_group_ids: bool,
    /// Stable source label for retries that preserve group IDs.
    #[arg(long, requires = "preserve_source_group_ids")]
    source_instance: Option<String>,
}

impl Options {
    pub(crate) fn preserves_ids(&self) -> bool {
        self.preserve_source_group_ids
    }
}

#[derive(Deserialize)]
struct Export {
    id: i64,
    name: String,
    path: String,
    parent_id: Option<i64>,
    project_creation_level: Option<i64>,
    subgroup_creation_level: Option<i64>,
    membership_lock: Option<bool>,
    require_two_factor_authentication: Option<bool>,
    two_factor_grace_period: Option<i32>,
    archived: Option<bool>,
    lfs_enabled: Option<bool>,
}

#[derive(Clone, Serialize)]
struct Group {
    name: String,
    path: String,
    parent: Option<i64>,
    projects: &'static str,
    subgroups: &'static str,
    // Keep the content fingerprint of historical imports with default MFA policy.
    #[serde(skip_serializing_if = "Option::is_none")]
    require_two_factor_authentication: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    two_factor_grace_period: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    lfs_enabled: Option<bool>,
}

fn load(options: &Options) -> Result<BTreeMap<i64, Group>> {
    let index = options.source.join("_all.ndjson");
    ensure!(
        fs::symlink_metadata(&index)?.is_file(),
        "expected a regular group index"
    );
    let mut result = BTreeMap::new();
    let mut total = 0;
    import_export::read_rows(&index, |line, _| {
        let id: i64 = serde_json::from_slice(line)?;
        ensure!(
            id > 0 && result.len() < 4096 && !result.contains_key(&id),
            "invalid, duplicate or excessive group IDs"
        );
        let file = options.source.join(format!("{id}.json"));
        let data = read_group(&file)?;
        total += data.len();
        ensure!(total <= 32 * 1024 * 1024, "group export exceeds 32 MiB");
        let source: Export =
            serde_json::from_slice(&data).with_context(|| format!("group {id} JSON"))?;
        ensure!(source.id == id, "group ID mismatch");
        groups::validate_name(&source.name).map_err(|err| anyhow::anyhow!(err.1))?;
        ensure!(
            source.membership_lock != Some(true) && source.archived != Some(true),
            "group {id} has unsupported access restrictions"
        );
        ensure!(
            source
                .two_factor_grace_period
                .is_none_or(|hours| hours >= 0),
            "group {id} has a negative 2FA grace period"
        );
        let root = id == options.source_root;
        let path = if root {
            options.path.clone().unwrap_or(source.path)
        } else {
            source.path
        };
        ensure!(
            namespaces::group_slug(&path, root && options.parent.is_none()),
            "invalid slug for group {id}"
        );
        // An unspecified GitLab instance-wide creation setting cannot be inferred from its export.
        let projects = match source.project_creation_level {
            None | Some(0) => "noone",
            Some(1) => "maintainer",
            Some(2) => "developer",
            Some(4) => "owner",
            _ => bail!("unsupported project creation level in group {id}"),
        };
        let subgroups = match source.subgroup_creation_level {
            None | Some(0) => "owner",
            Some(1) => "maintainer",
            _ => bail!("unsupported subgroup creation level in group {id}"),
        };
        result.insert(
            id,
            Group {
                name: source.name,
                path,
                parent: source.parent_id,
                projects,
                subgroups,
                lfs_enabled: source.lfs_enabled.filter(|enabled| !enabled),
                require_two_factor_authentication: source
                    .require_two_factor_authentication
                    .filter(|required| *required),
                two_factor_grace_period: source
                    .two_factor_grace_period
                    .filter(|&hours| hours != 48),
            },
        );
        Ok(())
    })?;
    let root = result
        .get(&options.source_root)
        .context("source root missing from index")?;
    ensure!(
        root.parent.is_none_or(|id| !result.contains_key(&id)),
        "root has a parent inside the source tree"
    );
    Ok(result)
}

fn read_group(file: &Path) -> Result<Vec<u8>> {
    const LIMIT: u64 = 1024 * 1024;
    let meta = fs::symlink_metadata(file)?;
    ensure!(
        meta.is_file() && meta.len() <= LIMIT,
        "expected a regular group JSON file up to 1 MiB"
    );
    let mut data = Vec::new();
    fs::File::open(file)?
        .take(LIMIT + 1)
        .read_to_end(&mut data)?;
    ensure!((data.len() as u64) <= LIMIT, "group JSON exceeds 1 MiB");
    Ok(data)
}

async fn member_batches(
    conn: &mut PgConnection,
    options: &Options,
    groups: &BTreeMap<i64, Group>,
) -> Result<BTreeMap<i64, import_members::Batch>> {
    let mut batches = BTreeMap::new();
    let Some(path) = &options.users else {
        return Ok(batches);
    };
    let users = import_members::access_mapping(conn, path).await?;
    let mut budget = import_members::Budget::default();
    for &id in groups.keys() {
        let dir = options.source.join(id.to_string());
        match fs::symlink_metadata(&dir) {
            Ok(meta) => ensure!(
                meta.is_dir(),
                "expected regular member directory for group {id}"
            ),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e.into()),
        }
        let members = dir.join("members.ndjson");
        match fs::symlink_metadata(&members) {
            Ok(_) => {
                batches.insert(
                    id,
                    import_members::Batch::read(&members, id, true, &users, &mut budget)?,
                );
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
    }
    Ok(batches)
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    let groups = load(&options)?;
    let root = &groups[&options.source_root];
    let target = if let Some(parent) = &options.parent {
        format!("{parent}/{}", root.path)
    } else {
        root.path.clone()
    };
    ensure!(
        namespaces::valid_path(&target)
            && !matches!(target.split('/').next(), Some("api" | "assets" | "health")),
        "invalid destination"
    );
    let mut order = Vec::with_capacity(groups.len());
    for &id in groups.keys() {
        let mut node = id;
        let mut depth = target.split('/').count();
        while node != options.source_root {
            depth += 1;
            ensure!(
                depth <= 20,
                "group hierarchy is cyclic or exceeds 20 levels"
            );
            node = groups
                .get(&node)
                .and_then(|s| s.parent)
                .context("disconnected group in export")?;
        }
        order.push((depth, id));
    }
    order.sort_unstable();
    let preserve = options.preserves_ids();
    let digest = if let Some(instance) = &options.source_instance {
        import_export::validate_source_instance(instance)?;
        ensure!(
            !groups.contains_key(&i64::MAX),
            "source group ID exhausts the namespace ID sequence"
        );
        // A remapped import has no source label and cannot prove identity on replay.
        import_export::fingerprint(&("source-group-ids-v1", instance, &options.owner, &groups))?
    } else {
        import_export::fingerprint(&(&options.owner, &groups))?
    };
    let mut report = import_members::Report::default();
    let mut tx = db.begin().await?;
    groups::lock(&mut tx)
        .await
        .map_err(|err| anyhow::anyhow!(err.1))?;
    import_accounts::lock(&mut tx).await?;
    if preserve {
        // Personal and group namespaces allocate from the same sequence.
        sqlx::query("LOCK TABLE namespaces IN SHARE ROW EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await?;
    }
    ensure!(
        !import_accounts::grants_forbidden(&mut tx, &options.owner).await?,
        "account {} exists only as the author of imported records and cannot own a group",
        options.owner
    );
    let mut batches = member_batches(&mut tx, &options, &groups).await?;
    let parent: Option<i64> = if let Some(path) = &options.parent {
        Some(sqlx::query_scalar("SELECT n.id FROM namespaces n JOIN namespace_access a ON a.namespace_id=n.id WHERE n.full_path=$1 AND n.kind='group' AND a.actor=$2 AND a.access_level=50")
            .bind(path).bind(&options.owner).fetch_optional(&mut *tx).await?.context("destination parent requires group Owner access")?)
    } else {
        None
    };
    // The export contains only source parent IDs. A destination may be renamed,
    // but a moved subtree must not satisfy its previous strict import receipt.
    let digest = if let (true, Some(parent_id)) = (preserve, parent) {
        import_export::fingerprint(&("source-group-parent-v1", parent_id, &digest))?
    } else {
        digest
    };
    let previous: Option<(i64,i64,Vec<u8>)> = sqlx::query_as(
        "SELECT i.namespace_id,i.source_root,i.fingerprint FROM gitlab_group_imports i JOIN namespaces n ON n.id=i.namespace_id WHERE n.full_path=$1")
        .bind(&target).fetch_optional(&mut *tx).await?;
    let previous_root = if let Some((root_id, source, digest_before)) = previous {
        // Imports predating group MFA recorded neither policy field. Such imports
        // could accept a disabled group's customized delay, but never an active policy.
        let legacy_match = if !preserve
            && digest_before != digest
            && groups
                .values()
                .all(|group| group.require_two_factor_authentication.is_none())
        {
            let mut legacy = groups.clone();
            for group in legacy.values_mut() {
                group.two_factor_grace_period = None;
            }
            digest_before == import_export::fingerprint(&(&options.owner, &legacy))?
        } else {
            false
        };
        ensure!(
            source == options.source_root
                && (!preserve || root_id == source)
                && (digest_before == digest || legacy_match),
            "existing import differs from requested source or owner"
        );
        if !preserve && options.users.is_none() {
            println!("{} previously imported groups under {target}", groups.len());
            return Ok(());
        }
        let owns:bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM namespace_access WHERE namespace_id=$1 AND actor=$2 AND access_level=50)")
            .bind(root_id).bind(&options.owner).fetch_one(&mut *tx).await?;
        ensure!(
            owns,
            "membership import requires current Owner access to the imported group"
        );
        Some(root_id)
    } else {
        None
    };
    if preserve && previous_root.is_none() {
        // Older receipts carry no source label. Do not silently duplicate a remapped tree.
        let occupied: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT FROM namespaces WHERE id=ANY($1)
                UNION ALL SELECT FROM gitlab_group_nodes WHERE source_group=ANY($1)
                UNION ALL SELECT FROM gitlab_group_imports WHERE source_root=ANY($1))",
        )
        .bind(groups.keys().copied().collect::<Vec<_>>())
        .fetch_one(&mut *tx)
        .await?;
        ensure!(!occupied, "source group ID already occupied or imported");
    }
    let mut local = BTreeMap::new();
    for (_, id) in order {
        let group = &groups[&id];
        let local_parent = if id == options.source_root {
            parent
        } else {
            Some(local[&group.parent.context("missing group parent")?])
        };
        let local_id = if let Some(root_id) = previous_root {
            if preserve {
                let matches: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT FROM gitlab_group_nodes k JOIN namespaces n ON n.id=k.namespace_id
                     WHERE k.root_namespace_id=$1 AND k.source_group=$2 AND n.id=$2
                     AND n.kind='group' AND n.parent_id IS NOT DISTINCT FROM $3 AND n.path=$4)",
                )
                .bind(root_id)
                .bind(id)
                .bind(local_parent)
                .bind(&group.path)
                .fetch_one(&mut *tx)
                .await?;
                ensure!(matches, "source group {id} no longer matches its receipt");
                id
            } else if id == options.source_root {
                root_id
            } else {
                // Existing schema-33 receipts attest to the full tree digest. Locate a legacy
                // child by its verified parent and original slug until its stable ID is recorded.
                sqlx::query_scalar("SELECT n.id FROM namespaces n WHERE n.parent_id=$3 AND n.kind='group'
                    AND n.id=coalesce((SELECT namespace_id FROM gitlab_group_nodes WHERE root_namespace_id=$1 AND source_group=$2),
                    (SELECT id FROM namespaces WHERE parent_id=$3 AND path=$4))")
                    .bind(root_id).bind(id).bind(local_parent).bind(&group.path).fetch_optional(&mut *tx).await?
                    .with_context(||format!("imported group {id} is missing or moved"))?
            }
        } else {
            if group.require_two_factor_authentication == Some(true)
                && let Some(parent) = local_parent
            {
                groups::mfa::validate_parent(&mut tx, parent)
                    .await
                    .map_err(|error| anyhow::anyhow!("group {id}: {}", error.1))?;
            }
            let insert = if preserve {
                sqlx::query_scalar("INSERT INTO namespaces(id,kind,path,name,parent_id,project_creation_level,subgroup_creation_level,require_two_factor_authentication,two_factor_grace_period,lfs_enabled) OVERRIDING SYSTEM VALUE VALUES($1,'group',$2,$3,$4,$5,$6,coalesce($7,false),coalesce($8,48),coalesce($9,true)) RETURNING id").bind(id)
            } else {
                sqlx::query_scalar(
                    "INSERT INTO namespaces(kind,path,name,parent_id,project_creation_level,subgroup_creation_level,require_two_factor_authentication,two_factor_grace_period,lfs_enabled) VALUES('group',$1,$2,$3,$4,$5,coalesce($6,false),coalesce($7,48),coalesce($8,true)) RETURNING id",
                )
            };
            let new_id: i64 = insert
                .bind(&group.path)
                .bind(&group.name)
                .bind(local_parent)
                .bind(group.projects)
                .bind(group.subgroups)
                .bind(group.require_two_factor_authentication)
                .bind(group.two_factor_grace_period)
                .bind(group.lfs_enabled)
                .fetch_one(&mut *tx)
                .await
                .with_context(|| format!("create namespace for group {id}"))?;
            if id == options.source_root {
                sqlx::query("INSERT INTO group_members(namespace_id,username,access_level) VALUES($1,$2,50)")
                    .bind(new_id).bind(&options.owner).execute(&mut *tx).await.context("assign existing local root owner")?;
                sqlx::query("INSERT INTO gitlab_group_imports(namespace_id,source_root,fingerprint) VALUES($1,$2,$3)")
                    .bind(new_id).bind(id).bind(&digest).execute(&mut *tx).await?;
            }
            new_id
        };
        local.insert(id, local_id);
        sqlx::query("INSERT INTO gitlab_group_nodes(root_namespace_id,source_group,namespace_id) VALUES($1,$2,$3)
            ON CONFLICT(root_namespace_id,source_group) DO NOTHING")
            .bind(local[&options.source_root]).bind(id).bind(local_id).execute(&mut *tx).await?;
        if let Some(batch) = batches.remove(&id) {
            import_members::apply(
                &mut tx,
                import_members::Target::Group(local_id),
                id,
                batch,
                &mut report,
            )
            .await?;
        }
    }
    if preserve {
        let largest: i64 = sqlx::query_scalar("SELECT max(id) FROM namespaces")
            .fetch_one(&mut *tx)
            .await?;
        import_export::records::advance_identity_sequence(&mut tx, "namespaces_id_seq", largest)
            .await?;
    }
    tx.commit().await?;
    if previous_root.is_some() {
        println!("{} previously imported groups under {target}", groups.len());
    } else {
        println!(
            "Imported {} private groups under {target}. Local owner: {}.",
            groups.len(),
            options.owner
        );
    }
    if options.users.is_some() {
        report.print();
    } else {
        println!("Source memberships were not requested.");
    }
    Ok(())
}
