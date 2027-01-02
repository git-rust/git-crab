pub(crate) mod pages;
pub(super) mod write;

use super::{Pagination, Project, bad_request, readable_repository};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    protection::branches::{self, Change, Policy},
    repository::{LIST_LIMIT, Repo},
};
use axum::{
    extract::{FromRequest, OriginalUri, Path, Query, Request, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, SecondsFormat};
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
};

#[derive(Deserialize)]
pub(super) struct RefQuery {
    #[serde(flatten)]
    pagination: Pagination,
    search: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
}

struct Reference {
    name: String,
    oid: String,
    kind: String,
}

async fn references(
    repo: &Repo,
    prefix: &str,
    sort: &str,
    search: Option<&str>,
) -> WebResult<Vec<Reference>> {
    Ok(dated_references(repo, prefix, sort, search)
        .await?
        .into_iter()
        .map(|(reference, _)| reference)
        .collect())
}

async fn dated_references(
    repo: &Repo,
    prefix: &str,
    sort: &str,
    search: Option<&str>,
) -> WebResult<Vec<(Reference, i64)>> {
    // Ref names cannot contain LF or NUL. Messages and filenames are never parsed as lines here.
    let raw = repo
        .read(
            &[
                "for-each-ref",
                "--sort=refname",
                &format!("--sort={sort}"),
                "--format=%(refname)%00%(objectname)%00%(objecttype)%00%(creatordate:unix)",
                prefix,
            ],
            LIST_LIMIT,
        )
        .await?;
    let mut result = Vec::new();
    for line in raw.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
        let mut fields = line.split(|b| *b == 0);
        let field = |data: Option<&[u8]>| {
            data.map(|v| String::from_utf8_lossy(v).into_owned())
                .ok_or_else(|| internal("invalid ref record"))
        };
        let full = field(fields.next())?;
        let name = full
            .strip_prefix(prefix)
            .ok_or_else(|| internal("unexpected ref namespace"))?
            .to_owned();
        let reference = Reference {
            name,
            oid: field(fields.next())?,
            kind: field(fields.next())?,
        };
        let updated = field(fields.next())?;
        // Tags may point to a blob, which has no creation date.
        let timestamp = if updated.is_empty() {
            0
        } else {
            updated.parse().map_err(internal)?
        };
        result.push((reference, timestamp));
    }
    if let Some(term) = search.filter(|term| !term.is_empty()) {
        if term.len() > 1024 {
            return Err(bad_request("Reference filter is too long"));
        }
        let pattern = regex::escape(term)
            .replacen(r"\^", "^", 1)
            .replace(r"\*", ".*?")
            .replacen(r"\$", "$", 1);
        let matcher = RegexBuilder::new(&pattern)
            .case_insensitive(true)
            .build()
            .map_err(|_| bad_request("Invalid reference filter"))?;
        result.retain(|(reference, _)| matcher.is_match(&reference.name));
        if !term.contains(['*', '^', '$'])
            && let Some(index) = result
                .iter()
                .position(|(reference, _)| reference.name.to_lowercase() == term.to_lowercase())
        {
            let exact = result.remove(index);
            result.insert(0, exact);
        }
    }
    Ok(result)
}

fn branch_sort(sort: &str) -> WebResult<&'static str> {
    match sort {
        "name_asc" => Ok("refname"),
        "updated_asc" => Ok("committerdate"),
        "updated_desc" => Ok("-committerdate"),
        _ => Err(bad_request("Unknown sort order")),
    }
}

pub(super) const COMMIT_FORMAT: &str =
    "--format=%H%x00%P%x00%s%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B";

pub(super) async fn last_path_commit(
    repo: &Repo,
    tip: &str,
    path: &str,
) -> WebResult<Option<String>> {
    let mut args = vec![
        "--literal-pathspecs",
        "log",
        "-1",
        "--no-show-signature",
        "--format=%H",
        tip,
        "--",
    ];
    if !path.is_empty() {
        args.push(path);
    }
    let raw = repo.read(&args, 128).await?;
    let id = std::str::from_utf8(&raw).map_err(internal)?.trim();
    Ok((!id.is_empty()).then(|| id.to_owned()))
}

