use crate::access::valid_name;
use axum::{
    body::Body,
    http::{Method, Request, Uri, header},
    middleware::Next,
    response::Response,
};

fn valid_segment(s: &str) -> bool {
    let bytes = s.as_bytes();
    (1..=64).contains(&bytes.len())
        && !matches!(bytes[0], b'-' | b'.')
        && bytes.iter().all(|b| {
            b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'_' | b'-' | b'.')
        })
        && !s.ends_with('.')
        && !s.ends_with(".git")
        && !s.ends_with(".atom")
}

pub fn group_slug(s: &str, top_level: bool) -> bool {
    valid_segment(s)
        && (!top_level
            || (!s.bytes().all(|b| b.is_ascii_digit())
                && !matches!(s, "api" | "assets" | "health")))
}

pub fn valid_path(path: &str) -> bool {
    path.len() <= 1299 && path.split('/').count() <= 20 && path.split('/').all(valid_segment)
}

// Axum's project endpoints expect a single namespace parameter. Incoming Git
// and browser URLs have literal slashes for subgroups. Normalize before
// dispatch, keeping native/API paths and the original query string untouched.
pub async fn route(mut req: Request<Body>, next: Next) -> Response {
    if let Some(uri) = nested_uri(&req) {
        *req.uri_mut() = uri;
    }
    next.run(req).await
}
fn nested_uri(req: &Request<Body>) -> Option<Uri> {
    let uri = req.uri();
    let group_update = matches!(*req.method(), Method::POST | Method::PATCH | Method::PUT);
    if uri.path().starts_with("/admin/hooks/")
        || uri.path().starts_with("/admin/users/")
        || uri.path() == "/admin/application_settings/general"
        || uri.path() == "/admin/dashboard/stats"
    {
        return None;
    }
    if crate::v4::dashboard::is_page(uri.path())
        || matches!(
            uri.path(),
            "/users/password/new"
                | "/users/password/edit"
                | "/users/unlock/new"
                | "/users/passkeys/sign_in"
                | "/oauth/token/info"
                | crate::v4::PROFILE_EMAIL_CONFIRMATION
        )
    {
        return None;
    }
    let fields: Vec<_> = uri.path().strip_prefix('/')?.split('/').collect();
    if fields.len() < 3
        || matches!(fields[0], "api" | "assets" | "health" | "help" | "-")
        || matches!(fields.as_slice(), ["users", _, "exists"])
    {
        return None;
    }
    let index = if let Some(at) = fields.iter().position(|s| *s == "-") {
        at.checked_sub(1)?
    } else if let Some(at) = fields.iter().position(|s| s.ends_with(".git")) {
        if at >= 3
            && fields[at - 1] == "snippets"
            && crate::git_http::snippet_number(fields[at]).is_some()
        {
            at - 2
        } else {
            at
        }
    } else if let [.., "container_registry", id] = fields.as_slice()
        && id.parse::<i64>().is_ok_and(|id| id > 0)
        && matches!(*req.method(), Method::GET | Method::HEAD)
    {
        fields.len().checked_sub(3)?
    } else if matches!(
        fields.last(),
        Some(&"" | &"edit" | &"download_export" | &"container_registry")
    ) && matches!(*req.method(), Method::GET | Method::HEAD)
    {
        fields.len() - 2
    } else if fields.ends_with(&["uploads"])
        && req.method() == Method::POST
        && req
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| value.split(';').next())
            .is_some_and(|media| media.trim().eq_ignore_ascii_case("multipart/form-data"))
    {
        // The editor POST targets the project. A subgroup named uploads keeps its own page.
        fields.len() - 2
    } else if fields.len() >= 5
        && fields[fields.len() - 3] == "uploads"
        && fields[fields.len() - 2].len() == 32
        && fields[fields.len() - 2]
            .bytes()
            .all(|b| b.is_ascii_hexdigit())
    {
        fields.len() - 4
    } else if fields.ends_with(&["info", "refs"])
        && uri
            .query()
            .is_some_and(|s| s.split('&').any(|f| f.starts_with("service=")))
    {
        fields.len().checked_sub(3)?
    } else if let [.., "noteable", "merge_request", id, "notes"] = fields.as_slice()
        && id.parse::<i64>().is_ok_and(|id| id > 0)
    {
        fields.len().checked_sub(5)?
    } else if let [.., "notes", id] = fields.as_slice()
        && id.parse::<i64>().is_ok_and(|id| id > 0)
    {
        fields.len().checked_sub(3)?
    } else if fields.ends_with(&["notes"])
        && uri.query().is_some_and(|query| {
            query
                .split('&')
                .any(|part| part == "target_type=merge_request")
        })
    {
        fields.len().checked_sub(2)?
    } else {
        fields.len() - 1
    };
    if !(2..=20).contains(&index) || !fields[..index].iter().all(|s| valid_segment(s)) {
        return None;
    }
    let name = fields[index]
        .strip_suffix(".wiki.git")
        .or_else(|| fields[index].strip_suffix(".git"))
        .unwrap_or(fields[index]);
    if !(valid_name(name) || group_update && index + 1 == fields.len() && valid_segment(name)) {
        return None;
    }
    let mut path = format!(
        "/{}/{}",
        fields[..index].join("%2F"),
        fields[index..].join("/")
    );
    if let Some(query) = uri.query() {
        path.push('?');
        path.push_str(query);
    }
    path.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn get(path: &str) -> Option<Uri> {
        nested_uri(&Request::get(path).body(Body::empty()).unwrap())
    }

    #[test]
    fn editor_uploads_resolve_the_project_without_shadowing_group_pages() {
        let upload = |path: &str| {
            let request = Request::post(path)
                .header(
                    header::CONTENT_TYPE,
                    "multipart/form-data; boundary=example",
                )
                .body(Body::empty())
                .unwrap();
            nested_uri(&request)
        };
        assert!(upload("/owner/demo/uploads").is_none());
        assert_eq!(
            upload("/team/sub/demo/uploads").unwrap(),
            "/team%2Fsub/demo/uploads"
        );
        assert_eq!(get("/team/sub/uploads").unwrap(), "/team%2Fsub/uploads");
        let update = Request::post("/team/sub/uploads")
            .body(Body::empty())
            .unwrap();
        assert_eq!(nested_uri(&update).unwrap(), "/team%2Fsub/uploads");
    }

    #[test]
    fn account_routes_do_not_resolve_as_subgroups() {
        for url in [
            "/users/alice/exists",
            "/users/passkeys/sign_in",
            "/users/password/new",
            "/users/password/edit?reset_password_token=x",
        ] {
            assert!(get(url).is_none());
        }
        assert_eq!(get("/users/team/demo").unwrap(), "/users%2Fteam/demo");
    }
    #[test]
    fn oauth_token_info_keeps_its_protocol_route() {
        assert!(get("/oauth/token/info").is_none());
    }
    #[test]
    fn project_overview_keeps_the_trailing_slash_in_nested_groups() {
        assert_eq!(get("/team/sub/demo/").unwrap(), "/team%2Fsub/demo/");
        assert!(get("/team/demo/").is_none());
        assert!(get("/team/sub/demo//").is_none());
    }
    #[test]
    fn revision_links_preserve_the_reference_and_query_in_nested_groups() {
        for (incoming, expected) in [
            (
                "/team/sub/demo/uploads/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/figure.png",
                "/team%2Fsub/demo/uploads/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/figure.png",
            ),
            (
                "/team/sub/demo/-/tree/feature/foo.git?x=1",
                "/team%2Fsub/demo/-/tree/feature/foo.git?x=1",
            ),
            (
                "/team/sub/demo/-/tree/feature/%23one",
                "/team%2Fsub/demo/-/tree/feature/%23one",
            ),
            (
                "/team/sub/demo.git/info/refs?service=git-upload-pack",
                "/team%2Fsub/demo.git/info/refs?service=git-upload-pack",
            ),
        ] {
            assert_eq!(get(incoming).unwrap(), expected);
        }
        assert!(get("/team/demo/-/tree/main").is_none());
    }

    #[test]
    fn stock_merge_request_notes_resolve_the_project_namespace() {
        for (incoming, expected) in [
            (
                "/team/sub/demo/noteable/merge_request/42/notes",
                "/team%2Fsub/demo/noteable/merge_request/42/notes",
            ),
            ("/team/sub/demo/notes/42", "/team%2Fsub/demo/notes/42"),
            (
                "/team/sub/demo/notes?target_id=42&target_type=merge_request",
                "/team%2Fsub/demo/notes?target_id=42&target_type=merge_request",
            ),
            ("/team/sub/notes", "/team%2Fsub/notes"),
        ] {
            assert_eq!(get(incoming).unwrap(), expected);
        }
        assert!(get("/owner/demo/notes/42").is_none());
    }

    #[test]
    fn group_updates_keep_valid_non_project_slugs() {
        let path = "/team/ops/3rd.org";
        let update = Request::post(path).body(Body::empty()).unwrap();
        assert_eq!(nested_uri(&update).unwrap(), "/team%2Fops/3rd.org");
        assert!(get(path).is_none());
    }
}
