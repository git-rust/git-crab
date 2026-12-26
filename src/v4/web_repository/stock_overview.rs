mod sidebar;
use super::{markdown, stock_shell::with_path};
use crate::{
    App,
    access::{Permission, WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    v4::{Project, project_summary},
    web::escape,
};
use chrono::{DateTime, Datelike, Utc};
use std::fmt::Write as _;

const ICONS: &str =
    "/assets/icons-c33971e20f30a791de3ca935bad7098d65eac64b537ff98fed28c2589f917fd9.svg";

pub(super) struct Overview {
    pub body: String,
    pub actions: String,
}

pub(super) enum View<'a> {
    Files(&'a Repo, &'a str),
    Empty(&'a Repo),
    Activity(&'a axum::http::HeaderMap),
}

pub(super) async fn build(
    app: &App,
    project: &Project,
    actor: &str,
    lang: &str,
    view: View<'_>,
) -> WebResult<Overview> {
    let full_path = format!("{}/{}", project.owner, project.name);
    let root = with_path(&app.origin, full_path.split('/'))?;
    let empty = matches!(view, View::Empty(_));
    let can_read = project.code_visible();
    let meta = project_summary::full(app, actor, project).await?;
    let ci_enabled = meta["builds_access_level"] != "disabled";
    let instructions;
    let mut details = sidebar::Sidebar::default();
    let (repository, stats) = match view {
        View::Files(repo, body) => {
            let (counts, info) = tokio::try_join!(
                statistics(repo, project),
                sidebar::build(app, project, repo, root.path(), lang, false, ci_enabled)
            )?;
            details = info;
            (body, counts)
        }
        View::Empty(repo) => {
            let writable = repo.permission >= Permission::Write && {
                let mut connection = app.db.acquire().await.map_err(internal)?;
                crate::v4::lifecycle::is_writable(&mut connection, project.id).await?
            };
            instructions = empty_repository(app, project, lang, writable)?;
            details =
                sidebar::build(app, project, repo, root.path(), lang, true, ci_enabled).await?;
            (instructions.as_str(), [0; 3])
        }
        View::Activity(headers) => {
            instructions = crate::v4::dashboard::activity::project_page(headers, lang, root.path());
            (instructions.as_str(), [0; 3])
        }
    };
    let (starred, notification_level): (bool, String) = sqlx::query_as(
        "SELECT EXISTS(SELECT FROM project_stars WHERE project_id=$1 AND username=$2),
            coalesce((SELECT level FROM account_scoped_notification_settings
                WHERE project_id=$1 AND username=$2 AND namespace_id IS NULL),'global')",
    )
    .bind(project.id)
    .bind(actor)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let created: DateTime<Utc> =
        serde_json::from_value(meta["created_at"].clone()).map_err(internal)?;
    let (information, created_label, read_more, expand) = if lang == "ru" {
        (
            "Информация о проекте",
            "Создан",
            "Читать далее",
            "Развернуть информацию о проекте",
        )
    } else {
        (
            "Project information",
            "Created on",
            "Read more",
            "Expand project information",
        )
    };
    let date = formatted_date(created, lang);
    let mut description = String::new();
    if !project.description.is_empty() {
        let markdown = markdown::render(&project.description);
        description = format!(
            r#"<div class="home-panel-description gl-break-words">
<div class="home-panel-description-markdown read-more-container" itemprop="description" data-read-more-height="320">
<div class="read-more-content read-more-content--has-scrim">{markdown}</div>
<div class="js-read-more-trigger gl-hidden gl-w-full gl-h-8 gl-absolute gl-bottom-0 gl-z-2 gl-bg-default">
<button aria-label="{expand}" type="button" class="gl-button btn btn-md btn-link"><span class="gl-button-text">
<svg class="s14" data-testid="chevron-down-icon"><use href="{ICONS}#chevron-down"></use></svg>
{read_more}</span></button></div></div></div>"#
        );
    }
    let mut topics = String::new();
    if let Some(items) = meta["topics"].as_array().filter(|items| !items.is_empty()) {
        topics.push_str(r#"<div class="gl-mb-5"><ul class="gl-flex gl-flex-wrap gl-gap-2 gl-list-none gl-p-0">"#);
        for topic in items.iter().filter_map(|item| item.as_str()) {
            write!(
                topics,
                r#"<li class="gl-badge badge badge-pill badge-muted">{}</li>"#,
                escape(topic)
            )
            .expect("writing HTML to a String");
        }
        topics.push_str("</ul></div>");
    }
    let branches = format!("{}/-/branches", root.path());
    let tags = format!("{}/-/tags", root.path());
    let history = with_path(
        &app.origin,
        full_path
            .split('/')
            .chain(["-", "commits"])
            .chain(project.default_branch.split('/')),
    )?;
    let labels = if lang == "ru" {
        [
            ["коммит", "коммита", "коммитов"],
            ["ветка", "ветки", "веток"],
            ["тег", "тега", "тегов"],
        ]
    } else {
        [
            ["Commit", "Commits", "Commits"],
            ["Branch", "Branches", "Branches"],
            ["Tag", "Tags", "Tags"],
        ]
    };
    let mut entries = String::new();
    for (count, (icon, path, words)) in stats.into_iter().zip([
        ("commit", history.path(), labels[0]),
        ("branch", branches.as_str(), labels[1]),
        ("label", tags.as_str(), labels[2]),
    ]) {
        statistic(&mut entries, lang, count, icon, path, words);
    }
    let sidebar::Sidebar {
        languages,
        extra_stats,
        buttons,
    } = details;
    let statistics = if can_read && !empty {
        format!(
            r#"<div class="project-page-sidebar-block gl-py-4 gl-border-b gl-border-b-subtle">
<nav class="project-stats"><ul class="nav gl-gap-y-2 gl-gap-x-5">{entries}{extra_stats}</ul></nav></div>
"#
        )
    } else {
        String::new()
    };
    let content_class = if can_read {
        "project-show-files"
    } else {
        "project-show-activity"
    };
    let name = escape(&project.display_name);
    let initial = escape(
        &project
            .display_name
            .chars()
            .next()
            .unwrap_or_default()
            .to_uppercase()
            .collect::<String>(),
    );
    let (visibility_icon, en, ru) = match project.visibility.as_str() {
        "public" => (
            "earth",
            "Public - The project can be accessed without any authentication.",
            "Публичный — проект доступен без входа.",
        ),
        "internal" => (
            "shield",
            "Internal - The project can be accessed by any logged in user except external users.",
            "Внутренний — проект доступен вошедшим пользователям, кроме внешних.",
        ),
        _ => (
            "lock",
            "Private - Project access must be granted explicitly to each user. If this project is part of a group, access is granted to members of the group.",
            "Приватный — доступ к проекту предоставляется явно.",
        ),
    };
    let visibility = sprite(visibility_icon, "gl-fill-icon-subtle");
    let visibility_label = escape(if lang == "ru" { ru } else { en });
    let project_id = project.api_id;
    let avatar_color = project_id.rem_euclid(7) + 1;
    let identifier = if lang == "ru" {
        "ID проекта"
    } else {
        "Project ID"
    };
    let body = format!(
        r#"<div class="gl-base-layout project-home-layout">
<header class="gl-flex gl-flex-wrap gl-items-center gl-justify-between gl-gap-y-3 gl-mt-2 gl-mb-5">
<div class="gl-flex gl-flex-wrap gl-justify-between gl-gap-x-5 gl-gap-y-3 gl-w-full @md/panel:gl-flex-nowrap">
<h1 class="gl-heading-1 !gl-m-0" data-testid="page-heading">
<span class="gl-flex gl-items-center gl-gap-4 gl-pt-2 -gl-mb-5">
<span class="gl-avatar gl-avatar-s48 gl-avatar-identicon gl-avatar-identicon-bg{avatar_color} gl-font-normal gl-self-start gl-shrink-0" itemprop="image" aria-hidden="true">{initial}</span>
<span class="gl-flex gl-items-center gl-flex-wrap gl-gap-x-3 gl-gap-y-1 gl-break-anywhere">
<span data-testid="project-name-content" itemprop="name">{name}</span>
<button type="button" class="has-tooltip gl-border-0 gl-bg-transparent gl-p-0 gl-leading-0 gl-text-inherit visibility-icon gl-inline-flex"
 data-container="body" data-placement="top" aria-label="{visibility_label}" title="{visibility_label}">{visibility}</button>
</span></span></h1></div></header>
<div data-testid="base-layout-content">
<div class="gl-detail-layout-container gl-detail-layout-container-has-sidebar" data-testid="detail-layout-container">
<div class="gl-detail-layout-sidebar" data-testid="detail-layout-sidebar">
<div class="project-home-sidebar js-show-on-project-root">
<aside class="project-page-sidebar" data-testid="project-page-sidebar">
<div class="project-page-sidebar-block home-panel-home-desc gl-py-4 gl-border-b gl-border-b-subtle">
<h2 class="gl-text-base gl-font-bold gl-leading-reset gl-text-heading gl-m-0 gl-mb-1">{information}</h2>
<span class="gl-sr-only" itemprop="identifier" data-testid="project-id-content">{identifier}: {project_id}</span>
{description}{topics}{languages}</div>
{statistics}{buttons}
<div class="project-page-sidebar-block gl-pt-4">
<p class="gl-font-bold gl-text-strong gl-m-0 gl-mb-1">{created_label}</p><span>{date}</span></div>
</aside></div></div>
<div class="gl-detail-layout-content" data-testid="detail-layout-content"><div class="{content_class}">{repository}</div></div>
</div></div></div>"#
    );
    let actions = format!(
        r#"<div class="js-show-on-project-root"><div id="js-home-panel"
 data-can-read-project="true" data-can-read-code="{can_read}" data-is-project-empty="{empty}"
 data-project-id="{project_id}" data-project-full-path="{full_path}"
 data-can-request-access="false" data-can-withdraw-access-request="false"
 data-request-access-path="" data-withdraw-access-request-path="" data-dashboard-path="/dashboard/projects"
 data-can-fork-project="{can_fork}" data-forks-count="{forks}" data-project-forks-url="{root}/-/forks"
 data-new-fork-url="{root}/-/forks/new"
 data-emails-disabled="{disabled}" data-notification-dropdown-items="{choices}" data-notification-level="{level}"
 data-notification-help-page-path="/help/user/profile/notifications.md"
 data-starred="{starred}" data-star-count="{stars}" data-sign-in-path="/users/sign_in?redirect_to_referer=yes"></div></div>"#,
        full_path = escape(&full_path),
        root = escape(root.path()),
        disabled = actor.is_empty(),
        choices = crate::v4::notification_settings::dropdown_items(true),
        level = escape(&notification_level),
        can_fork = crate::project_contribution::allowed(actor, can_read),
        stars = meta["star_count"].as_u64().unwrap_or_default(),
        forks = meta["forks_count"].as_u64().unwrap_or_default(),
    );
    Ok(Overview { body, actions })
}

// projects/empty.html.haml and _empty_git_instructions.html.haml, GitLab CE.
fn empty_repository(app: &App, project: &Project, lang: &str, writable: bool) -> WebResult<String> {
    let text = |en, ru| if lang == "ru" { ru } else { en };
    let path = format!("{}/{}", project.owner, project.name);
    let clone_url = with_path(&app.origin, format!("{path}.git").split('/'))?;
    let heading = text(
        "The repository for this project is empty",
        "Репозиторий этого проекта пуст",
    );
    let mut body = format!(
        r#"<div id="js-project-show-empty-page" class="gl-card gl-mb-5"><div class="gl-card-body gl-p-5">
<h2 class="gl-text-lg gl-my-0">{heading}</h2>"#
    );
    if writable {
        let new_file = with_path(
            &app.origin,
            path.split('/')
                .chain(["-", "new"])
                .chain(project.default_branch.split('/')),
        )?;
        write!(
            body,
            r#"<p class="gl-m-0 gl-mt-2 gl-text-subtle">{}</p>
<a class="gl-button btn btn-confirm gl-mt-4" href="{}">{}</a>"#,
            text(
                "To get started, clone the repository or upload some files.",
                "Для начала клонируйте репозиторий или загрузите файлы."
            ),
            escape(new_file.path()),
            text("New file", "Новый файл")
        )
        .unwrap();
    }
    body.push_str("</div></div>");
    let quote = |value: &str| escape(&format!("'{}'", value.replace('\'', "'\\''")));
    let clone = quote(clone_url.as_str());
    let name = quote(&project.name);
    let branch = quote(&project.default_branch);
    write!(body,r#"<h2>{}</h2><pre class="code js-syntax-highlight">git clone <span class="js-clone">{clone}</span></pre>"#,
        text("Command line instructions","Инструкции для командной строки")).unwrap();
    if writable {
        write!(
            body,
            r#"<h4>{}</h4><pre class="code js-syntax-highlight">cd {name}
git switch --create {branch}
touch README.md
git add README.md
git commit -m "add README"
git push --set-upstream origin {branch}</pre>
<h4>{}</h4><pre class="code js-syntax-highlight">cd existing_folder
git init --initial-branch={branch}
git remote add origin {clone}
git add .
git commit -m "Initial commit"
git push --set-upstream origin {branch}</pre>"#,
            text("Create a new repository", "Создать новый репозиторий"),
            text("Push an existing folder", "Отправить существующую папку")
        )
        .unwrap();
    }
    Ok(body)
}

fn statistic(
    entries: &mut String,
    lang: &str,
    count: usize,
    icon: &str,
    path: &str,
    words: [&str; 3],
) {
    let form = if lang == "ru" && (11..=14).contains(&(count % 100)) {
        2
    } else if (if lang == "ru" { count % 10 } else { count }) == 1 {
        0
    } else if lang == "ru" && (2..=4).contains(&(count % 10)) {
        1
    } else {
        2
    };
    let mut count = count.to_string();
    let mut split = count.len();
    while split > 3 {
        split -= 3;
        count.insert(split, if lang == "ru" { '\u{a0}' } else { ',' });
    }
    write!(
        entries,
        r#"<li class="nav-item gl-leading-1"><a class="nav-link stat-link !gl-px-0 !gl-pb-2" href="{}">{}<strong class="project-stat-value">{count}</strong> {}</a></li>"#,
        escape(path),
        sprite(icon, "gl-fill-icon-subtle gl-mr-3"),
        words[form],
    )
    .expect("writing HTML to a String");
}

async fn statistics(repo: &Repo, project: &Project) -> WebResult<[usize; 3]> {
    let head = format!("refs/heads/{}", project.default_branch);
    let args = ["rev-list", "--count", &head, "--"];
    let (commits, refs) = tokio::try_join!(
        repo.output(&args, 64),
        repo.read(
            &[
                "for-each-ref",
                "--format=%(refname)",
                "refs/heads/",
                "refs/tags/"
            ],
            LIST_LIMIT
        ),
    )?;
    let commits = commits.as_deref().map_or(Ok(0), |value| {
        std::str::from_utf8(value)
            .map_err(internal)?
            .trim()
            .parse()
            .map_err(internal)
    })?;
    let mut branches = 0;
    let mut tags = 0;
    for reference in refs.split(|byte| *byte == b'\n') {
        branches += usize::from(reference.starts_with(b"refs/heads/"));
        tags += usize::from(reference.starts_with(b"refs/tags/"));
    }
    Ok([commits, branches, tags])
}

pub(super) fn sprite(icon: &str, classes: &str) -> String {
    format!(
        r#"<svg class="gl-icon s16 {classes}" aria-hidden="true"><use href="{ICONS}#{icon}"></use></svg>"#
    )
}

fn formatted_date(date: DateTime<Utc>, lang: &str) -> String {
    if lang == "ru" {
        let months = [
            "января",
            "февраля",
            "марта",
            "апреля",
            "мая",
            "июня",
            "июля",
            "августа",
            "сентября",
            "октября",
            "ноября",
            "декабря",
        ];
        format!(
            "{} {} {} г.",
            date.day(),
            months[date.month0() as usize],
            date.year()
        )
    } else {
        date.format("%B %-d, %Y").to_string()
    }
}
