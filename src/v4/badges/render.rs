use super::{Badge, Source};
use crate::{App, v4::open_repository};
use percent_encoding::{AsciiSet, CONTROLS, utf8_percent_encode};
use regex::{Captures, Regex};
use serde_json::{Value, json};
use std::{collections::HashMap, sync::LazyLock};

const ESCAPE: &AsciiSet = &CONTROLS
    .add(b' ')
    .add(b'"')
    .add(b'<')
    .add(b'>')
    .add(b'`')
    .add(b'{')
    .add(b'}')
    .add(b'\\')
    .add(b'^')
    .add(b'|');

static PLACEHOLDER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"%\{([a-z_]+)\}").unwrap());

#[derive(Default)]
pub(super) struct Context(HashMap<&'static str, String>);

impl Context {
    pub(super) async fn load(app: &App, source: Source, rows: &[Badge]) -> Self {
        let mut values = HashMap::new();
        let Some(p) = source.sample else {
            return Self::default();
        };
        values.insert("project_id", p.api_id.to_string());
        values.insert("project_path", format!("{}/{}", p.owner, p.name));
        values.insert("project_title", p.display_name.clone());
        values.insert("project_name", p.name.clone());
        values.insert("project_namespace", p.owner.clone());
        if p.namespace_kind == "group" {
            values.insert("group_name", p.owner.clone());
        }
        if let Some(server) = app.origin.host_str() {
            values.insert("gitlab_server", server.to_owned());
        }
        if let Some(domain) = app.pages.as_ref().and_then(|pages| pages.domain()) {
            values.insert("gitlab_pages_domain", domain.to_owned());
        }
        // Read repository metadata at most once per page. Leave unavailable
        // placeholders intact, including for viewers without repository access.
        let uses = |key: &str| {
            rows.iter()
                .any(|b| b.link_url.contains(key) || b.image_url.contains(key))
        };
        let head = uses("%{commit_sha}") || uses("%{default_branch}");
        let tag = uses("%{latest_tag}");
        if (head || tag)
            && p.code_visible()
            && let Ok((project, repo)) = open_repository(app, source.actor, p)
        {
            if head && let Ok(Some(commit)) = repo.commit(None).await {
                values.insert("commit_sha", commit);
                values.insert("default_branch", project.default_branch);
            }
            if tag
                && let Ok(bytes) = repo
                    .read(
                        &[
                            "for-each-ref",
                            "--count=1",
                            "--sort=-creatordate",
                            "--format=%(refname:strip=2)",
                            "refs/tags",
                        ],
                        4096,
                    )
                    .await
                && !bytes.is_empty()
            {
                values.insert(
                    "latest_tag",
                    String::from_utf8_lossy(&bytes).trim().to_owned(),
                );
            }
        }
        Self(values)
    }

    fn url(&self, raw: &str) -> String {
        let rendered = PLACEHOLDER.replacen(raw, 32, |caps: &Captures<'_>| {
            self.0
                .get(&caps[1])
                .cloned()
                .unwrap_or_else(|| caps[0].to_owned())
        });
        utf8_percent_encode(&rendered, ESCAPE).to_string()
    }

    pub(super) fn entity(&self, badge: Badge) -> Value {
        let mut result = json!({
            "name":badge.name, "link_url":badge.link_url, "image_url":badge.image_url,
            "rendered_link_url":self.url(&badge.link_url), "rendered_image_url":self.url(&badge.image_url)
        });
        if badge.id != 0 {
            result["id"] = json!(badge.id);
            result["kind"] = json!(if badge.group_id.is_some() {
                "group"
            } else {
                "project"
            });
        }
        result
    }
}
