use crate::{
    access::valid_name,
    import_export::read_rows,
    namespaces::valid_path,
    v4::{forks, groups},
};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use sqlx::{PgConnection, PgPool};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use uuid::Uuid;

#[derive(clap::Args)]
pub struct Options {
    /// Existing local account applying the fork relationships.
    #[arg(long)]
    actor: String,
    /// NDJSON records from GET /api/v4/projects/:id, one project per line.
    #[arg(long)]
    source: PathBuf,
    /// TSV mapping old numeric project IDs to current local namespace/project paths.
    #[arg(long)]
    projects: PathBuf,
    /// Validate the complete batch and report its effect without committing changes.
    #[arg(long)]
    dry_run: bool,
}

impl Options {
    pub fn read_only(&self) -> bool {
        self.dry_run
    }
}

pub(crate) struct ProjectMap(BTreeMap<i64, String>);

impl ProjectMap {
    pub(crate) fn read(path: &Path) -> Result<Self> {
        let mut routes = BTreeMap::new();
        let mut destinations = BTreeSet::new();
        read_rows(path, |line, _| {
            let line = std::str::from_utf8(line)?.trim_end_matches(['\r', '\n']);
            let (id, path) = line
                .split_once('\t')
                .context("expected source project ID, tab and current local path")?;
            let id: i64 = id.parse()?;
            let (namespace, name) = path
                .rsplit_once('/')
                .context("expected namespace/project")?;
            ensure!(
                id > 0 && valid_path(namespace) && valid_name(name),
                "invalid project mapping"
            );
            ensure!(
                destinations.insert(path.to_owned())
                    && routes.insert(id, path.to_owned()).is_none(),
                "duplicate project mapping"
            );
            Ok(())
        })?;
        ensure!(!routes.is_empty(), "empty project mapping");
        Ok(Self(routes))
    }

    pub(crate) fn contains(&self, source: i64) -> bool {
        self.0.contains_key(&source)
    }

    pub(crate) fn path(&self, source: i64) -> Option<&str> {
        self.0.get(&source).map(String::as_str)
    }

    pub(crate) async fn resolve(&self, conn: &mut PgConnection) -> Result<BTreeMap<i64, Uuid>> {
        let paths: Vec<_> = self.0.values().cloned().collect();
        let rows:Vec<(String,Uuid)>=sqlx::query_as("SELECT p.owner||'/'||p.name,p.id FROM forge_projects p WHERE p.ready AND (p.owner||'/'||p.name)=ANY($1)")
            .bind(&paths).fetch_all(conn).await?;
        let by_path: BTreeMap<_, _> = rows.into_iter().collect();
        self.0
            .iter()
            .map(|(id, path)| {
                Ok((
                    *id,
                    *by_path.get(path).with_context(|| {
                        format!("mapped project {path} not found at its current path")
                    })?,
                ))
            })
            .collect()
    }
}

#[derive(Deserialize)]
struct Project {
    id: i64,
    forked_from_project: Option<Parent>,
}
#[derive(Deserialize)]
struct Parent {
    id: i64,
}

#[derive(Clone, Copy)]
struct Edge {
    from: i64,
    to: i64,
    child: Uuid,
    parent: Uuid,
}

fn check_cycles(graph: &BTreeMap<Uuid, Uuid>, added: &[Edge]) -> Result<()> {
    let mut complete = std::collections::HashSet::new();
    let mut path = std::collections::HashSet::new();
    for edge in added {
        let mut node = edge.child;
        while let Some(parent) = graph.get(&node) {
            if complete.contains(&node) {
                break;
            }
            ensure!(path.insert(node), "the fork import would create a cycle");
            node = *parent;
        }
        complete.extend(path.drain());
    }
    Ok(())
}

