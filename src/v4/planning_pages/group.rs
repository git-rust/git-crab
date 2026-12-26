//! Group URLs use a wildcard for nested namespaces. Route the planning
//! sections through the same handlers as project pages.
use super::*;
use crate::v4::input::WriteResult;
use axum::{
    extract::{FromRequest, Request},
    http::{Method, Uri},
};

impl Route {
    fn group(group: &str, id: Option<&str>, tab: Option<&str>) -> Self {
        Self {
            group: true,
            owner: "groups".into(),
            project: group.to_owned(),
            item: id.map(str::to_owned),
            tab: tab.map(str::to_owned),
        }
    }
}

pub(in crate::v4) async fn group_page(
    app: App,
    headers: HeaderMap,
    uri: &Uri,
    group: &str,
    section: &str,
) -> WebResult<Response> {
    let state = State(app);
    let list = || Query::<Filters>::try_from_uri(uri).map_err(|_| bad_request("Invalid filters"));
    let route = |id, tab| Path(Route::group(group, id, tab));
    let parts = section.split('/').collect::<Vec<_>>();
    match parts.as_slice() {
        ["labels"] => label::index(state, headers, route(None, None), list()?).await,
        ["labels", "new"] => label::form(state, headers, route(None, None)).await,
        ["labels", id, "edit"] => label::form(state, headers, route(Some(id), None)).await,
        ["milestones"] => milestone::index(state, headers, route(None, None), list()?).await,
        ["milestones", "new"] => milestone::form(state, headers, route(None, None)).await,
        ["milestones", id, "edit"] => milestone::form(state, headers, route(Some(id), None)).await,
        ["milestones", id] => milestone::show(state, headers, route(Some(id), None)).await,
        ["milestones", id, tab] => Ok(milestone::tab(state, headers, route(Some(id), Some(tab)))
            .await?
            .into_response()),
        _ => Err(missing()),
    }
}

#[derive(Deserialize)]
struct Preview {
    text: String,
}

pub(in crate::v4) async fn group_write(
    state: State<App>,
    Path(path): Path<String>,
    req: Request,
) -> WriteResult<Response> {
    let (group, section) = path.rsplit_once("/-/").ok_or_else(missing)?;
    let (kind, id) = match section.split_once('/') {
        Some((kind, id)) if !id.contains('/') => (kind, Some(id)),
        None => (section, None),
        _ => return Err(missing().into()),
    };
    let route = Path(Route::group(group, id, None));
    let headers = req.headers().clone();
    let method = req.method().clone();
    match (kind, method) {
        ("preview_markdown", Method::POST) if id.is_none() => {
            let ctx = route.0.read(&state.0, &headers).await?;
            if !ctx.permits(Permission::Plan) {
                return Err(missing().into());
            }
            let Json(input) = Json::<Preview>::from_request(req, &state.0)
                .await
                .map_err(|_| bad_request("Invalid preview"))?;
            Ok(crate::v4::web_repository::markdown::preview(&input.text, None)?.into_response())
        }
        ("labels", Method::POST) => {
            let fields = Form::<label::Fields>::from_request(req, &state.0)
                .await
                .map_err(|_| bad_request("Invalid label"))?;
            Ok(label::save(state, headers, route, fields)
                .await?
                .into_response())
        }
        ("labels", Method::DELETE) => {
            Ok(label::remove(state, headers, route).await?.into_response())
        }
        ("milestones", Method::POST) => {
            let query = Query::<milestone::Fields>::try_from_uri(req.uri())
                .map_err(|_| bad_request("Invalid milestone parameters"))?;
            let fields = Form::<milestone::Fields>::from_request(req, &state.0)
                .await
                .map_err(|_| bad_request("Invalid milestone"))?;
            Ok(milestone::save(state, headers, route, query, fields)
                .await?
                .into_response())
        }
        ("milestones", Method::PUT) if id.is_some() => {
            let query = Query::<milestone::Fields>::try_from_uri(req.uri())
                .map_err(|_| bad_request("Invalid milestone parameters"))?;
            Ok(milestone::transition(state, headers, route, query)
                .await?
                .into_response())
        }
        ("milestones", Method::DELETE) => Ok(milestone::remove(state, headers, route)
            .await?
            .into_response()),
        _ => Err(missing().into()),
    }
}
