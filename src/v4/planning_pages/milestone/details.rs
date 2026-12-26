//! Data for the shared/milestones sidebar and its four lazy-loaded tabs.
use super::super::label::badge;
use super::*;
use crate::v4::{merge_requests, releases, web_repository::markdown};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Deserialize)]
struct Badge {
    id: i64,
    name: String,
    color: String,
    description: String,
}

#[derive(sqlx::FromRow)]
struct Item {
    project_id: uuid::Uuid,
    project_path: String,
    iid: i64,
    title: String,
    assignee_name: Option<String>,
    assignee_id: Option<i64>,
    labels: sqlx::types::Json<Vec<Badge>>,
    confidential: bool,
    project_title: String,
    review_id: Option<uuid::Uuid>,
    closed: bool,
    #[sqlx(default)]
    merged: bool,
}

impl Item {
    fn column(&self) -> usize {
        if self.merged {
            3
        } else if self.closed {
            2
        } else {
            usize::from(self.assignee_name.is_some())
        }
    }

    fn row(&self, path: &str, milestone: &str) -> String {
        let (kind, prefix, icon) = if self.review_id.is_some() {
            ("merge_requests", "!", "merge-request")
        } else {
            ("work_items", "#", "issues")
        };
        let project = escape(&self.project_path);
        let href = format!("/{project}/-/{kind}/{}", self.iid);
        let scope = if path == project {
            String::new()
        } else {
            format!("<strong>{} · </strong>", escape(&self.project_title))
        };
        let filtered = format!(
            "/{project}/-/{kind}?milestone_title={}&amp;state=all",
            encoded(milestone)
        );
        let labels = self
            .labels
            .iter()
            .map(|label| {
                badge(
                    &label.name,
                    &label.color,
                    &format!("{filtered}&amp;label_name%5B%5D={}", encoded(&label.name)),
                )
            })
            .collect::<String>();
        let assignee = if let (Some(name), Some(id)) = (&self.assignee_name, self.assignee_id) {
            format!(
                r#"<a href="{filtered}&amp;assignee_id={id}"><img class="avatar s16" title="Assigned to {}" data-container="body" data-toggle="tooltip" data-placement="top" alt="" src="/api/v4/users/{id}/avatar"></a>"#,
                escape(name)
            )
        } else {
            String::new()
        };
        let confidential = if self.confidential {
            format!(
                r#"<svg class="s16 gl-fill-icon-warning" aria-label="Confidential"><use href="{SPRITE}#eye-slash"></use></svg>"#
            )
        } else {
            String::new()
        };
        format!(
            r#"<li class="!gl-border-b-section"><span><svg class="s16"><use href="{SPRITE}#{icon}"></use></svg>
{scope}{confidential}<a class="gl-text-default gl-break-words" href="{href}" title="{title}">{title}</a></span>
<div class="issuable-detail"><a class="issue-link" href="{href}"><span class="issuable-number">{prefix}{iid}</span></a>{labels}<span class="assignee-icon">{assignee}</span></div></li>"#,
            title = escape(&self.title),
            iid = self.iid
        )
    }
}

struct Contents {
    issues: Vec<Item>,
    reviews: Vec<Item>,
    participants: BTreeSet<i64>,
    labels: BTreeMap<(String, i64), (Badge, usize, usize)>,
}

