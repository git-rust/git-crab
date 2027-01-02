use crate::{
    App,
    v4::{input::WriteResult, webhooks::REQUEST_BODY_LIMIT},
};
use anyhow::{Context, Result, ensure};
use regex::Regex;
use serde_json::{Value, json};
use std::sync::LazyLock;
use url::{Url, form_urlencoded};

pub(super) const SUPPORTED: &[&str] = &["asana", "assembla", "pivotaltracker"];

pub(super) fn validate(slug: &str, properties: &Value) -> WriteResult<()> {
    let field = if slug == "asana" { "api_key" } else { "token" };
    let secret = properties[field].as_str().unwrap_or_default();
    if secret.trim().is_empty() {
        return Err(super::catalog::invalid(field, "can't be blank"));
    }
    if slug != "assembla" && secret.chars().any(char::is_control) {
        return Err(super::catalog::invalid(field, "is invalid"));
    }
    if slug == "assembla" && matches!(properties["subdomain"].as_str(), Some("." | "..")) {
        return Err(super::catalog::invalid("subdomain", "is invalid"));
    }
    Ok(())
}

fn allowed(slug: &str, properties: &Value, branch: &str) -> bool {
    let branches = properties["restrict_to_branch"]
        .as_str()
        .unwrap_or_default();
    branches.trim().is_empty()
        || branches.split(',').any(|name| {
            if slug == "asana" {
                name.chars()
                    .filter(|c| !c.is_ascii_whitespace())
                    .eq(branch.chars())
            } else {
                name.trim() == branch
            }
        })
}

// CE links every occurrence, including repeated mentions. Only the text since
// the previous match can close the next task.
fn asana_actions(message: &str) -> impl Iterator<Item = (&str, bool)> {
    static TASK: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i-u)(?:#|https://app\.asana\.com/(?:0/\d+/|1/\d+/(?:project/\d+/)?task/))(\w+)",
        )
        .unwrap()
    });
    static CLOSE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i-u)(?:fix\w*|clos[ei]\w*)\s*\z").unwrap());
    let mut previous = 0;
    TASK.captures_iter(message).flat_map(move |found| {
        let span = found.get(0).unwrap();
        let id = found.get(1).unwrap().as_str();
        let close = CLOSE.is_match(&message[previous..span.start()]);
        previous = span.end();
        std::iter::once((id, false)).chain(close.then_some((id, true)))
    })
}

