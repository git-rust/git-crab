//! Assemble an offline project snapshot from allowlisted columns and public
//! Git refs. Never walk the live repository directory into a tar archive.
use crate::{App, access::Permission, import, lfs, repository::Repo, reviews};
use anyhow::{Context, Result, ensure};
use flate2::{Compression, write::GzEncoder};
use futures_util::TryStreamExt;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use std::{collections::BTreeMap, fs::File, path::Path};
use uuid::Uuid;

const LIMIT: usize = 128 * 1024 * 1024;

#[derive(Default)]
struct Snapshot {
    files: BTreeMap<String, Vec<u8>>,
    objects: BTreeMap<String, Vec<u8>>,
    bytes: usize,
}

impl Snapshot {
    fn add(&mut self, name: &str, data: Vec<u8>) -> Result<()> {
        self.bytes += data.len();
        ensure!(
            self.bytes <= LIMIT && self.files.len() < 50000,
            "project export size limit exceeded"
        );
        ensure!(
            self.files.insert(name.to_owned(), data).is_none(),
            "duplicate archive entry"
        );
        Ok(())
    }

    fn object(&mut self, oid: &str, content: Vec<u8>, kind: u8) -> Result<()> {
        ensure!(
            format!("{:x}", Sha256::digest(&content)) == oid,
            "LFS object digest mismatch"
        );
        if !self.objects.contains_key(oid) {
            self.add(&format!("lfs-objects/{oid}"), content)?;
        }
        let kinds = self.objects.entry(oid.into()).or_default();
        if !kinds.contains(&kind) {
            kinds.push(kind);
        }
        Ok(())
    }

    fn finish(mut self) -> Result<Vec<u8>> {
        if !self.objects.is_empty() {
            self.add("lfs-objects.json", serde_json::to_vec(&self.objects)?)?;
        }
        let mut tar = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
        for (name, data) in self.files {
            let mut header = tar::Header::new_gnu();
            header.set_mode(0o600);
            header.set_size(data.len() as u64);
            header.set_cksum();
            tar.append_data(&mut header, name, data.as_slice())?;
        }
        let bytes = tar.into_inner()?.finish()?;
        ensure!(bytes.len() <= LIMIT, "compressed archive exceeds 128 MiB");
        Ok(bytes)
    }
}

async fn bundle(repo: &Repo) -> Result<Option<Vec<u8>>> {
    let refs = repo
        .output(
            &[
                "for-each-ref",
                "--count=1",
                "--format=%(objectname)",
                "refs/heads/",
                "refs/tags/",
            ],
            80,
        )
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?
        .context("cannot list Git refs")?;
    if refs.is_empty() {
        return Ok(None);
    }
    let mut args = vec!["bundle", "create", "-", "--branches", "--tags"];
    if repo
        .output(&["symbolic-ref", "-q", "HEAD"], 1024)
        .await
        .map_err(|e| anyhow::anyhow!(e.1))?
        .is_some_and(|head| head.starts_with(b"refs/heads/"))
        && repo
            .output(&["rev-parse", "--verify", "HEAD"], 80)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?
            .is_some()
    {
        args.push("HEAD");
    }
    Ok(Some(
        repo.output(&args, LIMIT as u64)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?
            .context("cannot create Git bundle")?,
    ))
}

// Read only the pointers reachable from the exact public refs in this bundle.
// Private MR refs, orphaned uploads and other projects' objects are out of scope.
async fn repository_lfs(snapshot: Snapshot, repo: &Path, bundle: &[u8]) -> Result<Snapshot> {
    let dir = tempfile::tempdir()?;
    let source = dir.path().join("project.bundle");
    tokio::fs::write(&source, bundle).await?;
    let scratch = import::bundle::unpack(&source, dir.path(), None).await?;
    let root = repo.to_owned();
    tokio::task::spawn_blocking(move || {
        let mut snapshot = snapshot;
        lfs::pointers::visit(scratch.path(), None, |oid, size| {
            if !snapshot.objects.contains_key(oid) {
                ensure!(
                    size <= (LIMIT - snapshot.bytes) as u64,
                    "LFS objects exceed archive limit"
                );
                let mut data = Vec::new();
                lfs::import::verified_copy(
                    File::open(lfs::object_path(&root, oid))?,
                    &mut data,
                    oid,
                    size,
                )?;
                snapshot.object(oid, data, 0)?;
            }
            Ok(())
        })?;
        Ok(snapshot)
    })
    .await?
}

