use super::{graphql::blob_language, readable_repository};
use crate::{App, access::WebResult, repository::LIST_LIMIT};
use axum::{
    Json,
    extract::{Path, State},
    http::HeaderMap,
};
use std::collections::BTreeMap;

pub(super) async fn list(
    State(app): State<App>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> WebResult<Json<BTreeMap<&'static str, f64>>> {
    let (_, repo) = readable_repository(&app, &headers, &id).await?;
    let Some(head) = repo.commit(None).await? else {
        return Ok(Json(BTreeMap::new()));
    };
    let tree = repo
        .read(&["ls-tree", "-rlz", "--abbrev=4", &head, "--"], LIST_LIMIT)
        .await?;
    let (sizes, _) = analyze(&tree);
    let total = sizes.values().sum::<u64>() as f64;
    Ok(Json(
        sizes
            .into_iter()
            .map(|((name, _), size)| (name, (10000.0 * size as f64 / total).round() / 100.0))
            .collect(),
    ))
}

// GitLab CE vendor/languages.yml colors for GitCrab's recognized code files.
// Documentation and data files don't contribute to the programming language bar.
fn language(path: &str) -> Option<(&'static str, &'static str)> {
    Some(match blob_language(path)? {
        "rust" => ("Rust", "#dea584"),
        "c" => ("C", "#555555"),
        "cpp" => ("C++", "#f34b7d"),
        "csharp" => ("C#", "#178600"),
        "css" => ("CSS", "#663399"),
        "go" => ("Go", "#00ADD8"),
        "html" => ("HTML", "#e34c26"),
        "javascript" | "jsx" => ("JavaScript", "#f1e05a"),
        "java" => ("Java", "#b07219"),
        "kotlin" => ("Kotlin", "#A97BFF"),
        "lua" => ("Lua", "#000080"),
        "php" => ("PHP", "#4F5D95"),
        "python" => ("Python", "#3572A5"),
        "ruby" => ("Ruby", "#701516"),
        "shell" => ("Shell", "#89e051"),
        "typescript" => ("TypeScript", "#3178c6"),
        "docker" => ("Dockerfile", "#384d54"),
        "make" => ("Makefile", "#427819"),
        _ => return None,
    })
}

type Sizes = BTreeMap<(&'static str, &'static str), u64>;

pub(super) fn analyze(tree: &[u8]) -> (Sizes, Vec<&str>) {
    let mut sizes = BTreeMap::new();
    let mut root = Vec::new();
    for entry in tree.split(|&byte| byte == 0) {
        let Some((meta, path)) = std::str::from_utf8(entry)
            .ok()
            .and_then(|line| line.split_once('\t'))
        else {
            continue;
        };
        if !meta.starts_with("100") {
            continue;
        }
        if !path.contains('/') {
            root.push(path);
        }
        if let Some(key) = language(path)
            && let Some(size) = meta
                .split_whitespace()
                .next_back()
                .and_then(|n| n.parse::<u64>().ok())
            && size > 0
        {
            *sizes.entry(key).or_insert(0_u64) += size;
        }
    }
    (sizes, root)
}