impl Contents {
    async fn load(app: &App, ctx: &Context, m: &Milestone) -> WebResult<Self> {
        let issues=sqlx::query_as::<_,Item>("SELECT f.project_id,p.owner||'/'||p.name AS project_path,
            f.iid,f.title,f.assignee_name,f.assignee_id,p.display_name AS project_title,f.confidential,
            (SELECT coalesce(jsonb_agg(to_jsonb(l) ORDER BY l.name),'[]') FROM issue_labels x
                JOIN project_labels l ON l.id=x.label_id
                WHERE x.project_id=p.id AND x.issue_iid=f.iid
                AND forge_planning_scope(p.id,l.project_id,l.group_id)) AS labels,
            NULL::uuid AS review_id,f.is_closed AS closed
            FROM forge_visible_projects($1) p CROSS JOIN LATERAL forge_readable_issues($1,p.id) f
            WHERE forge_planning_scope(p.id,$2,$3) AND f.milestone_id=$4 ORDER BY f.iid DESC")
            .bind(ctx.actor()).bind(ctx.scope().project()).bind(ctx.scope().group()).bind(m.id)
            .fetch_all(&app.db).await.map_err(internal)?;
        let mut reviews = Vec::new();
        if m.reviews > 0 {
            reviews=sqlx::query_as::<_,Item>("SELECT r.project_id,p.owner||'/'||p.name AS project_path,
                r.iid,r.title,r.assignee_name,r.assignee_id,p.display_name AS project_title,false AS confidential,
            (SELECT coalesce(jsonb_agg(to_jsonb(l) ORDER BY l.name),'[]') FROM review_labels x
                JOIN project_labels l ON l.id=x.label_id
                WHERE x.project_id=p.id AND x.review_iid=r.iid
                AND forge_planning_scope(p.id,l.project_id,l.group_id)) AS labels,
            r.id AS review_id,false AS closed
                FROM forge_visible_projects($1) p JOIN review_details r ON r.project_id=p.id
                WHERE forge_planning_scope(p.id,$2,$3) AND r.milestone_id=$4
                AND forge_repository_code_readable(p.id,$1) AND forge_merge_requests_available(p.id,$1)
                ORDER BY p.id,r.iid DESC")
                .bind(ctx.actor()).bind(ctx.scope().project()).bind(ctx.scope().group()).bind(m.id)
                .fetch_all(&app.db).await.map_err(internal)?;
            for project in reviews.chunk_by_mut(|a, b| a.project_id == b.project_id) {
                let visible = crate::v4::find_from(
                    app,
                    ctx.actor(),
                    &project[0].project_path,
                    crate::v4::READABLE_PROJECTS,
                )
                .await?;
                if visible.id != project[0].project_id {
                    return Err(missing());
                }
                let (_, repo) = crate::v4::open_repository(app, ctx.actor().to_owned(), visible)?;
                let states = merge_requests::states(&app.db, &repo).await?;
                for item in project {
                    let state = item.review_id.and_then(|id| states.get(&id)).copied();
                    item.closed = state == Some("closed");
                    item.merged = state == Some("merged");
                }
            }
        }
        // Milestoneish#issue_participants_visible_by_user counts only assignees
        // of issues the viewer can read, once per account.
        let participants = issues.iter().filter_map(|row| row.assignee_id).collect();
        let mut labels = BTreeMap::new();
        for row in &issues {
            for label in row.labels.iter() {
                let (_, opened, closed) = labels
                    .entry((label.name.clone(), label.id))
                    .or_insert_with(|| (label.clone(), 0, 0));
                if row.closed {
                    *closed += 1;
                } else {
                    *opened += 1;
                }
            }
        }
        Ok(Self {
            issues,
            reviews,
            participants,
            labels,
        })
    }
}

fn date(date: Option<NaiveDate>, empty: &str) -> String {
    date.map_or_else(
        || format!(r#"<span class="no-value">{empty}</span>"#),
        |date| {
            format!(
                r#"<time datetime="{date}">{}</time>"#,
                date.format("%b %-d, %Y")
            )
        },
    )
}

pub(super) async fn show(app: &App, ctx: &Context, m: &Milestone, path: &str) -> WebResult<String> {
    let contents = Contents::load(app, ctx, m).await?;
    let closed = contents.reviews.iter().filter(|r| r.closed).count();
    let merged = contents.reviews.iter().filter(|r| r.merged).count();
    let (estimate,spent):(i64,i64)=sqlx::query_as(
        "SELECT coalesce(sum(i.time_estimate),0),
            coalesce(sum((SELECT sum(t.time_spent) FROM timelogs t WHERE t.issue_id=i.id)),0)::bigint
            FROM forge_visible_projects($1) p CROSS JOIN LATERAL forge_readable_issues($1,p.id) f
            JOIN issues i ON i.id=f.id WHERE forge_planning_scope(p.id,$2,$3) AND f.milestone_id=$4")
        .bind(ctx.actor()).bind(ctx.scope().project()).bind(ctx.scope().group()).bind(m.id).fetch_one(&app.db).await.map_err(internal)?;
    let mut releases = String::new();
    let mut release_count = 0;
    if let Context::Project(ctx) = ctx
        && ctx.project.code_visible()
        && releases::check_read(app, &ctx.project).await?
    {
        let rows:Vec<(String,String)>=sqlx::query_as("SELECT r.name,r.tag_name FROM project_releases r
            JOIN release_milestones rm ON rm.release_id=r.id WHERE rm.milestone_id=$1 AND r.project_id=$2 ORDER BY r.released_at DESC")
            .bind(m.id).bind(ctx.project.id).fetch_all(&app.db).await.map_err(internal)?;
        release_count = rows.len();
        for (name, tag) in rows {
            releases.push_str(&format!(
                r#"<div><a href="/{path}/-/releases/{}">{}</a></div>"#,
                encoded(&tag),
                escape(&name)
            ));
        }
    }
    if releases.is_empty() {
        releases.push_str(r#"<div class="no-value">None</div>"#);
    }
    let mut actions = String::new();
    let mut edit = String::new();
    if can_edit(ctx) {
        actions = m.actions(path, true, true);
        edit = format!(
            r#"<a class="js-sidebar-dropdown-toggle edit-link gl-float-right" href="/{path}/-/milestones/{}/edit">Edit</a>"#,
            m.iid
        );
    }
    let description = if m.description.is_empty() {
        String::new()
    } else {
        format!(
            r#"<div data-testid="milestone-description-content"><div class="description md gl-px-0 gl-pt-4">{}</div></div>"#,
            markdown::render_with_uploads(
                &m.description,
                match ctx {
                    Context::Project(ctx) => Some(ctx.project.api_id),
                    Context::Group(_, _) => None,
                }
            )
        )
    };
    Ok(format!(
        include_str!("../../../../web/planning/milestone_show.html"),
        path = path,
        icons = SPRITE,
        create = if matches!(ctx, Context::Project(_)) && !ctx.actor().is_empty() {
            format!(
                r#"<a class="gl-float-right" title="New Issue" href="/{path}/-/issues/new?issue%5Bmilestone_id%5D={}">New issue</a>"#,
                m.id
            )
        } else {
            String::new()
        },
        iid = m.iid,
        title = escape(&m.title),
        query = encoded(&m.title),
        mr_milestone = if ctx.scope().group().is_some() {
            "milestone"
        } else {
            "milestone_title"
        },
        group = ctx.scope().group().is_some(),
        sidebar_offset = if ctx.scope().group().is_some() {
            102
        } else {
            153
        },
        status = m.status(),
        variant = m.variant(),
        actions = actions,
        edit = edit,
        description = description,
        progress = m.progress(),
        issues = m.issues,
        closed_issues = m.done,
        open_issues = m.issues - m.done,
        reviews = contents.reviews.len(),
        closed_reviews = closed,
        merged_reviews = merged,
        open_reviews = contents.reviews.len() - closed - merged,
        participants = contents.participants.len(),
        labels = contents.labels.len(),
        estimate = estimate,
        spent = spent,
        start_date = date(m.start_date, "No start date"),
        due_date = date(m.due_date, "No due date"),
        start_label = m
            .start_date
            .map_or_else(|| "None".to_owned(), |d| d.to_string()),
        releases = releases,
        releases_count = release_count,
        dates = m.dates()
    ))
}

fn columns(path: &str, milestone: &str, items: &[Item], reviews: bool) -> String {
    let (kind, titles): (&str, &[(&str, &str)]) = if reviews {
        (
            "merge_requests",
            &[
                ("Work in progress (open and unassigned)", ""),
                ("Waiting for merge (open and assigned)", ""),
                ("Rejected (closed)", ""),
                ("Merged", ""),
            ],
        )
    } else {
        (
            "work_items",
            &[
                ("Unstarted", "(open and unassigned)"),
                ("Ongoing", "(open and assigned)"),
                ("Completed", "(closed)"),
            ],
        )
    };
    let mut html = String::from(r#"<div class="row gl-mt-3">"#);
    for (column, (heading, caption)) in titles.iter().enumerate() {
        let mut count = 0;
        let mut rows = String::new();
        for item in items.iter().filter(|r| r.column() == column) {
            count += 1;
            rows.push_str(&item.row(path, milestone));
        }
        html.push_str(&format!(
            include_str!("../../../../web/planning/milestone_column.html"),
            icons = SPRITE,
            heading = heading,
            caption = caption,
            count = count,
            width = 12 / titles.len(),
            kind = kind,
            state = ["unassigned", "ongoing", "closed", "merged"][column],
            items = rows
        ));
    }
    html.push_str("</div>");
    html
}

fn participant(username: &str, display: &str, id: i64) -> String {
    let user = escape(username);
    let title = escape(display);
    let label = if display.chars().count() > 40 {
        let prefix: String = display.chars().take(37).collect();
        format!("{}...", escape(&prefix))
    } else {
        title.clone()
    };
    format!(
        r#"<li><a href="/{user}" title="{title}" class="gl-flex"><img class="avatar s32 gl-mr-3" alt="" src="/api/v4/users/{id}/avatar"><div class="gl-flex gl-flex-col"><strong>{label}</strong><small class="gl-text-default">{user}</small></div></a></li>"#
    )
}

pub(super) async fn tab(
    app: &App,
    ctx: &Context,
    m: &Milestone,
    path: &str,
    key: &str,
) -> WebResult<String> {
    let contents = Contents::load(app, ctx, m).await?;
    match key {
        "issues.json" => Ok(columns(path, &m.title, &contents.issues, false)),
        "merge_requests.json" => Ok(columns(path, &m.title, &contents.reviews, true)),
        "participants.json" => {
            let mut html = String::from(r#"<ul class="bordered-list">"#);
            let users: Vec<(String, String, i64)> = sqlx::query_as(
                "SELECT username,coalesce(display_name,username),api_id FROM accounts
                 WHERE api_id=ANY($1) ORDER BY username",
            )
            .bind(contents.participants.into_iter().collect::<Vec<_>>())
            .fetch_all(&app.db)
            .await
            .map_err(internal)?;
            for (name, display, id) in users {
                html.push_str(&participant(&name, &display, id));
            }
            html.push_str("</ul>");
            Ok(html)
        }
        "labels.json" => {
            if contents.labels.is_empty() {
                return Ok(
                    include_str!("../../../../web/planning/milestone_empty_labels.html").to_owned(),
                );
            }
            let mut html = String::from(r#"<ul class="manage-labels-list gl-px-0 gl-mb-0">"#);
            for (label, open, closed) in contents.labels.into_values() {
                let href = format!(
                    "/{path}/-/work_items?milestone_title={}&amp;label_name%5B%5D={}",
                    encoded(&m.title),
                    encoded(&label.name)
                );
                html.push_str(&format!(r#"<li class="gl-list-none gl-border-b gl-px-5 gl-py-4 gl-gap-5 gl-items-baseline last-of-type:gl-border-b-0 @md/panel:gl-flex">
<div class="gl-shrink-0 gl-grow gl-mb-4 @md/panel:gl-w-20 @md/panel:gl-mb-0">{}</div><div class="gl-w-full gl-mb-4 @md/panel:gl-mb-0">{}</div>
<a class="gl-button btn btn-link" href="{href}&amp;state=opened">{open} Open {}</a><a class="gl-button btn btn-link" href="{href}&amp;state=closed">{closed} Closed {}</a></li>"#,
                    badge(&label.name,&label.color,&href),crate::v4::labels::description_html(&label.description),
                    if open==1 {"issue"} else {"issues"},if closed==1 {"issue"} else {"issues"}));
            }
            html.push_str("</ul>");
            Ok(html)
        }
        _ => Err(missing()),
    }
}

#[cfg(test)]
mod tests {
    use super::participant;

    #[test]
    fn participant_truncates_before_escaping_and_keeps_the_full_title() {
        let prefix = "é".repeat(36);
        let full = format!("{prefix}&<>");
        let row = participant("reader", &format!("{full}x"), 7);
        assert!(row.contains(&format!("<strong>{prefix}&amp;&lt;&gt;x</strong>")));
        let row = participant("reader", &format!(r#"{full}x""#), 7);
        assert!(row.contains(&format!("<strong>{prefix}&amp;...</strong>")));
        assert!(row.contains(&format!(r#"title="{prefix}&amp;&lt;&gt;x&quot;""#)));
    }
}