async fn protected_refs(
    snapshot: &mut Snapshot,
    repo: &Repo,
    project: &Value,
    excluded: &[String],
) -> Result<()> {
    use crate::protection::{branches, tags};
    if !excluded.iter().any(|key| key == "protected_branches") {
        let mut contents = Vec::new();
        for (name, rule) in branches::list(repo)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?
        {
            let mut push = vec![json!({"access_level":rule.push_access_level})];
            for key in rule.deploy_key_ids {
                push.push(json!({"access_level":40,"deploy_key_id":key}));
            }
            line(
                &mut contents,
                &json!({
                    "name":name,"project_id":project,"allow_force_push":rule.allow_force_push,
                    "code_owner_approval_required":false,"push_access_levels":push,
                    "merge_access_levels":[{"access_level":rule.merge_access_level}],
                }),
            )?;
        }
        if !contents.is_empty() {
            snapshot.add("tree/project/protected_branches.ndjson", contents)?;
        }
    }
    if !excluded.iter().any(|key| key == "protected_tags") {
        let mut contents = Vec::new();
        for (name, level) in tags::list(repo).await.map_err(|e| anyhow::anyhow!(e.1))? {
            line(
                &mut contents,
                &json!({"name":name,"project_id":project,"create_access_levels":[{"access_level":level}]}),
            )?;
        }
        if !contents.is_empty() {
            snapshot.add("tree/project/protected_tags.ndjson", contents)?;
        }
    }
    Ok(())
}

async fn designs(
    snapshot: &mut Snapshot,
    db: &mut PgConnection,
    id: Uuid,
    lfs: bool,
) -> Result<()> {
    // Legacy pins have no recorded original position or verified Git parent.
    // They remain readable, but silently guessing either would rewrite history.
    let blocked: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM issue_design_discussions t JOIN forge_issues i
         ON i.id=t.issue_id JOIN issue_design_versions v ON v.id=t.version_id
         WHERE i.project_id=$1 AND (t.original_x IS NULL OR v.parent_sha IS NULL
           OR i.discussion_locked IS TRUE OR NOT $2
           OR NOT EXISTS(SELECT FROM project_design_bundles b WHERE b.project_id=i.project_id)))",
    )
    .bind(id)
    .bind(lfs)
    .fetch_one(&mut *db)
    .await?;
    ensure!(
        !blocked,
        "design annotations require original coordinates, verified history, unlocked issues and LFS"
    );
    let design:Option<(Vec<u8>,i32,i64)>=sqlx::query_as(
        "SELECT bundle,versions,(SELECT count(*) FROM issue_design_versions v JOIN forge_issues i
            ON i.id=v.issue_id WHERE i.project_id=$1) FROM project_design_bundles WHERE project_id=$1")
        .bind(id).fetch_optional(&mut *db).await?;
    if let Some((bundle, expected, actual)) = design {
        ensure!(
            i64::from(expected) == actual,
            "incomplete design repository after local issue removal"
        );
        snapshot.add("project.design.bundle", bundle)?;
        if lfs {
            let mut rows = sqlx::query_as::<_, (String, Vec<u8>)>(
                "SELECT a.oid,a.content FROM issue_design_actions a
                JOIN forge_issues i ON i.id=a.issue_id WHERE i.project_id=$1 AND a.oid IS NOT NULL",
            )
            .bind(id)
            .fetch(db);
            while let Some((oid, data)) = rows.try_next().await? {
                snapshot.object(&oid, data, 2)?;
            }
        }
    }
    Ok(())
}

async fn uploads(snapshot: &mut Snapshot, db: &mut PgConnection, id: Uuid) -> Result<()> {
    // The portable uploads/ layout has no issue-level ACL. Never flatten
    // internal attachments into regular project uploads during a round trip.
    let restricted: bool=sqlx::query_scalar("SELECT EXISTS(SELECT FROM project_uploads WHERE project_id=$1 AND internal_issue_id IS NOT NULL)")
        .bind(id).fetch_one(&mut *db).await?;
    ensure!(
        !restricted,
        "internal issue attachments require a separate transfer"
    );
    let mut rows=sqlx::query_as::<_,(String,String,i64,Vec<u8>,Vec<u8>)>(
        "SELECT u.secret,u.filename,u.size,u.sha256,coalesce(
            (SELECT string_agg(contents,''::bytea ORDER BY chunk_no) FROM project_upload_chunks WHERE upload_id=u.id),''::bytea)
         FROM project_uploads u WHERE u.project_id=$1 ORDER BY u.id")
         .bind(id).fetch(db);
    while let Some((secret, name, size, digest, data)) = rows.try_next().await? {
        ensure!(
            !name.contains(['/', '\\']) && !matches!(name.as_str(), "" | "." | ".."),
            "invalid upload filename"
        );
        ensure!(
            data.len() as i64 == size && Sha256::digest(&data).as_slice() == digest.as_slice(),
            "corrupt project upload"
        );
        snapshot.add(&format!("uploads/{secret}/{name}"), data)?;
    }
    Ok(())
}

