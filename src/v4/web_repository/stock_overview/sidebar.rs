//! CE projects/_sidebar and _stat_anchor_list, restricted to implemented project features.
use super::{sprite, with_path};
use crate::{
    App,
    access::{Permission, WebResult, internal},
    repository::{LIST_LIMIT, Repo},
    v4::{Project, housekeeping, lifecycle, wiki::web as wiki},
    web::escape,
};
use std::{fmt::Write, time::Duration};

#[derive(Default)]
pub(super) struct Sidebar {
    pub languages: String,
    pub extra_stats: String,
    pub buttons: String,
}

pub(super) struct Settings {
    pub empty: bool,
    pub shortcuts: bool,
    pub ci_enabled: bool,
}

fn files(tree: &[u8], description: bool) -> (String, Vec<&str>) {
    let (sizes, root) = crate::v4::languages::analyze(tree);
    let mut bar = String::new();
    if !sizes.is_empty() {
        let margin = if description { "" } else { " gl-mt-3" };
        write!(bar,r#"<div class="gl-mb-2{margin}"><div class="progress repository-languages-bar js-show-on-project-root">"#).unwrap();
        let total: u64 = sizes.values().sum();
        let mut ordered: Vec<_> = sizes.into_iter().collect();
        ordered.sort_by_key(|(_, size)| std::cmp::Reverse(*size));
        for ((name, color), bytes) in ordered {
            let percent = 100.0 * bytes as f64 / total as f64;
            let title = escape(&format!(
                r#"<span class="repository-language-bar-tooltip-language">{name}</span>&nbsp;<span class="repository-language-bar-tooltip-share">{percent:.1}%</span>"#
            ));
            write!(bar, r#"<div class="progress-bar has-tooltip" style="width: {percent:.2}%; background-color:{color}" data-html="true" title="{title}"></div>"#).unwrap();
        }
        bar.push_str("</div></div>");
    }
    (bar, root)
}

async fn storage(app: &App, repo: &Repo, lang: &str) -> Option<String> {
    let usage = housekeeping::statistics(app, repo.id, &repo.actor)
        .await
        .ok()?;
    let mut bytes = usage["storage_size"].as_u64()?;
    if usage["repository_size"].as_u64()? == 0 {
        // Housekeeping may not have measured the first push yet.
        let size = repo
            .read(&["rev-list", "--disk-usage", "--objects", "--all"], 64)
            .await
            .ok()?;
        bytes += std::str::from_utf8(&size)
            .ok()?
            .trim()
            .parse::<u64>()
            .ok()?;
    }
    let size = super::super::human_bytes(bytes);
    let label = if lang == "ru" {
        "Хранилище проекта"
    } else {
        "Project Storage"
    };
    let icon = sprite("disk", "gl-fill-icon-subtle gl-mr-3");
    Some(format!(
        r#"<li class="nav-item gl-leading-1"><div class="stat-text gl-flex gl-items-center !gl-px-0 !gl-pb-2 !gl-text-default">{icon}<strong class="project-stat-value">{size}</strong>&nbsp;{label}</div></li>"#
    ))
}

// CE ProjectPresenter#statistics_anchors places these after storage. Do not
// count an inaccessible resource or expose a link to a disabled page.
async fn additional_stats(
    app: &App,
    project: &Project,
    root: &str,
    lang: &str,
) -> WebResult<String> {
    let (release_link, environment_link) = tokio::try_join!(
        crate::v4::releases::check_read(app, project),
        super::super::stock_environment::show_link(app, project),
    )?;
    if !release_link && !environment_link {
        return Ok(String::new());
    }
    let (releases, environments): (i64, i64) = sqlx::query_as(
        "SELECT CASE WHEN $2 THEN (SELECT count(*) FROM project_releases WHERE project_id=$1) ELSE 0 END,
                CASE WHEN $3 THEN (SELECT count(*) FROM ci_environments
                    WHERE project_id=$1 AND state='available') ELSE 0 END",
    )
    .bind(project.id)
    .bind(release_link)
    .bind(environment_link)
    .fetch_one(&app.db)
    .await
    .map_err(internal)?;
    let mut html = String::new();
    if releases > 0 {
        super::statistic(
            &mut html,
            lang,
            releases as usize,
            "rocket-launch",
            &format!("{root}/-/releases"),
            if lang == "ru" {
                ["Релиз", "Релиза", "Релизов"]
            } else {
                ["Release", "Releases", "Releases"]
            },
        );
    }
    if environments > 0 {
        super::statistic(
            &mut html,
            lang,
            environments as usize,
            "environment",
            &format!("{root}/-/environments"),
            if lang == "ru" {
                ["Окружение", "Окружения", "Окружений"]
            } else {
                ["Environment", "Environments", "Environments"]
            },
        );
    }
    Ok(html)
}

fn anchor(html: &mut String, link: &str, icon: &str, label: &str) {
    let (class, color) = if icon == "plus" {
        (
            "btn-link gl-button !gl-text-link",
            "gl-fill-icon-info gl-mr-3",
        )
    } else {
        ("btn-default", "gl-fill-icon-subtle gl-mr-3")
    };
    let icon = sprite(icon, color);
    let link = escape(link);
    write!(html,r#"<li class="nav-item gl-leading-1"><a class="nav-link stat-link !gl-px-0 !gl-pb-2 {class}" href="{link}">{icon}{label}</a></li>"#).unwrap();
}

fn disabled(html: &mut String, label: &str, reason: &str) {
    let icon = sprite("plus", "gl-fill-icon-subtle gl-mr-3");
    html.push_str(&format!(r#"<li class="nav-item gl-leading-1">
<span class="gl-inline-block has-tooltip" tabindex="0" title="{}">
<button class="gl-button btn disabled btn-md btn-default stat-text gl-flex gl-items-center btn-link !gl-px-0 !gl-pb-2" disabled aria-disabled="true" type="button"><span class="gl-button-text">
<span>{icon}{}</span></span></button></span></li>"#, escape(reason), escape(label)));
}

pub(super) async fn build(
    app: &App,
    project: &Project,
    repo: &Repo,
    root: &str,
    lang: &str,
    settings: Settings,
) -> WebResult<Sidebar> {
    let mut sidebar = Sidebar::default();
    let manage = repo.permission >= Permission::Maintain;
    let branch = &project.default_branch;

    // Sidebar metadata is optional. Skip it on large trees instead of blocking the project page.
    let budget = Duration::from_millis(750);
    let tree = if settings.empty {
        Some(Vec::new())
    } else {
        let head = format!("refs/heads/{branch}");
        let args = ["ls-tree", "-rlz", "--abbrev=4", &head, "--"];
        let (tree, size, links) = tokio::join!(
            tokio::time::timeout(budget, repo.read(&args, LIST_LIMIT)),
            async {
                if manage {
                    tokio::time::timeout(budget, storage(app, repo, lang))
                        .await
                        .ok()
                        .flatten()
                } else {
                    None
                }
            },
            additional_stats(app, project, root, lang)
        );
        sidebar.extra_stats = size.unwrap_or_default();
        sidebar.extra_stats.push_str(&links?);
        tree.ok().and_then(Result::ok)
    };
    let ru = lang == "ru";
    let mut view = String::new();
    let mut add = String::new();
    let files = tree.as_deref().map(|tree| {
        let (bar, paths) = files(tree, !project.description.is_empty());
        sidebar.languages = bar;
        paths
    });
    if !settings.shortcuts {
        return Ok(sidebar);
    }
    if let Some(paths) = files {
        let collaborator = repo.permission >= Permission::Write
            && lifecycle::is_writable(&mut *app.db.acquire().await.map_err(internal)?, project.id)
                .await?;
        let writable = collaborator
            && crate::protection::branches::Policy::load(&repo.path)
                .map_err(internal)?
                .can_push(branch.as_bytes(), repo.permission.level());
        let encoded = with_path(&app.origin, branch.split('/'))?;
        let branch = encoded.path();
        for (file, label, icon) in [
            ("README.md", "README", "doc-text"),
            ("LICENSE", "LICENSE", "scale"),
            ("CHANGELOG", "CHANGELOG", "doc-text"),
            ("CONTRIBUTING.md", "CONTRIBUTING", "doc-text"),
            ("CITATION.cff", "CITATION.cff", "doc-text"),
        ] {
            if let Some(path) = paths.iter().find(|p| {
                p.eq_ignore_ascii_case(file)
                    || (!label.contains('.')
                        && p.split('.')
                            .next()
                            .is_some_and(|stem| stem.eq_ignore_ascii_case(label)))
            }) {
                let name = with_path(&app.origin, [*path])?;
                let href = format!("{root}/-/blob{branch}{}", name.path());
                let label = if file == "LICENSE" {
                    let source = format!("refs/heads/{}:{path}", project.default_branch);
                    tokio::time::timeout(
                        budget,
                        repo.read(&["cat-file", "blob", &source], 32 * 1024),
                    )
                    .await
                    .ok()
                    .and_then(Result::ok)
                    .and_then(|bytes| {
                        crate::v4::templates::bsd_license(std::str::from_utf8(&bytes).ok()?)
                    })
                    .unwrap_or(label)
                } else {
                    label
                };
                anchor(&mut view, &href, icon, label);
            } else if writable {
                let label = if ru {
                    format!("Добавить {label}")
                } else {
                    format!("Add {label}")
                };
                anchor(
                    &mut add,
                    &format!("{root}/-/new{branch}?file_name={file}"),
                    "plus",
                    &label,
                );
            }
        }
        let configured = paths.contains(&".gitlab-ci.yml");
        if collaborator && manage && !settings.empty {
            if settings.ci_enabled && !configured {
                disabled(
                    &mut view,
                    if ru {
                        "Включить Auto DevOps"
                    } else {
                        "Enable Auto DevOps"
                    },
                    if ru {
                        "Auto DevOps недоступен в GitCrab"
                    } else {
                        "Auto DevOps is unavailable in GitCrab"
                    },
                );
            }
            disabled(
                &mut add,
                if ru {
                    "Добавить кластер Kubernetes"
                } else {
                    "Add Kubernetes cluster"
                },
                if ru {
                    "Агент Kubernetes недоступен в GitCrab"
                } else {
                    "The Kubernetes agent is unavailable in GitCrab"
                },
            );
        }
        let setup = if ru {
            "Настроить CI/CD"
        } else {
            "Set up CI/CD"
        };
        let config = if ru {
            "Конфигурация CI/CD"
        } else {
            "CI/CD configuration"
        };
        if collaborator && !settings.ci_enabled {
            disabled(
                &mut view,
                setup,
                if ru {
                    "CI/CD отключён для этого проекта"
                } else {
                    "CI/CD is disabled for this project"
                },
            );
        } else if collaborator {
            let editor = format!("{root}/-/ci/editor");
            if configured {
                anchor(&mut view, &editor, "rocket", config);
            } else {
                anchor(&mut add, &editor, "plus", setup);
            }
        } else if configured && settings.ci_enabled {
            anchor(
                &mut view,
                &format!("{root}/-/blob{branch}/.gitlab-ci.yml"),
                "rocket",
                config,
            );
        }
    }
    match wiki::shortcut(app, project, repo).await? {
        Some(wiki::Shortcut::Open) => anchor(
            &mut view,
            &format!("{root}/-/wikis"),
            "book",
            if ru { "Вики" } else { "Wiki" },
        ),
        Some(wiki::Shortcut::Create) => anchor(
            &mut add,
            &format!("{root}/-/wikis/home?view=create"),
            "plus",
            if ru {
                "Добавить вики"
            } else {
                "Add Wiki"
            },
        ),
        None => {}
    }
    if manage {
        anchor(
            &mut add,
            &format!("{root}/-/settings/integrations"),
            "plus",
            if ru {
                "Настроить интеграции"
            } else {
                "Configure Integrations"
            },
        );
    }
    if !view.is_empty() || !add.is_empty() {
        sidebar.buttons = format!(
            r#"<div class="project-page-sidebar-block gl-py-4 gl-border-b gl-border-b-subtle">
<div class="project-buttons gl-mb-2 js-show-on-project-root" data-testid="project-buttons">
<ul class="nav gl-gap-y-2 gl-gap-x-5">{view}{add}</ul></div></div>"#
        );
    }
    Ok(sidebar)
}