pub(crate) async fn commits(repo: &Repo, ids: &[String]) -> WebResult<HashMap<String, Value>> {
    if ids.is_empty() {
        return Ok(HashMap::new());
    }
    let mut args = vec![
        "log",
        "--no-walk=unsorted",
        "--no-show-signature",
        "-z",
        COMMIT_FORMAT,
    ];
    args.extend(ids.iter().map(String::as_str));
    args.push("--");
    let raw = repo.read(&args, LIST_LIMIT).await?;
    let mut result = HashMap::new();
    decode_commits(&raw, repo.project_url.as_ref(), |id, row| {
        result.insert(id.to_owned(), row);
    })?;
    Ok(result)
}

pub(super) async fn range_commits(repo: &Repo, from: &str, to: &str) -> WebResult<Vec<Value>> {
    const MAX_COMMITS: usize = 4096;
    let range = format!("{from}..{to}");
    let limit = format!("--max-count={}", MAX_COMMITS + 1);
    let raw = repo
        .read(
            &[
                "log",
                "--reverse",
                "--topo-order",
                "--no-show-signature",
                "-z",
                COMMIT_FORMAT,
                &limit,
                &range,
                "--",
            ],
            LIST_LIMIT,
        )
        .await?;
    let mut items = Vec::new();
    decode_commits(&raw, repo.project_url.as_ref(), |_, row| items.push(row))?;
    if items.len() > MAX_COMMITS {
        return Err(crate::access::WebError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Comparison exceeds 4096 commits",
        ));
    }
    Ok(items)
}

pub(super) fn decode_commits(
    raw: &[u8],
    project_url: Option<&url::Url>,
    mut emit: impl FnMut(&str, Value),
) -> WebResult<()> {
    if raw.is_empty() {
        return Ok(());
    }
    let fields: Vec<_> = raw
        .strip_suffix(&[0])
        .unwrap_or(raw)
        .split(|b| *b == 0)
        .collect();
    let (chunks, rest) = fields.as_chunks::<10>();
    if !rest.is_empty() {
        return Err(internal("invalid commit record"));
    }
    for record in chunks {
        let f = record.map(String::from_utf8_lossy);
        let [
            id,
            parents,
            title,
            author,
            email,
            authored,
            committer,
            committer_email,
            date,
            message,
        ] = &f;
        let short = id.get(..8).ok_or_else(|| internal("invalid commit id"))?;
        let authored = gitlab_timestamp(authored);
        let date = gitlab_timestamp(date);
        let mut commit = json!({"id":id,"short_id":short,"title":title,"message":message,
        "author_name":author,"author_email":email,"authored_date":authored,"committer_name":committer,
        "committer_email":committer_email,"committed_date":date,"created_at":date,"trailers":{},"extended_trailers":{},"parent_ids":parents.split_whitespace().collect::<Vec<_>>()});
        if let Some(base) = project_url {
            commit["web_url"] = format!("{base}/-/commit/{id}").into();
        }
        emit(id, commit);
    }
    Ok(())
}

fn gitlab_timestamp(timestamp: &str) -> String {
    DateTime::parse_from_rfc3339(timestamp)
        .map(|date| date.to_rfc3339_opts(SecondsFormat::Millis, false))
        .unwrap_or_else(|_| timestamp.to_owned())
}

#[derive(Serialize)]
struct Branch {
    name: String,
    commit: Arc<Value>,
    default: bool,
    merged: bool,
    protected: bool,
    can_push: bool,
    developers_can_push: bool,
    developers_can_merge: bool,
    web_url: String,
}

#[derive(Serialize)]
struct Tag {
    release: Option<Value>,
    name: String,
    target: String,
    commit: Option<Arc<Value>>,
    message: Option<String>,
    created_at: Option<String>,
    protected: bool,
}

