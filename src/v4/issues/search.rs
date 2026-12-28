use super::{Context, Issue, available, snapshot, validate_text};
use crate::{
    App,
    access::{WebResult, internal},
    v4::{
        Pagination,
        graphql::{TaskCompletionStatus, time_tracking::Stats},
        json, parameter_error,
        profiles::PUBLIC_EMAIL,
    },
};
use axum::{
    http::{HeaderValue, Uri},
    response::{IntoResponse, Response},
};
use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeSet;

#[derive(Deserialize)]
pub(in crate::v4) struct Filters {
    state: Option<String>,
    confidential: Option<String>,
    order_by: Option<String>,
    sort: Option<String>,
}

// CE's basic search uses English prefix lexemes and exact phrases. Quote each
// lexeme separately so punctuation cannot inject a tsquery operator.
fn terms(input: &str) -> String {
    let quote = |word: &str| format!("'{}'", word.replace('\\', "\\\\").replace('\'', "''"));
    let mut terms = BTreeSet::new();
    for (i, part) in input.split('"').enumerate() {
        let words = part.split_whitespace();
        if i % 2 == 1 && words.clone().count() > 1 {
            terms.insert(words.map(quote).collect::<Vec<_>>().join(" <-> "));
        } else {
            for word in words {
                if word.bytes().all(|c| c.is_ascii_digit()) {
                    terms.insert(format!("({word}:* | -{word}:*)"));
                } else {
                    terms.insert(format!("{}:*", quote(word)));
                }
            }
        }
    }
    terms.into_iter().collect::<Vec<_>>().join(" & ")
}

#[derive(sqlx::FromRow)]
struct Hit {
    #[sqlx(flatten)]
    issue: Issue,
    #[sqlx(flatten)]
    time: Stats,
    merge_requests_count: i64,
    people: Value,
}

// The Search API exposes IssueBasic, without the permissions and reference
// fields returned by the regular project issue list.
impl Hit {
    fn json(self, app: &App, ctx: &Context) -> Value {
        let mut item = self.issue.json(app, ctx);
        let fields = item.as_object_mut().unwrap();
        fields.remove("user_permissions");
        fields.remove("references");
        for field in ["author", "assignee", "closed_by"] {
            let user = &mut item[field];
            if let Some(name) = user["username"].as_str() {
                let info = &self.people[name];
                user["web_url"] = json!(format!("{}{name}", app.origin));
                user["name"] = info["name"].clone();
                user["public_email"] = info["email"].clone();
                user["state"] = info["state"].clone();
                if info["avatar"] == false {
                    user["avatar_url"] = Value::Null;
                }
            }
        }
        if !item["assignee"].is_null() {
            item["assignees"] = json!([item["assignee"]]);
        }
        item["merge_requests_count"] = self.merge_requests_count.into();
        item["time_stats"] = self.time.json().0;
        item["task_completion_status"] = json!(TaskCompletionStatus::from_description(
            &self.issue.description
        ));
        item
    }
}