async fn apply(
    conn: &mut PgConnection,
    edges: &[Edge],
    actor: &str,
) -> Result<(usize, usize, usize)> {
    if edges.is_empty() {
        return Ok((0, 0, 0));
    }
    let children: Vec<_> = edges.iter().map(|e| e.child).collect();
    let parents: Vec<_> = edges.iter().map(|e| e.parent).collect();
    forks::check_links(conn, &children, &parents, actor)
        .await
        .map_err(|e| anyhow::anyhow!("fork link permission: {}", e.1))?;
    let live: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "WITH RECURSIVE used(id) AS (SELECT unnest($1::uuid[] || $2::uuid[]) UNION
            SELECT f.parent_id FROM project_forks f JOIN used ON used.id=f.project_id)
         SELECT f.project_id,f.parent_id FROM project_forks f JOIN used ON used.id=f.project_id",
    )
    .bind(&children)
    .bind(&parents)
    .fetch_all(&mut *conn)
    .await?;
    let mut graph: BTreeMap<_, _> = live.into_iter().collect();
    let records:Vec<(Uuid,i64,i64,Uuid)>=sqlx::query_as(
        "SELECT project_id,source_child,source_parent,parent_id FROM gitlab_fork_imports WHERE project_id=ANY($1)"
    ).bind(&children).fetch_all(&mut *conn).await?;
    let receipts: BTreeMap<_, _> = records
        .into_iter()
        .map(|(id, from, to, parent)| (id, (from, to, parent)))
        .collect();
    let mut new_links = Vec::new();
    let mut new_receipts = Vec::new();
    let mut existing = 0;
    let mut kept = 0;
    for e in edges {
        let live = graph.get(&e.child).copied();
        if let Some(old) = receipts.get(&e.child) {
            ensure!(
                *old == (e.from, e.to, e.parent),
                "source relationship or project mapping changed since import for {}",
                e.from
            );
            if live == Some(e.parent) {
                existing += 1;
            } else {
                kept += 1;
            }
            continue;
        }
        if let Some(parent) = live {
            ensure!(
                parent == e.parent,
                "target project for {} already has a different upstream",
                e.from
            );
            existing += 1;
        } else {
            graph.insert(e.child, e.parent);
            new_links.push(*e);
        }
        new_receipts.push(*e);
    }
    check_cycles(&graph, &new_links)?;
    let new_children: Vec<_> = new_links.iter().map(|e| e.child).collect();
    let new_parents: Vec<_> = new_links.iter().map(|e| e.parent).collect();
    sqlx::query(
        "INSERT INTO project_forks(project_id,parent_id,creator,copied_repository)
         SELECT child,parent,$3,false FROM unnest($1::uuid[],$2::uuid[]) AS f(child,parent)",
    )
    .bind(new_children)
    .bind(new_parents)
    .bind(actor)
    .execute(&mut *conn)
    .await?;
    let children: Vec<_> = new_receipts.iter().map(|e| e.child).collect();
    let parents: Vec<_> = new_receipts.iter().map(|e| e.parent).collect();
    let from: Vec<_> = new_receipts.iter().map(|e| e.from).collect();
    let to: Vec<_> = new_receipts.iter().map(|e| e.to).collect();
    sqlx::query(
        "INSERT INTO gitlab_fork_imports(project_id,parent_id,source_child,source_parent)
        SELECT * FROM unnest($1::uuid[],$2::uuid[],$3::bigint[],$4::bigint[])",
    )
    .bind(children)
    .bind(parents)
    .bind(from)
    .bind(to)
    .execute(conn)
    .await?;
    Ok((new_links.len(), existing, kept))
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    let mapping = ProjectMap::read(&options.projects)?;
    let mut seen = BTreeSet::new();
    let mut edges = BTreeMap::new();
    let mut unknown = 0;
    let mut unmapped = 0;
    read_rows(&options.source, |line, _| {
        let row: Project = serde_json::from_slice(line)?;
        ensure!(
            row.id > 0 && seen.insert(row.id),
            "invalid or duplicate source project ID"
        );
        if let Some(parent) = row.forked_from_project {
            ensure!(parent.id > 0 && parent.id != row.id, "invalid fork parent");
            if mapping.contains(row.id) && mapping.contains(parent.id) {
                edges.insert(row.id, parent.id);
            } else {
                unmapped += 1;
            }
        } else {
            unknown += 1;
        }
        Ok(())
    })?;
    let mut tx = db.begin().await?;
    groups::lock(&mut tx)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?;
    let ids = mapping.resolve(&mut tx).await?;
    let edges: Vec<_> = edges
        .into_iter()
        .map(|(from, to)| Edge {
            from,
            to,
            child: ids[&from],
            parent: ids[&to],
        })
        .collect();
    let (added, existing, kept) = apply(&mut tx, &edges, &options.actor).await?;
    if options.dry_run {
        tx.rollback().await?;
    } else {
        tx.commit().await?;
    }
    println!(
        "{}: {added} new links, {existing} existing links, {kept} later local changes preserved, {unknown} records without a visible parent, {unmapped} unmapped edges",
        if options.dry_run {
            "dry run"
        } else {
            "fork import"
        }
    );
    Ok(())
}