// Several ref names can point to one commit with a large message.
async fn shared_commits(repo: &Repo, ids: &[String]) -> WebResult<HashMap<String, Arc<Value>>> {
    Ok(commits(repo, ids)
        .await?
        .into_iter()
        .map(|(id, value)| (id, Arc::new(value)))
        .collect())
}

// A second name for the default tip is not a merged branch.
async fn merged_branches(repo: &Repo, head: &str) -> WebResult<Vec<Reference>> {
    let merged = repo
        .read(
            &[
                "for-each-ref",
                &format!("--merged={head}"),
                "--format=%(objectname) %(refname)",
                "refs/heads/",
            ],
            LIST_LIMIT,
        )
        .await?;
    Ok(merged
        .split(|b| *b == b'\n')
        .filter_map(|line| {
            let (oid, name) = std::str::from_utf8(line).ok()?.split_once(" refs/heads/")?;
            (oid != head).then(|| Reference {
                oid: oid.to_owned(),
                name: name.to_owned(),
                kind: "commit".into(),
            })
        })
        .collect())
}

async fn branch_values(
    repo: &Repo,
    project: &Project,
    items: Vec<Reference>,
) -> WebResult<Vec<Branch>> {
    if items.is_empty() {
        return Ok(Vec::new());
    }
    let path = repo.path.clone();
    let rules = tokio::task::spawn_blocking(move || Policy::load(&path))
        .await
        .map_err(internal)?
        .map_err(internal)?;
    let ids = items
        .iter()
        .map(|item| item.oid.clone())
        .collect::<Vec<_>>();
    let metadata = shared_commits(repo, &ids).await?;
    let default = repo
        .commit(Some(&format!("refs/heads/{}", project.default_branch)))
        .await;
    let default = match default {
        Ok(sha) => sha,
        Err(crate::access::WebError(StatusCode::NOT_FOUND, _)) => None,
        Err(other) => return Err(other),
    };
    let mut ancestors = HashSet::new();
    if let (Some(head), [item]) = (&default, items.as_slice()) {
        if item.oid != *head
            && repo
                .output(&["merge-base", "--is-ancestor", &item.oid, head], 64)
                .await?
                .is_some()
        {
            ancestors.insert(item.oid.clone());
        }
    } else if let Some(head) = &default {
        ancestors.extend(
            merged_branches(repo, head)
                .await?
                .into_iter()
                .map(|item| item.oid),
        );
    }
    items
        .into_iter()
        .map(|item| {
            let (developers_can_push, developers_can_merge) =
                rules.developer_rules(item.name.as_bytes());
            let mut url = repo
                .project_url
                .clone()
                .ok_or_else(|| internal("missing project URL"))?;
            url.path_segments_mut()
                .map_err(|_| internal("invalid project URL"))?
                .extend(["-", "tree"])
                .extend(item.name.split('/'));
            let protected = rules.matches(item.name.as_bytes());
            let can_push = rules.can_push(item.name.as_bytes(), repo.permission.level());
            let commit = metadata
                .get(&item.oid)
                .ok_or_else(|| internal("branch commit is missing"))?;
            Ok(Branch {
                default: item.name == project.default_branch,
                name: item.name,
                commit: Arc::clone(commit),
                merged: ancestors.contains(&item.oid),
                protected,
                can_push,
                developers_can_push,
                developers_can_merge,
                web_url: url.into(),
            })
        })
        .collect()
}

pub(super) async fn branches(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<RefQuery>,
) -> WebResult<Response> {
    let (project, repo) = readable_repository(&app, &headers, &id)
        .await
        .map_err(super::project_error)?;
    let page = match q.pagination.validate() {
        Ok(page) => page,
        Err(crate::access::WebError(StatusCode::BAD_REQUEST, _))
            if q.pagination.page.as_ref().is_some_and(|value| {
                value.trim().parse::<i64>().is_ok_and(|number| number < 1)
            }) =>
        {
            return Ok(super::parameter_error("page does not have a valid value").into_response());
        }
        Err(crate::access::WebError(StatusCode::BAD_REQUEST, "Invalid per_page")) => {
            return Ok(super::parameter_error("per_page is invalid").into_response());
        }
        Err(error) => return Err(error),
    };
    let sort = branch_sort(q.sort.as_deref().unwrap_or("name_asc"))?;
    let items = references(&repo, "refs/heads/", sort, q.search.as_deref()).await?;
    let total = items.len() as u64;
    let uri = super::repository_page_uri(&uri, &id, None, &[])?;
    page.response(
        &app.origin,
        &uri,
        branch_values(&repo, &project, page.slice(items)).await?,
        total,
    )
}

