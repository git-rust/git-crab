use super::{reference_type, resolve_commit_prefix, stock_shell};
use crate::{
    App,
    access::{WebResult, internal, missing},
    repository::{LIST_LIMIT, Repo},
    v4::{Project, refs, tree},
    web::escape,
};
use axum::{
    Json,
    http::{Uri, header},
    response::{IntoResponse, Response},
};
use chrono::{DateTime, Datelike};
use serde::Serialize;
use serde_json::Value;
use std::collections::{HashMap, HashSet};

const LIMIT: usize = 650;

#[derive(Serialize)]
struct Author<'a> {
    name: &'a str,
    email: &'a str,
    icon: &'static str,
}

#[derive(Serialize)]
struct Node<'a> {
    id: &'a str,
    author: Author<'a>,
    date: &'a str,
    message: &'a str,
    refs: &'a str,
    parents: Vec<(&'a str, usize)>,
    time: usize,
    space: usize,
}

async fn labels(repo: &Repo) -> WebResult<HashMap<String, String>> {
    let bytes = repo
        .read(
            &[
                "for-each-ref",
                "--format=%(objectname) %(*objectname) %(refname)",
                "refs/heads/",
                "refs/tags/",
            ],
            LIST_LIMIT,
        )
        .await?;
    let mut labels = HashMap::<String, String>::new();
    for line in String::from_utf8_lossy(&bytes).lines() {
        let mut fields = line.split(' ');
        let (Some(oid), Some(peeled), Some(full)) = (fields.next(), fields.next(), fields.next())
        else {
            return Err(internal("Malformed graph reference"));
        };
        let Some(name) = full
            .strip_prefix("refs/heads/")
            .or_else(|| full.strip_prefix("refs/tags/"))
        else {
            continue;
        };
        let id = if peeled.is_empty() { oid } else { peeled };
        let names = labels.entry(id.to_owned()).or_default();
        if !names.is_empty() {
            names.push(' ');
        }
        names.push_str(name);
    }
    Ok(labels)
}

#[derive(Serialize)]
struct Graph<'a> {
    days: Vec<(u32, String, i32)>,
    commits: Vec<Node<'a>>,
}

fn layout<'a>(rows: &'a [Value], labels: &'a HashMap<String, String>) -> WebResult<Graph<'a>> {
    let mut days = Vec::with_capacity(rows.len());
    let mut commits = Vec::with_capacity(rows.len());
    let visible: HashSet<_> = rows.iter().filter_map(|row| row["id"].as_str()).collect();
    let mut lanes = HashMap::new();
    let mut occupied = HashSet::new();
    for (time, row) in rows.iter().enumerate() {
        let text = |key: &str| {
            row[key]
                .as_str()
                .ok_or_else(|| internal("Malformed graph commit"))
        };
        let id = text("id")?;
        let date = text("committed_date")?;
        let stamp = DateTime::parse_from_rfc3339(date).map_err(internal)?;
        days.push((stamp.day(), stamp.format("%b").to_string(), stamp.year()));
        // In topological order every child precedes its parents. Keep the first
        // parent in its child's lane and reserve other lanes until their next commit.
        let space = lanes.remove(id).unwrap_or_else(|| free_lane(&occupied));
        occupied.remove(&space);
        let mut parents = Vec::new();
        for parent in row["parent_ids"]
            .as_array()
            .ok_or_else(|| internal("Missing graph parents"))?
            .iter()
            .filter_map(Value::as_str)
            .filter(|id| visible.contains(id))
        {
            let lane = *lanes.entry(parent).or_insert_with(|| {
                let lane = if parents.is_empty() {
                    space
                } else {
                    free_lane(&occupied)
                };
                occupied.insert(lane);
                lane
            });
            parents.push((parent, lane.max(space)));
        }
        commits.push(Node {
            id,
            time,
            space,
            date,
            parents,
            author: Author {
                name: text("author_name")?,
                email: text("author_email")?,
                icon: stock_shell::NO_AVATAR,
            },
            message: text("message")?,
            refs: labels.get(id).map_or("", String::as_str),
        });
    }
    Ok(Graph { days, commits })
}

fn free_lane(occupied: &HashSet<usize>) -> usize {
    let mut lane = 1;
    while occupied.contains(&lane) {
        lane += 2;
    }
    lane
}