struct Request {
    url: Url,
    headers: Vec<(&'static str, String)>,
    body: Vec<u8>,
    put: bool,
    more: bool,
}

fn request(
    slug: &str,
    properties: &Value,
    payload: &Value,
    index: usize,
    full_name: &str,
) -> Result<Option<Request>> {
    if payload["object_kind"] != "push" {
        return Ok(None);
    }
    let branch = payload["ref"]
        .as_str()
        .and_then(|r| r.strip_prefix("refs/heads/"))
        .unwrap_or_default();
    if !allowed(slug, properties, branch) {
        return Ok(None);
    }
    let commits = payload["commits"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default();
    let token = |field: &str| {
        properties[field]
            .as_str()
            .context("missing task credential")
    };
    let mut headers = vec![];
    let mut put = false;
    let (url, body, more) = match slug {
        "asana" => {
            let mut actions = commits.iter().flat_map(|commit| {
                let message = commit["message"].as_str().unwrap_or_default();
                asana_actions(message).map(move |(id, complete)| (commit, message, id, complete))
            });
            let Some((commit, message, id, complete)) = actions.nth(index) else {
                return Ok(None);
            };
            let mut url = format!("https://app.asana.com/api/1.0/tasks/{id}");
            headers.push(("Authorization", format!("Bearer {}", token("api_key")?)));
            headers.push((
                "Content-Type",
                "application/x-www-form-urlencoded".to_owned(),
            ));
            let mut form = form_urlencoded::Serializer::new(String::new());
            if complete {
                put = true;
                form.append_pair("completed", "true");
            } else {
                url.push_str("/stories");
                let user = payload["user_name"].as_str().context("missing push user")?;
                let link = commit["url"].as_str().context("missing commit URL")?;
                let text = format!(
                    "{user} pushed to branch {branch} of {full_name} ( {link} ): {message}"
                );
                form.append_pair("text", &text);
            }
            (
                Url::parse(&url)?,
                form.finish().into_bytes(),
                actions.next().is_some(),
            )
        }
        "pivotaltracker" => {
            let Some(commit) = commits.get(index) else {
                return Ok(None);
            };
            headers.push(("X-TrackerToken", token("token")?.to_owned()));
            headers.push(("Content-Type", "application/json".to_owned()));
            let body = json!({"source_commit": {
                "commit_id":commit["id"], "author":commit["author"]["name"],
                "url":commit["url"], "message":commit["message"]
            }});
            (
                Url::parse("https://www.pivotaltracker.com/services/v5/source_commits")?,
                serde_json::to_vec(&body)?,
                index + 1 < commits.len(),
            )
        }
        "assembla" if index == 0 => {
            let space = properties["subdomain"].as_str().unwrap_or_default();
            let space: String = form_urlencoded::byte_serialize(space.as_bytes()).collect();
            let mut url = Url::parse(&format!(
                "https://atlas.assembla.com/spaces/{space}/github_tool"
            ))?;
            url.query_pairs_mut()
                .append_pair("secret_key", token("token")?);
            headers.push(("Content-Type", "application/json".to_owned()));
            (url, serde_json::to_vec(&json!({"payload":payload}))?, false)
        }
        _ => return Ok(None),
    };
    ensure!(
        body.len() <= REQUEST_BODY_LIMIT,
        "integration request too large"
    );
    Ok(Some(Request {
        url,
        headers,
        body,
        put,
        more,
    }))
}

pub(super) async fn send(
    app: &App,
    slug: &str,
    properties: &Value,
    payload: &Value,
    channel_index: i32,
    key: &str,
) -> Result<Option<(Option<u16>, bool)>> {
    let full_name: String = if slug == "asana" {
        sqlx::query_scalar(
            "SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality) || ' / ' || coalesce(p.display_name,p.name)
             FROM forge_projects p JOIN namespaces n ON n.id=p.namespace_id
             CROSS JOIN unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
             JOIN namespaces ancestor ON ancestor.id=k.id
             WHERE p.api_id=$1 GROUP BY p.id"
        )
        .bind(payload["project"]["id"].as_i64().context("missing project ID")?)
        .fetch_one(&app.db)
        .await?
    } else {
        String::new()
    };
    let Some(mut req) = request(
        slug,
        properties,
        payload,
        channel_index.try_into()?,
        &full_name,
    )?
    else {
        return Ok(None);
    };
    // Persist progress after each request. Retrying a failed completion must
    // never replay the preceding comment or an earlier commit.
    req.headers.push(("Idempotency-Key", key.to_owned()));
    let response = if req.put {
        app.webhook_remote
            .put_webhook(req.url, &req.headers, &req.body)
            .await
    } else {
        app.webhook_remote
            .post_webhook(req.url, &req.headers, &req.body, true)
            .await
    };
    Ok(Some((response.ok().map(|r| r.status), req.more)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn asana_comments_and_completions_are_separate_delivery_steps() {
        let message = "Fixes #123 and https://app.asana.com/0/2/6.\nClosing https://app.asana.com/1/99/project/22/task/45";
        let event = json!({
            "object_kind":"push", "user_name":"Ada","ref":"refs/heads/topic/deep",
            "commits":[
                {"message":message,"url":"first"},
                {"message":"fixed https://app.asana.com/1/99/task/f_1 #123 #Abc","url":"second"}
            ]
        });
        let config = json!({"api_key":"fixture","restrict_to_branch":"main, topic /deep"});
        let step = |index| request("asana", &config, &event, index, "Team / Repo").unwrap();
        let paths = [
            "123/stories",
            "123",
            "6/stories",
            "45/stories",
            "45",
            "f_1/stories",
            "f_1",
            "123/stories",
            "Abc/stories",
        ];
        for (index, path) in paths.iter().enumerate() {
            let req = step(index).unwrap();
            assert_eq!(
                req.url.as_str(),
                format!("https://app.asana.com/api/1.0/tasks/{path}")
            );
            assert_eq!(req.headers[0].0, "Authorization");
            assert_eq!(req.headers[0].1, "Bearer fixture");
            assert_eq!(req.more, index + 1 < paths.len());
            assert_eq!(req.put, !path.ends_with("/stories"));
            if req.put {
                assert_eq!(req.body, b"completed=true");
            } else if index == 0 {
                let (name, text) = form_urlencoded::parse(&req.body).next().unwrap();
                assert_eq!(name, "text");
                assert_eq!(
                    text,
                    format!("Ada pushed to branch topic/deep of Team / Repo ( first ): {message}")
                );
            }
        }
        assert!(step(paths.len()).is_none());
    }

    #[test]
    fn assembla_posts_the_whole_push_and_pivotal_posts_one_commit_at_a_time() {
        let mut payload = json!({
            "object_kind":"push","ref":"refs/heads/main",
            "commits":[
                {"message":"Add one","url":"first","id":"a","author":{"name":"A","email":"a@example.test"}},
                {"message":"Add two","url":"second","id":"b","author":{"name":"B"}}
            ]
        });
        let config = json!({"token":"hidden&token","subdomain":"test /& space"});
        let req = request("assembla", &config, &payload, 0, "")
            .unwrap()
            .unwrap();
        assert_eq!(
            req.url.as_str(),
            "https://atlas.assembla.com/spaces/test+%2F%26+space/github_tool?secret_key=hidden%26token"
        );
        assert!(!req.more && !req.put);
        assert_eq!(
            serde_json::from_slice::<Value>(&req.body).unwrap(),
            json!({"payload":payload})
        );
        let config = json!({"token":"hidden","restrict_to_branch":"release, main"});
        for index in 0..2 {
            let req = request("pivotaltracker", &config, &payload, index, "")
                .unwrap()
                .unwrap();
            assert_eq!(req.more, index == 0);
            assert!(!req.put);
            assert_eq!(
                req.url.as_str(),
                "https://www.pivotaltracker.com/services/v5/source_commits"
            );
            assert_eq!(req.headers[0].0, "X-TrackerToken");
            assert_eq!(req.headers[0].1, "hidden");
            let commit = &payload["commits"][index];
            assert_eq!(
                serde_json::from_slice::<Value>(&req.body).unwrap(),
                json!({"source_commit":{
                    "commit_id":commit["id"], "author":commit["author"]["name"], "url":commit["url"], "message":commit["message"]
                }})
            );
        }
        payload["ref"] = json!("refs/heads/main2");
        for slug in ["asana", "pivotaltracker"] {
            assert!(request(slug, &config, &payload, 0, "").unwrap().is_none());
        }
        payload["object_kind"] = json!("tag_push");
        for slug in SUPPORTED {
            assert!(request(slug, &config, &payload, 0, "").unwrap().is_none());
        }
    }
}
