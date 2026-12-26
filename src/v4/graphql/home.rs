//! Data for the GitLab CE personal homepage.
use super::{
    ApiRequest, DENIED, ProjectObject, Time,
    boards::label_lists::cards::Card,
    graphql_error,
    mr_list::{self, MergeRequestObject},
    wiki::WikiPage,
    work_items::detail::{self, WorkItem},
};
use crate::v4::{
    Project, READABLE_PROJECTS,
    dashboard::recent::{self, Kind},
    find_from,
};
use async_graphql::{Context, Error, ID, Result, SimpleObject, Union};
use axum::http::StatusCode;

#[derive(SimpleObject)]
pub(super) struct ProjectNamespace {
    id: ID,
    name: String,
}

impl From<&Project> for ProjectNamespace {
    fn from(project: &Project) -> Self {
        let model = if project.namespace_kind == "group" {
            "Group"
        } else {
            "Namespaces::UserNamespace"
        };
        Self {
            id: ID(format!("gid://gitlab/{model}/{}", project.namespace_id)),
            name: project.namespace_name.clone(),
        }
    }
}

#[derive(Union)]
enum RecentlyViewedItemType {
    WorkItem(Box<WorkItem>),
    Issue(Box<Card>),
    MergeRequest(Box<MergeRequestObject>),
    WikiPage(WikiPage),
}

#[derive(SimpleObject)]
pub(super) struct RecentlyViewedItem {
    viewed_at: Time,
    item: RecentlyViewedItemType,
}

pub(super) async fn recent(ctx: &Context<'_>, username: &str) -> Result<Vec<RecentlyViewedItem>> {
    let request = ctx.data::<ApiRequest>()?;
    if request.actor.is_empty() || request.actor != username {
        return Err(Error::new(DENIED));
    }
    let visits = recent::items(&request.app, username)
        .await
        .map_err(graphql_error)?;
    let mut rows = Vec::with_capacity(visits.len());
    for visit in visits {
        let project = match find_from(
            &request.app,
            username,
            &visit.project_path,
            READABLE_PROJECTS,
        )
        .await
        {
            Ok(project) => project,
            Err(error) if error.0 == StatusCode::NOT_FOUND => continue,
            Err(error) => return Err(graphql_error(error)),
        };
        let iid = visit.target_number.to_string();
        let item = match visit.kind {
            Kind::Issue => {
                let Some(item) = detail::read(ctx, &project, &iid).await? else {
                    continue;
                };
                RecentlyViewedItemType::WorkItem(Box::new(item))
            }
            Kind::Review => {
                let Some(review) = mr_list::by_iid(ctx, &ProjectObject::new(project), &iid).await?
                else {
                    continue;
                };
                RecentlyViewedItemType::MergeRequest(Box::new(review))
            }
            Kind::Wiki => RecentlyViewedItemType::WikiPage(WikiPage {
                id: ID(format!("gid://gitlab/WikiPage/{iid}")),
                title: visit.title,
                slug: None,
                web_url: format!("/{}{}", visit.project_path, visit.suffix),
            }),
        };
        rows.push(RecentlyViewedItem {
            viewed_at: Time::millis(visit.viewed_at),
            item,
        });
    }
    Ok(rows)
}
