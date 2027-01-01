//! GitLab FOSS 19.6.2 projects/forks and shared/projects/list templates.
use super::{Project, unlink};
use crate::{
    App,
    access::{Permission, WebResult, internal, missing},
    project_contribution,
    repository::Repo,
    sessions,
    v4::{
        bad_request, issues,
        web_repository::{
            markdown,
            stock_shell::{self, scripts},
        },
    },
    web::escape,
};
use axum::{
    Form,
    extract::{Path, Query, State},
    http::{HeaderMap, Uri},
    response::{Redirect, Response},
};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::json;
use uuid::Uuid;

const ICONS: &str =
    "/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg";
const PER_PAGE: i64 = 20;

pub(super) async fn render(
    app: &App,
    headers: &HeaderMap,
    uri: &Uri,
    project: &Project,
    actor: &str,
    new: bool,
) -> WebResult<Response> {
    let lang = sessions::page_locale(headers);
    let path = escape(&format!("{}/{}", project.owner, project.name));
    let (body, assets, id, title) = if new {
        // Fork snapshots are private in GitCrab. CE disables other visibility levels.
        let body = format!(
            include_str!("../../../web/forks/new.html"),
            path = path,
            id = project.api_id,
            branch = escape(&project.default_branch),
            slug = escape(&project.name),
            name = escape(&project.display_name),
            description = escape(&project.description),
            visibility = escape(&project.visibility)
        );
        (
            body,
            scripts(&["pages.projects.forks.new"]),
            "projects:forks:new",
            if lang == "ru" {
                "Создать форк проекта"
            } else {
                "Fork project"
            },
        )
    } else {
        let Query(filters) =
            Query::<Filters>::try_from_uri(uri).map_err(|_| bad_request("Invalid fork filters"))?;
        let body = filters
            .list(
                app,
                project,
                actor,
                &format!("/{path}/-/forks"),
                lang == "ru",
            )
            .await?;
        (
            body,
            String::new(),
            "projects:forks:index",
            if lang == "ru" { "Форки" } else { "Forks" },
        )
    };
    stock_shell::render(
        app,
        project,
        actor,
        stock_shell::Page {
            lang,
            active: "forks",
            body: &body,
            assets: &assets,
            id,
            type_id: "",
            title: &format!("{title} · {}", project.display_name),
            reference: None,
            globals: None,
        },
    )
    .await
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Filters {
    filter_projects: String,
    sort: String,
    page: Option<u32>,
}

#[derive(sqlx::FromRow)]
struct Fork {
    id: Uuid,
    name: String,
    full_path: String,
    namespace: String,
    description: String,
    visibility: String,
    access: Option<i32>,
    creator: i64,
    can_read_code: bool,
    stars: i64,
    forks: i64,
    issues: Option<i64>,
    updated: DateTime<Utc>,
}

impl Filters {
    fn url(&self, base: &str, sort: &str, page: u32) -> String {
        let mut query = url::form_urlencoded::Serializer::new(String::new());
        if !self.filter_projects.is_empty() {
            query.append_pair("filter_projects", &self.filter_projects);
        }
        query.append_pair("sort", sort);
        if page > 1 {
            query.append_pair("page", &page.to_string());
        }
        format!("{base}?{}", query.finish())
    }

    async fn list(
        &self,
        app: &App,
        project: &Project,
        actor: &str,
        base: &str,
        ru: bool,
    ) -> WebResult<String> {
        let page = self.page.unwrap_or(1);
        if page == 0 {
            return Err(bad_request("Invalid page"));
        }
        let (sort, reverse, order) = match self.sort.as_str() {
            "" | "created_date" | "created_desc" => {
                ("created_desc", "created_asc", "source.created_at DESC")
            }
            "created_asc" => ("created_asc", "created_desc", "source.created_at ASC"),
            "latest_activity_desc" => (
                "latest_activity_desc",
                "latest_activity_asc",
                "source.last_activity_at DESC",
            ),
            "latest_activity_asc" => (
                "latest_activity_asc",
                "latest_activity_desc",
                "source.last_activity_at ASC",
            ),
            _ => return Err(bad_request("Invalid fork order")),
        };
        let mut tx = issues::snapshot(&app.db).await?;
        // Never count private fork relationships outside the viewer's accessible projects.
        let (public, internal_count, private): (i64, i64, i64) = sqlx::query_as(
            "SELECT count(*) FILTER (WHERE p.visibility='public'),
                    count(*) FILTER (WHERE p.visibility='internal'),
                    count(*) FILTER (WHERE p.visibility='private')
             FROM forge_visible_projects($1) p JOIN project_forks f ON f.project_id=p.id
             WHERE f.parent_id=$2",
        )
        .bind(actor)
        .bind(project.id)
        .fetch_one(&mut *tx)
        .await
        .map_err(internal)?;
        let mut rows: Vec<Fork> = sqlx::query_as(&format!(
            "SELECT p.id,p.display_name AS name,p.owner||'/'||p.name AS full_path,
                  (SELECT string_agg(ancestor.name,' / ' ORDER BY k.ordinality)
                    FROM unnest(n.traversal_ids) WITH ORDINALITY k(id,ordinality)
                    JOIN namespaces ancestor ON ancestor.id=k.id) AS namespace,
                  p.description,p.visibility,greatest(p.direct_level,p.group_level) AS access,
                  creator.api_id AS creator,forge_repository_code_readable(p.id,$1) AS can_read_code,
                  (SELECT count(*) FROM project_stars WHERE project_id=p.id) AS stars,
                  (SELECT count(*) FROM project_forks sub JOIN forge_readable_projects($1) v ON v.id=sub.project_id
                   WHERE sub.parent_id=p.id) AS forks,forge_project_open_issues_count(p.id,$1) AS issues,
                  source.last_activity_at AS updated
             FROM forge_visible_projects($1) p JOIN project_forks f ON f.project_id=p.id
             JOIN forge_projects source ON source.id=p.id JOIN accounts creator ON creator.username=f.creator
             JOIN namespaces n ON n.id=p.namespace_id
             WHERE f.parent_id=$2 AND ($3='' OR strpos(lower(p.owner||'/'||p.name),lower($3))>0
                OR strpos(lower(p.display_name),lower($3))>0 OR strpos(lower(n.name),lower($3))>0)
             ORDER BY {order},p.api_id DESC LIMIT $4 OFFSET $5"
        ))
        .bind(actor)
        .bind(project.id)
        .bind(&self.filter_projects)
        .bind(PER_PAGE + 1)
        .bind(i64::from(page - 1) * PER_PAGE)
        .fetch_all(&mut *tx)
        .await
        .map_err(internal)?;
        tx.commit().await.map_err(internal)?;
        let next = rows.len() > PER_PAGE as usize;
        rows.truncate(PER_PAGE as usize);
        let text = |en, rus| if ru { rus } else { en };
        let mut projects = if rows.is_empty() {
            format!(
                include_str!("../../../web/forks/empty.html"),
                message = text(
                    "There are no projects available to be displayed here",
                    "Нет доступных проектов для отображения"
                )
            )
        } else {
            let mut list =
                String::from(r#"<ul class="projects-list gl-text-subtle gl-w-full gl-my-2">"#);
            for row in rows {
                list.push_str(&row.render(app, actor, ru).await?);
            }
            list.push_str("</ul>");
            list
        };
        for (number, relation, label) in [
            (
                page.checked_sub(1).filter(|n| *n > 0),
                "prev",
                text("Previous", "Назад"),
            ),
            (
                page.checked_add(1).filter(|_| next),
                "next",
                text("Next", "Далее"),
            ),
        ] {
            if let Some(number) = number {
                let link = escape(&self.url(base, sort, number));
                projects.push_str(&format!(
                    r#"<a class="gl-button btn" rel="{relation}" href="{link}">{label}</a>"#
                ));
            }
        }
        let action = if project_contribution::allowed(actor, project.code_visible()) {
            format!(
                r#"<a title="{}" class="gl-button btn btn-md btn-confirm @md/panel:gl-ml-3 gl-mt-3 @md/panel:gl-mt-0" href="{base}/new"><svg class="s16 gl-icon gl-button-icon" data-testid="fork-icon"><use href="{ICONS}#fork"></use></svg><span class="gl-button-text">{}</span></a>"#,
                text("Fork project", "Создать форк проекта"),
                text("Fork", "Форк")
            )
        } else {
            String::new()
        };
        let created = text("Created date", "Дата создания");
        let updated = text("Updated date", "Дата обновления");
        let items = json!([
            {"value":"created_date","text":created,"href":self.url(base,"created_desc",1)},
            {"value":"latest_activity_desc","text":updated,"href":self.url(base,"latest_activity_desc",1)}
        ]);
        let total = public + internal_count + private;
        let counts = if ru {
            format!(
                "Форки: {total}, публичные: {public}, внутренние: {internal_count}, приватные: {private}"
            )
        } else {
            format!(
                "{total} {}: {public} public, {internal_count} internal, and {private} private",
                if total == 1 { "fork" } else { "forks" }
            )
        };
        let by_date = sort.starts_with("created");
        Ok(format!(
            include_str!("../../../web/forks/index.html"),
            counts = counts,
            base = base,
            search = text("Search forks", "Поиск форков"),
            filter = escape(&self.filter_projects),
            sort = sort,
            items = escape(&items.to_string()),
            selected = if by_date {
                "created_date"
            } else {
                "latest_activity_desc"
            },
            label = if by_date { created } else { updated },
            icons = ICONS,
            direction = text("Sort direction", "Направление сортировки"),
            reverse = escape(&self.url(base, reverse, 1)),
            icon = if sort.ends_with("desc") {
                "sort-highest"
            } else {
                "sort-lowest"
            },
            action = action,
            projects = projects
        ))
    }
}

impl Fork {
    async fn description(&self, app: &App, actor: &str, path: &str) -> WebResult<String> {
        if self.can_read_code {
            let repo = Repo::authorized(app, actor.to_owned(), self.id, Permission::Read)?;
            if let Some(raw) = repo
                .output(
                    &["log", "-1", "--format=%H%x00%s", "HEAD", "--"],
                    crate::repository::LIST_LIMIT,
                )
                .await?
                && let Some((sha, title)) = String::from_utf8_lossy(&raw).trim().split_once('\0')
            {
                return Ok(format!(
                    r#"<a class="commit-row-message" href="{path}/-/commit/{}">{}</a>"#,
                    escape(sha),
                    escape(title)
                ));
            }
        }
        Ok(markdown::render(&self.description))
    }

    async fn render(&self, app: &App, actor: &str, ru: bool) -> WebResult<String> {
        let text = |en, rus| if ru { rus } else { en };
        let name = escape(&self.name);
        let path = escape(&format!("/{}", self.full_path));
        let description = self.description(app, actor, &path).await?;
        let description = if description.is_empty() {
            String::new()
        } else {
            format!(
                r#"<div class="description gl-overflow-hidden gl-mr-3 gl-mt-2 gl-text-sm">{description}</div>"#
            )
        };
        let (icon, visibility) = match self.visibility.as_str() {
            "public" => (
                "earth",
                text(
                    "Public - The project can be accessed without any authentication.",
                    "Публичный — проект доступен без входа.",
                ),
            ),
            "internal" => (
                "shield",
                text(
                    "Internal - The project can be accessed by any logged in user except external users.",
                    "Внутренний — проект доступен вошедшим пользователям, кроме внешних.",
                ),
            ),
            _ => (
                "lock",
                text(
                    "Private - Project access must be granted explicitly to each user. If this project is part of a group, access is granted to members of the group.",
                    "Приватный — доступ к проекту предоставляется явно.",
                ),
            ),
        };
        let role = match self.access {
            Some(50) => "Owner",
            Some(40) => "Maintainer",
            Some(30) => "Developer",
            Some(20) => "Reporter",
            Some(15) => "Planner",
            Some(10) => "Guest",
            _ => "",
        };
        let role = if role.is_empty() {
            String::new()
        } else {
            format!(
                r#"<span class="gl-badge badge badge-pill badge-neutral" data-testid="user-access-role"><span class="gl-badge-content">{role}</span></span>"#
            )
        };
        let time = self.updated.to_rfc3339();
        let updated = format!(
            r#"<span>{} <time class="js-timeago" title="{time}" datetime="{time}" tabindex="0" data-toggle="tooltip" data-placement="top" data-container="body">{time}</time></span>"#,
            text("Updated", "Обновлено")
        );
        let badge = |class: &str, icon: &str, label: &str, url: &str, count: i64| {
            format!(
                r#"<a class="gl-flex gl-items-center !gl-text-inherit icon-wrapper has-tooltip {class}" title="{label}" data-container="body" data-placement="top" aria-label="{label} {count}" href="{path}{url}"><svg class="s14 gl-mr-2" data-testid="{icon}-icon"><use href="{ICONS}#{icon}"></use></svg>{count}</a>"#
            )
        };
        let stars = badge("stars", "star-o", text("Stars", "Звёзды"), "", self.stars);
        let forks = if self.can_read_code {
            badge(
                "forks",
                "fork",
                text("Forks", "Форки"),
                "/-/forks",
                self.forks,
            )
        } else {
            String::new()
        };
        let issues = self
            .issues
            .map(|n| {
                badge(
                    "issues",
                    "work-item-issue",
                    text("Issues", "Задачи"),
                    "/-/work_items",
                    n,
                )
            })
            .unwrap_or_default();
        Ok(format!(
            include_str!("../../../web/forks/project.html"),
            path = path,
            creator = self.creator,
            name = name,
            namespace = escape(&self.namespace),
            view = if ru {
                format!("Открыть проект {name}")
            } else {
                format!("View {name} project")
            },
            role = role,
            icon = icon,
            icons = ICONS,
            visibility = visibility,
            description = description,
            stars = stars,
            forks = forks,
            issues = issues,
            updated = updated
        ))
    }
}

// GitLab's projects/_remove_fork card belongs in the general settings page.
pub(in crate::v4) async fn settings(
    app: &App,
    project: &Project,
    actor: &str,
    lang: &str,
) -> WebResult<String> {
    if project.role != "owner" || actor.is_empty() {
        return Ok(String::new());
    }
    let linked: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT FROM project_forks f WHERE f.project_id=$1
        OR (f.parent_id=$1 AND f.project_id IN (SELECT id FROM forge_visible_projects($2))))",
    )
    .bind(project.id)
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    if !linked {
        return Ok(String::new());
    }
    let path = escape(&format!("{}/{}", project.owner, project.name));
    let full_name = escape(&format!(
        "{} / {}",
        project.namespace_full_name, project.display_name
    ));
    let ru = lang == "ru";
    let card = format!(
        include_str!("../../../web/forks/remove.html"),
        path = path,
        slug = escape(&project.name),
        title = if ru {
            "Удалить связь с форком"
        } else {
            "Remove fork relationship"
        },
        message = if ru {
            "Будут удалены связи с родительским проектом и прямыми форками."
        } else {
            "This will remove the fork relationship between this project, its parent and its direct forks."
        },
        warning = if ru {
            "Восстановить связь можно только через API."
        } else {
            "After it is removed, the fork relationship can only be restored by using the API. This project will no longer be able to receive or send merge requests to the upstream project or other forks."
        },
        question = if ru {
            format!("Удалить связь с форком для проекта {full_name}?")
        } else {
            format!(
                "You are going to remove the fork relationship from {full_name}. Are you ABSOLUTELY sure?"
            )
        }
    );
    Ok(card)
}

#[derive(Deserialize)]
pub(super) struct Remove {
    #[serde(rename = "_method")]
    method: String,
}

pub(super) async fn remove_fork(
    State(app): State<App>,
    Path((owner, name)): Path<(String, String)>,
    headers: HeaderMap,
    Form(form): Form<Remove>,
) -> WebResult<Redirect> {
    if form.method != "delete"
        || !sessions::same_origin(&app, &headers)
        || sessions::browser_session_digest(&headers).is_none()
    {
        return Err(missing());
    }
    let path = format!("{owner}/{name}");
    unlink(State(app), Path(path.clone()), headers).await?;
    Ok(Redirect::to(&format!("/{path}/edit")))
}