const RELEASES:&str="SELECT jsonb_build_object('project_id',p.api_id,'tag',r.tag_name,
    'name',r.name,'description',r.description,'sha',r.commit_sha,'author_id',a.api_id,
    'created_at',r.created_at,'released_at',r.released_at,'updated_at',r.updated_at,
    'links',ARRAY(SELECT jsonb_build_object('name',l.name,'url',l.url,'link_type',l.link_type,'filepath',l.filepath)
        FROM release_links l WHERE l.release_id=r.id ORDER BY l.id),
    'milestone_releases',ARRAY(SELECT jsonb_build_object('milestone_id',m.id,'milestone',m.data)
        FROM release_milestones x JOIN milestone_details m ON m.id=x.milestone_id AND m.project_id=p.id
        WHERE x.release_id=r.id AND NOT ('milestones'=ANY($2)) ORDER BY m.id))
    FROM project_releases r JOIN forge_projects p ON p.id=r.project_id JOIN accounts a ON a.username=r.author
    WHERE p.id=$1 ORDER BY r.tag_name";

async fn snippets(
    snapshot: &mut Snapshot,
    app: &App,
    db: &mut PgConnection,
    id: Uuid,
) -> Result<()> {
    // Match Snippet#hexdigest. A collision must not silently overwrite a bundle.
    let mut rows=sqlx::query_as::<_,(Uuid,String,String,Value)>("SELECT s.repo_id,s.head,
        s.title||coalesce(s.description,'')||
        to_char(s.created_at AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')||' UTC'||
        to_char(s.updated_at AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')||' UTC',
        jsonb_build_object('id',s.id,'project_id',p.api_id,'title',s.title,'description',s.description,
            'author_id',a.api_id,'created_at',s.created_at,'updated_at',s.updated_at,'file_name',s.file_paths[1],
            'visibility_level',CASE s.visibility WHEN 'public' THEN 20 WHEN 'internal' THEN 10 ELSE 0 END)
        FROM snippets s JOIN forge_projects p ON p.api_id=s.project_id JOIN accounts a ON a.username=s.owner
        WHERE p.id=$1 ORDER BY s.id").bind(id).fetch(db);
    let mut data = Vec::new();
    while let Some((repo_id, expected, identity, mut row)) = rows.try_next().await? {
        let repo = Repo::for_import(
            repo_id,
            app.repos.join(format!("{repo_id}.git")),
            String::new(),
        );
        let _guard =
            crate::v4::snippets::repository_lock(&repo, false).map_err(|e| anyhow::anyhow!(e.1))?;
        let head = repo
            .output(&["rev-parse", "--verify", "refs/heads/main"], 80)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?
            .context("missing snippet branch")?;
        ensure!(
            std::str::from_utf8(&head)?.trim() == expected,
            "snippet changed during export"
        );
        let filename = row["file_name"]
            .as_str()
            .context("missing snippet filename")?;
        let content = repo
            .output(
                &["cat-file", "blob", &format!("{expected}:{filename}")],
                2 * 1024 * 1024,
            )
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?
            .context("cannot read snippet file")?;
        row["content"] = Value::String(String::from_utf8(content)?);
        row["notes"] = json!([]);
        row["award_emoji"] = json!([]);
        let bytes = bundle(&repo).await?.context("missing snippet bundle")?;
        snapshot.add(
            &format!("snippets/{:x}.bundle", Sha256::digest(identity.as_bytes())),
            bytes,
        )?;
        line(&mut data, &row)?;
    }
    if !data.is_empty() {
        snapshot.add("tree/project/snippets.ndjson", data)?;
    }
    Ok(())
}

const MEMBERS:&str="SELECT jsonb_build_object('id',a.api_id,'source_type','Project','source_id',p.api_id,
    'access_level',forge_project_member_level(m.role),'expires_at',m.expires_at,'created_at',m.created_at,
    'user_id',a.api_id,'user',jsonb_build_object('id',a.api_id,'username',a.username,'name',coalesce(a.display_name,a.username)))
    FROM members m JOIN accounts a ON m.username=a.username JOIN forge_projects p ON p.id=m.project_id
    WHERE p.id=$1 ORDER BY a.api_id";
const LABELS:&str="SELECT jsonb_build_object('id',l.id,'project_id',p.api_id,'title',l.name,'type','ProjectLabel',
    'color',l.color,'description',l.description,'priority',l.priority,'archived',l.archived)
    FROM project_labels l JOIN forge_projects p ON p.id=l.project_id WHERE p.id=$1 ORDER BY l.id";
const REVIEWS:&str="SELECT r.id,r.source_branch,r.target_branch,jsonb_build_object(
    'id',r.api_id,'iid',r.iid,'source_project_id',coalesce(s.api_id,p.api_id),'target_project_id',p.api_id,
    'author_id',r.author_id,'title',r.title,'description',r.description,'source_branch',r.source_branch,
    'target_branch',r.target_branch,'squash',r.squash,'created_at',r.created_at,'updated_at',x.updated_at,
    'merge_params',jsonb_build_object('force_remove_source_branch',r.remove_source_branch),'assignee_id',r.assignee_id,
    'notes',ARRAY(SELECT jsonb_build_object('id',n.id,'project_id',p.api_id,'noteable_type','MergeRequest',
        'noteable_id',r.api_id,'author_id',a.api_id,'created_at',n.created_at,'updated_at',n.updated_at,
        'system',false,'note',n.body,'discussion_id',coalesce(n.thread_id,n.imported_discussion_id),'position',n.position,
        'type',CASE WHEN n.position IS NOT NULL THEN 'DiffNote' WHEN n.thread_id IS NOT NULL THEN 'DiscussionNote' END)
        FROM review_comments n JOIN accounts a ON a.username=n.author WHERE n.review_id=r.id ORDER BY n.id))
    FROM review_details r JOIN forge_projects p ON p.id=r.project_id JOIN reviews x ON x.id=r.id
    LEFT JOIN review_sources f ON f.review_id=r.id LEFT JOIN forge_projects s ON s.id=f.source_project_id
    WHERE p.id=$1 ORDER BY r.iid";

