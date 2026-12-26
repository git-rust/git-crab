//! CE shared/wikis/history and revision lookup for shared/wikis/show.
use super::*;
use crate::v4::{Pagination, refs};

#[derive(sqlx::FromRow)]
pub(super) struct Revision {
    #[sqlx(flatten)]
    pub page: Page,
    pub sha: String,
    pub latest: String,
    pub current_title: String,
}

impl Revision {
    // Bind the selected commit to the current page identity. A rename keeps
    // history, but a newly created page reusing a deleted slug does not.
    pub async fn load(
        db: &mut sqlx::PgConnection,
        project: Uuid,
        slug: &str,
        version: Option<&str>,
    ) -> WebResult<Option<Self>> {
        let row = sqlx::query_as(
            "SELECT e.*, c.sha, latest_page.sha AS latest, latest_page.title AS current_title
             FROM (SELECT e.page_id, e.removed, e.title, c.sha FROM wiki_edits e
                   JOIN wiki_commits c USING(seq)
                   WHERE e.project_id=$1 AND e.slug=$2
                   ORDER BY e.seq DESC LIMIT 1) latest_page
             JOIN wiki_edits e ON e.project_id=$1 AND e.page_id=latest_page.page_id
             JOIN wiki_commits c ON e.seq=c.seq AND c.sha=coalesce($3,latest_page.sha)
             WHERE NOT latest_page.removed AND NOT e.removed",
        )
        .bind(project)
        .bind(slug)
        .bind(version)
        .fetch_optional(db)
        .await
        .map_err(internal)?;
        if version.is_some() && row.is_none() {
            return Err(missing());
        }
        Ok(row)
    }

    pub fn historical(&self) -> bool {
        self.sha != self.latest
    }
}

pub(super) struct Header<'a> {
    pub page_url: &'a str,
    pub history_url: &'a str,
    pub diff_url: &'a str,
    pub base: &'a str,
    pub http: &'a str,
    pub ssh: &'a str,
}

impl Header<'_> {
    pub fn render(&self, heading: &str, actions: &str, description: &str) -> String {
        format!(
            include_str!("../../../../web/wiki/history_header.html"),
            heading = heading,
            actions = actions,
            description = description,
            base = escape(self.base),
            http = escape(self.http),
            ssh = escape(self.ssh),
        )
    }
}

pub(super) fn time(commit: &Value) -> WebResult<String> {
    let date = commit["authored_date"].as_str().ok_or_else(missing)?;
    let instant = chrono::DateTime::parse_from_rfc3339(date).map_err(internal)?;
    let label = instant.format("%b %-d, %Y %-I:%M%P");
    Ok(format!(
        r#"<time class="js-timeago" title="{label}" datetime="{date}" tabindex="0" aria-label="{label}" data-toggle="tooltip" data-placement="top" data-container="body">{}</time>"#,
        instant.format("%b %-d, %Y")
    ))
}

pub(super) async fn table(
    db: &mut sqlx::PgConnection,
    repo: &Repo,
    page: &Page,
    header: &Header<'_>,
    uri: &Uri,
) -> WebResult<String> {
    let pagination = Query::<Pagination>::try_from_uri(uri)
        .map_err(|_| bad_request("Invalid history page"))?
        .validate()?;
    let commits: Vec<(String, i64)> = sqlx::query_as(
        "SELECT c.sha, count(*) OVER () FROM wiki_edits e JOIN wiki_commits c USING(seq)
         WHERE e.project_id=$1 AND e.page_id=$2 AND NOT e.removed
         ORDER BY e.seq DESC LIMIT $3 OFFSET $4",
    )
    .bind(repo.id)
    .bind(page.page_id)
    .bind(i64::from(pagination.size))
    .bind(pagination.offset() as i64)
    .fetch_all(db)
    .await
    .map_err(internal)?;
    let count = commits.first().ok_or_else(missing)?.1;
    let ids = commits.into_iter().map(|(sha, _)| sha).collect::<Vec<_>>();
    let details = refs::commits(repo, &ids).await?;
    let mut rows = String::new();
    let page_url = escape(header.page_url);
    let diff_url = escape(header.diff_url);
    for (index, sha) in ids.iter().enumerate() {
        let commit = details.get(sha).ok_or_else(missing)?;
        let number = count - pagination.offset() as i64 - index as i64;
        let message = escape(commit["message"].as_str().unwrap_or_default().trim_end());
        let author = escape(commit["author_name"].as_str().unwrap_or_default());
        let time = time(commit)?;
        rows.push_str(&format!(r#"<tr>
<td data-label="Version"><a href="{page_url}?version_id={sha}&amp;version_number={number}">v{number}</a></td>
<td data-label="Author">{author}</td>
<td data-label="Diff"><div class="commit-content"><a title="{message}" href="{diff_url}?version_id={sha}">{message}</a></div></td>
<td data-label="Last updated">{time}</td>
</tr>"#));
    }
    let mut html = header.render("History", "", "");
    html.push_str(&format!(
        include_str!("../../../../web/wiki/history.html"),
        count = count,
        rows = rows,
        pagination = pagination.pagination(count, ""),
    ));
    Ok(html)
}