async fn data(repo: &Repo, sha: &str, filtered: bool) -> WebResult<Response> {
    let limit = format!("--max-count={LIMIT}");
    let mut args = vec![
        "log",
        "--topo-order",
        "--no-show-signature",
        "-z",
        refs::COMMIT_FORMAT,
        &limit,
    ];
    let date = repo
        .read(
            &[
                "show",
                "-s",
                "--no-show-signature",
                "--format=%ct",
                sha,
                "--",
            ],
            64,
        )
        .await?;
    let stamp = std::str::from_utf8(&date)
        .map_err(internal)?
        .trim()
        .parse::<i64>()
        .map_err(internal)?;
    // CE Network::Graph filters all visible branches and tags by commit date.
    // Commits on other branches at the same second are part of the window.
    let window = if filtered {
        format!("--until=@{stamp}")
    } else {
        let since = format!("--since=@{}", stamp.saturating_add(1));
        let count = repo
            .read(
                &["rev-list", "--count", "--branches", "--tags", &since, "--"],
                64,
            )
            .await?;
        let offset = std::str::from_utf8(&count)
            .map_err(internal)?
            .trim()
            .parse::<usize>()
            .map_err(internal)?;
        format!("--skip={}", offset.saturating_sub(LIMIT / 2))
    };
    args.extend(["--branches", "--tags", &window, "--"]);
    let (bytes, names) = tokio::try_join!(repo.read(&args, LIST_LIMIT), labels(repo))?;
    let mut rows = Vec::new();
    refs::decode_commits(&bytes, None, |_, row| rows.push(row))?;
    let graph = layout(&rows, &names)?;
    Ok(([(header::CACHE_CONTROL, "no-store")], Json(graph)).into_response())
}

pub(super) async fn show(
    app: &App,
    project: &Project,
    repo: &Repo,
    reference: &str,
    lang: &'static str,
    format: Option<&str>,
    uri: &Uri,
) -> WebResult<Response> {
    let mut params = url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes());
    let mut flags = params;
    let filtered = flags.any(|(k, v)| k == "filter_ref" && v == "1");
    let search = params
        .find(|(k, v)| k == "extended_sha1" && !v.is_empty())
        .map(|(_, v)| v);
    let sha = match search.as_deref() {
        Some(id) if (4..=40).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_hexdigit()) => {
            resolve_commit_prefix(repo, id).await?
        }
        extended => tree::resolve(repo, Some(extended.unwrap_or(reference))).await?,
    };
    match format {
        Some("json") => return data(repo, &sha, filtered).await,
        Some(_) => return Err(missing()),
        None => {}
    }
    let kind = reference_type(reference);
    let branch = reference
        .strip_prefix("refs/heads/")
        .or_else(|| reference.strip_prefix("refs/tags/"))
        .unwrap_or(reference);
    let root = repo.project_url.as_ref().ok_or_else(missing)?;
    let encoded = stock_shell::with_path(&app.origin, branch.split('/'))?;
    let mut url = root.clone();
    url.path_segments_mut()
        .map_err(|_| internal("Invalid project URL"))?
        .extend(["-", "network"])
        .extend(branch.split('/'));
    if let Some(kind) = kind {
        url.query_pairs_mut().append_pair("ref_type", kind);
    }
    let path = escape(&url[url::Position::BeforePath..]);
    url.query_pairs_mut().append_pair("format", "json");
    if filtered {
        url.query_pairs_mut().append_pair("filter_ref", "1");
    }
    if let Some(search) = search {
        url.query_pairs_mut().append_pair("extended_sha1", &search);
    }
    let (title, help) = if lang == "ru" {
        (
            "Граф репозитория",
            "Для перемещения по графу используйте клавиши со стрелками.",
        )
    } else {
        (
            "Repository graph",
            "You can move around the graph by using the arrow keys.",
        )
    };
    let body = format!(
        include_str!("../../../web/refs/network.html"),
        title = title,
        help = help,
        path = path,
        project_id = project.api_id,
        branch = escape(branch),
        root = escape(root.path()),
        sha = escape(&sha),
        url = escape(&url[url::Position::BeforePath..]),
    );
    let assets = stock_shell::scripts(&["pages.projects.network.show"]);
    stock_shell::render(
        app,
        project,
        &repo.actor,
        stock_shell::Page {
            id: "projects:network:show",
            active: "graphs",
            title,
            lang,
            body: &body,
            assets: &assets,
            type_id: "",
            reference: Some((encoded.path().trim_start_matches('/'), kind.unwrap_or(""))),
            globals: None,
        },
    )
    .await
}