fn line(buffer: &mut Vec<u8>, row: &Value) -> Result<()> {
    let start = buffer.len();
    serde_json::to_writer(&mut *buffer, row)?;
    buffer.push(b'\n');
    ensure!(
        buffer.len() - start <= 1024 * 1024 && buffer.len() <= 32 * 1024 * 1024,
        "relation exceeds portable import limits"
    );
    Ok(())
}

async fn merge_requests(app: &App, db: &mut PgConnection, repo: &Repo) -> Result<Vec<u8>> {
    let mut data = Vec::new();
    let mut rows = sqlx::query_as::<_, (Uuid, String, String, Value)>(REVIEWS)
        .bind(repo.id)
        .fetch(db);
    while let Some((id, source, target, mut row)) = rows.try_next().await? {
        let status = reviews::status(&app.db, repo, id, &source, &target)
            .await
            .map_err(|e| anyhow::anyhow!(e.1))?;
        row["state"] = json!(if status.state == "open" {
            "opened"
        } else {
            status.state
        });
        if let Some(refs) = status.revisions {
            row["source_branch_sha"] = json!(refs.head);
            row["target_branch_sha"] = json!(refs.base);
            row["merge_request_diff"] =
                json!({"head_commit_sha":refs.head,"start_commit_sha":refs.base});
        }
        row["merge_commit_sha"] = json!(status.merge_sha);
        row["squash_commit_sha"] = json!(status.squash_sha);
        line(&mut data, &row)?;
    }
    Ok(data)
}