const MAX_REF_NAME_BYTES: usize = 1024;

async fn one(repo: &Repo, prefix: &str, name: &str) -> WebResult<Reference> {
    if name.is_empty() || name.len() > MAX_REF_NAME_BYTES || name.contains('\0') {
        return Err(missing());
    }
    let exact = format!("{prefix}{name}");
    // --verify requires a literal, complete ref and never expands glob patterns.
    let oid = repo
        .read(&["show-ref", "--verify", "--hash", "--", &exact], 128)
        .await?;
    let oid = String::from_utf8_lossy(&oid).trim().to_owned();
    let kind = if prefix == "refs/heads/" {
        "commit".to_owned()
    } else {
        let raw = repo.read(&["cat-file", "-t", &oid], 64).await?;
        String::from_utf8_lossy(&raw).trim().to_owned()
    };
    Ok(Reference {
        name: name.to_owned(),
        oid,
        kind,
    })
}

pub(super) async fn branch(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<Response> {
    let actor = super::viewer(&app, &headers).await?;
    let (project, repo) = match super::readable_project(&app, &actor, &id, true).await {
        Ok(project) => super::open_repository(&app, actor, project)?,
        Err(denied) if denied.0 == StatusCode::FORBIDDEN && !actor.is_empty() => {
            // CE grants read_code to Planner. Limit this additional read to a live
            // grant in the project's own hierarchy. A share also sets group_level.
            const INHERITED_PLANNER: &str = "FROM project_membership p
                JOIN namespaces n ON n.id=p.namespace_id AND n.kind='group'
                JOIN forge_projects t ON t.id=p.id AND t.repository_access_level='enabled'
                    AND p.visibility='private' AND p.group_level=15 AND p.direct_level IS NULL
                    AND EXISTS (SELECT FROM group_members m WHERE m.username=p.actor
                        AND m.namespace_id=ANY(n.traversal_ids) AND m.access_level=15
                        AND forge_membership_active(m.expires_at))";
            let project = match super::find_from(&app, &actor, &id, INHERITED_PLANNER).await {
                Err(e) if e.0 == StatusCode::NOT_FOUND => return Err(denied),
                result => result?,
            };
            let mut repo = Repo::authorized(&app, actor, project.id, Permission::Read)?;
            let path = format!("{}/{}", project.owner, project.name);
            repo.project_url = Some(app.origin.join(&path).map_err(internal)?);
            (project, repo)
        }
        Err(error) => return Err(super::project_not_found(error)),
    };
    let item = one(&repo, "refs/heads/", &name).await;
    // A stored ref already passed Git's format rules, but CE also reserves some names.
    let check_name = match &item {
        Ok(_) => name == "HEAD" || name.starts_with('-') || name.starts_with("refs/"),
        Err(error) => error.0 == StatusCode::NOT_FOUND && name.len() <= MAX_REF_NAME_BYTES,
    };
    if check_name {
        write::new_name(&repo, "refs/heads/", &name)
            .await
            .map_err(|error| match error.0 {
                StatusCode::BAD_REQUEST => bad_request("The branch refname is invalid"),
                _ => error,
            })?;
    }
    let item = item.map_err(|error| super::not_found_as(error, "404 Branch Not Found"))?;
    super::json::response(&branch_values(&repo, &project, vec![item]).await?.remove(0))
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct LegacyProtection {
    #[serde(default, deserialize_with = "super::optional_boolean")]
    developers_can_push: Option<bool>,
    #[serde(default, deserialize_with = "super::optional_boolean")]
    developers_can_merge: Option<bool>,
}

pub(super) async fn protect(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
    Query(query): Query<LegacyProtection>,
    request: Request,
) -> WebResult<Response> {
    let (parts, body) = request.into_parts();
    let invalid = || bad_request("Invalid branch protection parameters");
    let bytes = axum::body::to_bytes(body, 8192)
        .await
        .map_err(|_| invalid())?;
    let data = if bytes.is_empty() {
        LegacyProtection::default()
    } else {
        super::input::Input::<LegacyProtection>::from_request(
            Request::from_parts(parts, bytes.into()),
            &app,
        )
        .await
        .map_err(|_| invalid())?
        .0
    };
    if query.developers_can_push.is_some() && data.developers_can_push.is_some()
        || query.developers_can_merge.is_some() && data.developers_can_merge.is_some()
    {
        return Err(invalid());
    }
    change_protection(
        &app,
        &headers,
        &id,
        name,
        Change::LegacyProtect {
            developers_can_push: data.developers_can_push.or(query.developers_can_push),
            developers_can_merge: data.developers_can_merge.or(query.developers_can_merge),
        },
    )
    .await
}

pub(super) async fn unprotect(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<Response> {
    change_protection(&app, &headers, &id, name, Change::LegacyUnprotect).await
}

async fn change_protection(
    app: &App,
    headers: &HeaderMap,
    id: &str,
    name: String,
    change: Change,
) -> WebResult<Response> {
    let (project, repo, digest) = write::writable(app, headers, id).await?;
    let mut tx = app.db.begin().await.map_err(internal)?;
    let granted =
        crate::push_access::lock_membership(&mut tx, repo.id, &repo.actor, repo.permission).await?;
    if granted < crate::access::Permission::Maintain {
        return Err(super::issues::forbidden());
    }
    crate::access::lock_token(&mut tx, &repo.actor, &digest).await?;
    super::lifecycle::writable(&mut tx, repo.id).await?;
    branches::change(&repo, name.clone(), change).await?;
    tx.commit().await.map_err(internal)?;
    let item = one(&repo, "refs/heads/", &name).await?;
    super::json::response(&branch_values(&repo, &project, vec![item]).await?.remove(0))
}

pub(super) async fn branch_exists(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<StatusCode> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    one(&repo, "refs/heads/", &name).await?;
    Ok(StatusCode::NO_CONTENT)
}

async fn tag_values(app: &App, repo: &Repo, items: Vec<Reference>) -> WebResult<Vec<Tag>> {
    let path = repo.path.clone();
    let policy = tokio::task::spawn_blocking(move || crate::protection::tags::Policy::load(&path))
        .await
        .map_err(internal)?
        .map_err(internal)?;
    let mut remaining = LIST_LIMIT as usize;
    let mut rows = Vec::new();
    let mut ids = Vec::new();
    for item in items {
        let (commit, message, date) = if item.kind == "tag" {
            let raw = repo
                .read(&["cat-file", "tag", &item.oid], LIST_LIMIT)
                .await?;
            let sep = raw
                .windows(2)
                .position(|pair| pair == b"\n\n")
                .ok_or_else(|| internal("invalid tag object"))?;
            let message = String::from_utf8_lossy(&raw[sep + 2..])
                .trim_end_matches('\n')
                .to_string();
            remaining = remaining
                .checked_sub(message.len())
                .ok_or_else(super::json::limit)?;
            let commit = repo
                .output(
                    &["rev-parse", "--verify", &format!("{}^{{commit}}", item.oid)],
                    128,
                )
                .await?
                .map(|v| String::from_utf8_lossy(&v).trim().to_owned());
            let date = git_tag_date(&raw[..sep]);
            (commit, Some(message), date)
        } else {
            (
                (item.kind == "commit").then(|| item.oid.clone()),
                None,
                None,
            )
        };
        if let Some(id) = &commit {
            ids.push(id.clone());
        }
        rows.push((item, commit, message, date));
    }
    let metadata = shared_commits(repo, &ids).await?;
    let names: Vec<_> = rows.iter().map(|(r, _, _, _)| r.name.as_str()).collect();
    let releases: Vec<(String,String)> = sqlx::query_as(
        "SELECT tag_name,description FROM project_releases WHERE project_id=$1 AND tag_name=ANY($2)")
        .bind(repo.id).bind(&names).fetch_all(&app.db).await.map_err(internal)?;
    let mut descriptions: HashMap<_, _> = releases.into_iter().collect();
    Ok(rows
        .into_iter()
        .map(|(item, commit, message, created_at)| Tag {
            protected: policy.matches(item.name.as_bytes()),
            release: descriptions
                .remove(&item.name)
                .map(|description| json!({"tag_name": &item.name,"description":description})),
            name: item.name,
            target: item.oid,
            commit: commit.as_ref().and_then(|id| metadata.get(id)).cloned(),
            message,
            created_at,
        })
        .collect())
}

fn git_tag_date(header: &[u8]) -> Option<String> {
    let line = header
        .split(|b| *b == b'\n')
        .find_map(|l| l.strip_prefix(b"tagger "))?;
    let text = std::str::from_utf8(line).ok()?;
    let mut fields = text.rsplit(' ');
    let _offset = fields.next()?;
    let seconds = fields.next()?.parse::<i64>().ok()?;
    chrono::DateTime::from_timestamp(seconds, 0).map(|dt| dt.to_rfc3339())
}

async fn read_tags(app: &App, repo: &Repo, items: Vec<Reference>) -> WebResult<Vec<Tag>> {
    let mut tags = tag_values(app, repo, items).await?;
    // CE exposes an empty message for lightweight tags. Keep the absent
    // annotation in the shared representation used by web pages.
    for tag in &mut tags {
        tag.message.get_or_insert_default();
    }
    Ok(tags)
}

pub(super) async fn tags(
    State(app): State<App>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<RefQuery>,
) -> WebResult<Response> {
    let (_, repo) = super::readable_repository_for_content(&app, &headers, &id).await?;
    let page = q.pagination.validate()?;
    let field = match q.order_by.as_deref().unwrap_or("updated") {
        "updated" => "creatordate",
        "name" => "refname",
        "version" => "version:refname",
        _ => return Err(bad_request("Invalid tag order_by")),
    };
    let sort = match q.sort.as_deref().unwrap_or("desc") {
        "asc" => field.to_string(),
        "desc" => format!("-{field}"),
        _ => return Err(bad_request("Invalid tag sort")),
    };
    let items = references(&repo, "refs/tags/", &sort, q.search.as_deref()).await?;
    let total = items.len() as u64;
    page.response(
        &app.origin,
        &uri,
        read_tags(&app, &repo, page.slice(items)).await?,
        total,
    )
}

pub(super) async fn tag(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<Response> {
    let (_, repo) = super::readable_repository_for_content(&app, &headers, &id).await?;
    let item = one(&repo, "refs/tags/", &name).await?;
    super::json::response(&read_tags(&app, &repo, vec![item]).await?.remove(0))
}

pub(super) async fn tag_signature(
    State(app): State<App>,
    headers: HeaderMap,
    Path((id, name)): Path<(String, String)>,
) -> WebResult<Response> {
    let (_, repo) = super::readable_repository_for_content(&app, &headers, &id).await?;
    let item = one(&repo, "refs/tags/", &name).await?;
    if item.kind == "tag" {
        let raw = repo
            .read(&["cat-file", "tag", &item.oid], LIST_LIMIT)
            .await?;
        if raw.split(|b| *b == b'\n').any(|line| {
            matches!(
                line,
                b"-----BEGIN SSH SIGNATURE-----"
                    | b"-----BEGIN PGP SIGNATURE-----"
                    | b"-----BEGIN PGP MESSAGE-----"
                    | b"-----BEGIN SIGNED MESSAGE-----"
            )
        }) {
            return Err(crate::access::WebError(
                StatusCode::NOT_IMPLEMENTED,
                "Tag signature verification is not supported",
            ));
        }
    }
    Err(super::commit_signature::signature_missing())
}