impl Filters {
    pub(in crate::v4) async fn find(
        self,
        app: &App,
        ctx: Context,
        uri: &Uri,
        input: &str,
        pagination: Pagination,
    ) -> WebResult<Response> {
        validate_text(input, 1024, false)?;
        let page = pagination.validate()?;
        let closed = match self.state.as_deref().unwrap_or("all") {
            "all" => None,
            "opened" => Some(false),
            "closed" => Some(true),
            _ => return Ok(parameter_error("state does not have a valid value").into_response()),
        };
        let confidential = match self.confidential.as_deref() {
            None => None,
            Some("true" | "1") => Some(true),
            Some("false" | "0") => Some(false),
            _ => return Ok(parameter_error("confidential is invalid").into_response()),
        };
        let order = match (self.order_by.as_deref(), self.sort.as_deref()) {
            (Some("created_at"), Some("asc")) | (None, Some("created_asc")) => {
                "i.created_at ASC, i.id ASC"
            }
            (Some("updated_at"), Some("asc")) | (None, Some("updated_asc")) => {
                "i.updated_at ASC, i.id ASC"
            }
            (Some("updated_at"), Some("desc")) | (None, Some("updated_desc")) => {
                "i.updated_at DESC, i.id DESC"
            }
            (Some("title"), Some("asc")) | (None, Some("title_asc")) => {
                "lower(i.title) ASC, i.id DESC"
            }
            (Some("title"), Some("desc")) | (None, Some("title_desc")) => {
                "lower(i.title) DESC, i.id DESC"
            }
            _ => "i.created_at DESC, i.id DESC",
        };
        let mut db = snapshot(&app.db).await?;
        let basic = HeaderValue::from_static("basic");
        if !available(&mut *db, ctx.project.id, &ctx.actor).await? {
            let mut response = json::response(&json!([]))?;
            response.headers_mut().insert("x-search-type", basic);
            return Ok(response);
        }
        let input = input.trim();
        if input.chars().count() == 1 {
            let mut response =
                page.response_with_navigation(&app.origin, uri, Vec::<Value>::new(), 0, 1, None)?;
            response.headers_mut().insert("x-search-type", basic);
            return Ok(response);
        }
        let iid = input.rsplit_once('#').and_then(|(_, n)| {
            (!n.is_empty() && n.bytes().all(|c| c.is_ascii_digit()))
                .then(|| n.parse::<i64>().unwrap_or(-1))
        });
        let (pattern, literal) = if input.is_empty() || iid.is_some() {
            (None, None)
        } else if input
            .chars()
            .all(|c| matches!(c as u32,0..=0x2ff | 0x1e00..=0x1eff | 0x2070..=0x218f))
        {
            (Some(terms(input)), None)
        } else {
            (None, Some(input))
        };
        let mut rows: Vec<Hit> = sqlx::query_as(&format!(r#"
            SELECT i.*, raw.time_estimate,
              (SELECT coalesce(sum(t.time_spent),0)::int FROM timelogs t WHERE t.issue_id=i.id) AS total_time_spent,
              (SELECT count(*) FROM timelogs t WHERE t.issue_id=i.id) AS count,
              (SELECT jsonb_object_agg(u.username,jsonb_build_object(
                  'name',coalesce(u.display_name,u.username),'email',{PUBLIC_EMAIL},
                  'state',CASE WHEN u.blocked THEN 'blocked' ELSE 'active' END,
                  'avatar',EXISTS(SELECT FROM account_avatars a WHERE a.username=u.username)))
               FROM accounts u WHERE u.username IN (i.author,i.assignee_name,i.closed_by)) AS people,
              (SELECT count(*) FROM (
                   SELECT l.review_id FROM merge_closing_links l WHERE l.issue_id=i.id
                   UNION
                   SELECT c.review_id FROM review_closing_candidates c
                   WHERE c.issue_id=i.id AND forge_repository_code_readable(i.project_id,$1)
                     AND NOT EXISTS (SELECT FROM review_activity a
                                     WHERE a.review_id=c.review_id AND a.action='accepted')
               ) links JOIN reviews r ON r.id=links.review_id
               WHERE r.project_id=i.project_id AND forge_merge_requests_available(r.project_id,$1)) AS merge_requests_count
            FROM forge_readable_issues($1,$2) i JOIN issues raw ON raw.id=i.id
            WHERE ($3::boolean IS NULL OR i.is_closed=$3)
              AND ($4::boolean IS NULL OR i.confidential=$4)
              AND ($5::bigint IS NULL OR i.iid=$5)
              AND ($6::text IS NULL OR (
                  to_tsvector('english', regexp_replace(normalize(i.title, NFD), U&'[\0300-\036f]', '', 'g')) ||
                  to_tsvector('english', regexp_replace(normalize(i.description, NFD), U&'[\0300-\036f]', '', 'g'))
                ) @@ to_tsquery('english', regexp_replace(normalize($6, NFD), U&'[\0300-\036f]', '', 'g')))
              AND ($7::text IS NULL OR strpos(lower(i.title),lower($7))>0 OR strpos(lower(i.description),lower($7))>0)
            ORDER BY {order} LIMIT $8 OFFSET $9"#))
            .bind(&ctx.actor).bind(ctx.project.id).bind(closed).bind(confidential).bind(iid)
            .bind(pattern).bind(literal).bind(i64::from(page.size)+1).bind(page.offset() as i64)
            .fetch_all(&mut *db).await.map_err(internal)?;
        db.commit().await.map_err(internal)?;
        // CE uses an extra row for pagination. It never counts or returns hidden results.
        let has_next = rows.len() > page.size as usize;
        rows.truncate(page.size as usize);
        let prev = (page.number > 1 && !rows.is_empty()).then(|| u64::from(page.number - 1));
        let body = rows
            .into_iter()
            .map(|hit| hit.json(app, &ctx))
            .collect::<Vec<_>>();
        let mut response = page.add_navigation(
            &app.origin,
            uri,
            json::response(&body)?,
            None,
            u64::from(page.number) + u64::from(has_next),
            prev,
        )?;
        response.headers_mut().insert("x-search-type", basic);
        Ok(response)
    }
}
