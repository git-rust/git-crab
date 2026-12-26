use crate::{
    App,
    access::{WebResult, internal},
    v4::{Project, integrations::tracker::Tracker, user_status},
    web::escape,
};
use regex::Regex;
use std::{collections::HashMap, sync::LazyLock};

// Bound both the database lookup and the rendered links, as for external trackers.
pub(super) const LIMIT: usize = 1000;

#[derive(Default)]
pub(super) struct References<'a> {
    pub tracker: Option<&'a Tracker>,
    pub issues: HashMap<i64, String>,
    pub remaining_emoji: usize,
}

fn local_issues(text: &str) -> impl Iterator<Item = (regex::Match<'_>, i64)> {
    static REFERENCE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"#[1-9][0-9]{0,18}\b").unwrap());
    REFERENCE.find_iter(text).filter_map(move |reference| {
        // A qualified reference such as other/project#1 is not a local issue.
        if text[..reference.start()]
            .ends_with(|c: char| c.is_alphanumeric() || matches!(c, '_' | '/' | '#' | '\\'))
        {
            return None;
        }
        let iid = reference.as_str()[1..].parse().ok()?;
        Some((reference, iid))
    })
}

pub(super) async fn visible_links(
    app: &App,
    actor: &str,
    project: &Project,
    source: &str,
) -> WebResult<HashMap<i64, String>> {
    let iids: Vec<_> = local_issues(source)
        .take(LIMIT)
        .map(|(_, iid)| iid)
        .collect();
    if iids.is_empty() {
        return Ok(HashMap::new());
    }
    let rows = sqlx::query_as::<_, (i64, i64)>(
        "SELECT iid,id FROM forge_readable_issues($1,$2) WHERE iid=ANY($3)",
    )
    .bind(actor)
    .bind(project.id)
    .bind(iids)
    .fetch_all(&app.db)
    .await
    .map_err(internal)?;
    let base = escape(&format!(
        "{}{}/{}/-/work_items",
        app.origin, project.owner, project.name
    ));
    Ok(rows.into_iter().map(|(iid, id)| {
        let link = format!(
            r#"<a class="gfm gfm-issue" data-reference-type="issue" data-project="{}" data-issue="{id}" href="{base}/{iid}">#{iid}</a>"#,
            project.api_id
        );
        (iid, link)
    }).collect())
}

impl References<'_> {
    // Only the Markdown parser decides which text nodes may contain links.
    pub(super) fn render(&mut self, text: &str, remaining: &mut usize) -> Option<String> {
        if self.remaining_emoji == 0 || !text.contains(':') {
            return self.linkify(text, remaining);
        }
        let mut html = String::new();
        let mut offset = 0;
        // Apply issue matching to the original text between shortcodes, never
        // to the HTML produced by the emoji or tracker renderer.
        for (range, emoji) in user_status::shortcodes(text).take(self.remaining_emoji) {
            let before = &text[offset..range.start];
            html.push_str(
                &self
                    .linkify(before, remaining)
                    .unwrap_or_else(|| escape(before)),
            );
            html.push_str(&emoji);
            offset = range.end;
            self.remaining_emoji -= 1;
        }
        let tail = &text[offset..];
        let linked = self.linkify(tail, remaining);
        if offset == 0 {
            return linked;
        }
        html.push_str(&linked.unwrap_or_else(|| escape(tail)));
        Some(html)
    }

    fn linkify(&self, text: &str, remaining: &mut usize) -> Option<String> {
        if let Some(tracker) = self.tracker {
            return tracker.linkify(text, remaining);
        }
        if self.issues.is_empty() || *remaining == 0 {
            return None;
        }
        let mut html = String::new();
        let mut offset = 0;
        for (reference, iid) in local_issues(text) {
            let Some(link) = self.issues.get(&iid) else {
                continue;
            };
            html.push_str(&escape(&text[offset..reference.start()]));
            html.push_str(link);
            offset = reference.end();
            *remaining -= 1;
            if *remaining == 0 {
                break;
            }
        }
        if offset == 0 {
            return None;
        }
        html.push_str(&escape(&text[offset..]));
        Some(html)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_issue_references_respect_boundaries_and_the_document_limit() {
        let references = References {
            issues: HashMap::from([(1, "<a>#1</a>".to_owned())]),
            ..Default::default()
        };
        let mut remaining = 1;
        let text = "<b> & #9999999999999999999 project#1 #1abc (#1), #1";
        assert_eq!(
            references.linkify(text, &mut remaining).as_deref(),
            Some("&lt;b&gt; &amp; #9999999999999999999 project#1 #1abc (<a>#1</a>), #1")
        );
        assert_eq!(references.linkify("#1", &mut remaining), None);
    }
}