pub(super) async fn generate(
    app: &App,
    project: Uuid,
    description: Option<&str>,
    excluded: &[String],
) -> Result<Vec<u8>> {
    let include = |key: &str| !excluded.iter().any(|e| e == key);
    let mut snapshot = Snapshot::default();
    let repo = Repo::authorized(app, String::new(), project, Permission::Read)
        .map_err(|e| anyhow::anyhow!(e.1))?;
    if let Some(bytes) = bundle(&repo).await? {
        if include("lfs_objects") {
            snapshot = repository_lfs(snapshot, &repo.path, &bytes).await?;
        }
        snapshot.add("project.bundle", bytes)?;
    }
    let wiki = crate::v4::wiki::storage::path(&app.repos, project);
    if include("wiki_repository") && wiki.join("HEAD").is_file() {
        let wiki = Repo::for_import(project, wiki, String::new());
        if let Some(bytes) = bundle(&wiki).await? {
            snapshot.add("project.wiki.bundle", bytes)?;
        }
    }
    let mut tx = app.db.begin().await?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        .execute(&mut *tx)
        .await?;
    let metadata:Value=sqlx::query_scalar("SELECT jsonb_build_object(
        'id',api_id,'name',coalesce(display_name,name),'path',name,'description',coalesce($2,description),
        'created_at',created_at,'archived',archived,'visibility_level',CASE visibility WHEN 'public' THEN 20
            WHEN 'internal' THEN 10 ELSE 0 END,'default_branch',default_branch)
        FROM forge_projects WHERE id=$1 AND ready").bind(project).bind(description).fetch_one(&mut *tx).await?;
    protected_refs(&mut snapshot, &repo, &metadata["id"], excluded).await?;
    snapshot.add("tree/project.json", serde_json::to_vec(&metadata)?)?;
    snapshot.add("VERSION", b"0.2.4".to_vec())?;
    let revision = serde_json::to_value(crate::v4::instance_metadata::metadata())?;
    snapshot.add(
        "GITLAB_VERSION",
        revision["version"]
            .as_str()
            .unwrap_or_default()
            .as_bytes()
            .to_vec(),
    )?;
    snapshot.add(
        "GITLAB_REVISION",
        revision["revision"]
            .as_str()
            .unwrap_or_default()
            .as_bytes()
            .to_vec(),
    )?;
    let mut high = json!({});
    for (name, query) in [
        ("issues", include_str!("issues.sql")),
        (
            "milestones",
            "SELECT data FROM milestone_details WHERE project_id=$1 ORDER BY iid",
        ),
        ("labels", LABELS),
        ("releases", RELEASES),
        ("project_members", MEMBERS),
        (
            "project_feature",
            "SELECT jsonb_build_object('project_id',api_id,'snippets_access_level',
            CASE snippets_access_level WHEN 'enabled' THEN 20 WHEN 'private' THEN 10 ELSE 0 END,'wiki_access_level',
            CASE wiki_access_level WHEN 'enabled' THEN 20 WHEN 'private' THEN 10 ELSE 0 END)
            FROM forge_projects WHERE id=$1",
        ),
    ] {
        if !include(name) {
            continue;
        }
        let mut data = Vec::new();
        let mut rows = sqlx::query_scalar::<_, Value>(query).bind(project);
        if matches!(name,"issues"|"releases") {
            rows = rows.bind(excluded);
        }
        let mut rows = rows.fetch(&mut *tx);
        let mut count = 0;
        while let Some(row) = rows.try_next().await? {
            count += 1;
            ensure!(count <= 50000, "relation row limit exceeded");
            line(&mut data, &row)?;
            if row["iid"].is_number() {
                high[name] = row["iid"].clone();
            }
        }
        if !data.is_empty() {
            snapshot.add(&format!("tree/project/{name}.ndjson"), data)?;
        }
    }
    if include("snippets") {
        snippets(&mut snapshot, app, &mut tx, project).await?;
    }
    if include("issues") {
        designs(&mut snapshot, &mut tx, project, include("lfs_objects")).await?;
        let max:Option<i64>=sqlx::query_scalar("SELECT max(d.iid) FROM issue_designs d JOIN forge_issues i ON i.id=d.issue_id WHERE i.project_id=$1").bind(project).fetch_one(&mut *tx).await?;
        if let Some(max) = max {
            high["design_management_designs"] = json!(max);
        }
    }
    if include("merge_requests") {
        let data = merge_requests(app, &mut tx, &repo).await?;
        if !data.is_empty() {
            snapshot.add("tree/project/merge_requests.ndjson", data)?;
        }
    }
    if include("uploads") {
        uploads(&mut snapshot, &mut tx, project).await?;
    }
    snapshot.add("max_iids.json", serde_json::to_vec(&high)?)?;
    tx.commit().await?;
    tokio::task::spawn_blocking(move || snapshot.finish()).await?
}
