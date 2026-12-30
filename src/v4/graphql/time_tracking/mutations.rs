use super::{ApiRequest, PipelineUser, Target, Time, Timelog, TimelogPermissions, duration, rest};
use crate::{
    access::{Permission, authenticated_v4, internal},
    v4::{
        graphql::{
            DENIED,
            boards::label_lists::cards,
            graphql_error,
            mr_list::{self, MergeRequestId, MergeRequestObject},
            work_items::create::global_id,
        },
        issues,
    },
};
use async_graphql::{ComplexObject, Context, Error, ID, InputObject, Result, SimpleObject};
use chrono::{DateTime, Utc};
use sqlx::{Postgres, Transaction};

#[ComplexObject]
impl Timelog {
    async fn merge_request(&self, ctx: &Context<'_>) -> Result<Option<Box<MergeRequestObject>>> {
        let Target::Review(id) = self.target else {
            return Ok(None);
        };
        let request = ctx.data::<ApiRequest>()?;
        let api_id = sqlx::query_scalar("SELECT api_id FROM reviews WHERE id=$1")
            .bind(id)
            .fetch_one(&request.app.db)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        Ok(Box::pin(mr_list::by_id(ctx, MergeRequestId(api_id)))
            .await?
            .map(Box::new))
    }

    async fn issue(&self, ctx: &Context<'_>) -> Result<Option<Box<cards::Card>>> {
        let Target::Issue(id) = self.target else {
            return Ok(None);
        };
        Ok(Box::pin(cards::by_id(ctx, id)).await?.map(Box::new))
    }
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct MergeRequestUpdateInput {
    project_path: ID,
    iid: String,
    time_estimate: String,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct MergeRequestUpdatePayload {
    merge_request: Option<Box<MergeRequestObject>>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

struct ReviewWrite {
    tx: Transaction<'static, Postgres>,
    target: Target,
    api_id: i64,
    maintainer: bool,
}

impl ReviewWrite {
    async fn lock(request: &ApiRequest, project: &str, iid: i64) -> Result<Self> {
        let app = &request.app;
        let (actor, token) = authenticated_v4(&app.db, &request.headers)
            .await
            .map_err(graphql_error)?;
        let kind = rest::Kind::Review;
        let ctx = kind
            .context(app, actor, project)
            .await
            .map_err(graphql_error)?;
        let mut tx = app
            .db
            .begin()
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        let target = rest::lock_target(&mut tx, kind, &ctx, iid, &token)
            .await
            .map_err(graphql_error)?;
        let Target::Review(id) = target else {
            return Err(Error::new(DENIED));
        };
        let api_id = sqlx::query_scalar("SELECT api_id FROM reviews WHERE id=$1")
            .bind(id)
            .fetch_one(&mut *tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
        Ok(Self {
            tx,
            target,
            api_id,
            maintainer: ctx.permission >= Permission::Maintain,
        })
    }
}

pub(in crate::v4::graphql) async fn estimate(
    ctx: &Context<'_>,
    input: MergeRequestUpdateInput,
) -> Result<MergeRequestUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let iid = input.iid.parse().map_err(|_| Error::new(DENIED))?;
    let seconds = duration::parse(&input.time_estimate)
        .filter(|s| *s >= 0)
        .ok_or_else(|| Error::new("Invalid time estimate"))?;
    let mut review = ReviewWrite::lock(request, &input.project_path, iid).await?;
    sqlx::query("UPDATE reviews SET time_estimate=$2,updated_at=now() WHERE api_id=$1")
        .bind(review.api_id)
        .bind(seconds)
        .execute(&mut *review.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    review
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(MergeRequestUpdatePayload {
        merge_request: Box::pin(mr_list::by_id(ctx, MergeRequestId(review.api_id)))
            .await?
            .map(Box::new),
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    })
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct TimelogCreateInput {
    issuable_id: ID,
    time_spent: String,
    spent_at: Option<Time>,
    summary: Option<String>,
    client_mutation_id: Option<String>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct TimelogDeleteInput {
    id: ID,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct TimelogPayload {
    timelog: Option<Timelog>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: TimelogCreateInput,
) -> Result<TimelogPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let api_id = global_id(&input.issuable_id, &["MergeRequest"])?;
    let seconds = duration::parse(&input.time_spent)
        .filter(|s| *s != 0)
        .ok_or_else(|| Error::new("Invalid time spent"))?;
    if let Some(summary) = &input.summary {
        if summary.chars().count() > 255 {
            return Err(Error::new("Summary must be at most 255 characters"));
        }
        issues::validate_text(summary, 1020, false).map_err(graphql_error)?;
    }
    let (project, iid): (i64,i64) = sqlx::query_as(
        "SELECT p.api_id,r.iid FROM forge_readable_projects($1) p JOIN reviews r ON r.project_id=p.id WHERE r.api_id=$2",
    ).bind(&request.actor).bind(api_id).fetch_optional(&request.app.db).await
        .map_err(internal).map_err(graphql_error)?.ok_or_else(||Error::new(DENIED))?;
    let mut review = ReviewWrite::lock(request, &project.to_string(), iid).await?;
    if review.api_id != api_id {
        return Err(Error::new(DENIED));
    }
    let (_, review_id) = review.target.ids();
    let id = sqlx::query_scalar(
        "INSERT INTO timelogs(review_id,actor,time_spent,summary,spent_at)
         VALUES($1,$2,$3,$4,coalesce($5,now())) RETURNING id",
    )
    .bind(review_id)
    .bind(&request.actor)
    .bind(seconds)
    .bind(input.summary)
    .bind(input.spent_at.map(|at| at.0))
    .fetch_one(&mut *review.tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    finish(request, review, id, false, input.client_mutation_id).await
}

pub(in crate::v4::graphql) async fn delete(
    ctx: &Context<'_>,
    input: TimelogDeleteInput,
) -> Result<TimelogPayload> {
    let request = ctx.data::<ApiRequest>()?;
    let id = global_id(&input.id, &["Timelog"])?;
    let (project,iid): (i64,i64) = sqlx::query_as(
        "SELECT p.api_id,r.iid FROM forge_readable_projects($1) p JOIN reviews r ON r.project_id=p.id
         JOIN timelogs t ON t.review_id=r.id WHERE t.id=$2",
    ).bind(&request.actor).bind(id).fetch_optional(&request.app.db).await
        .map_err(internal).map_err(graphql_error)?.ok_or_else(||Error::new(DENIED))?;
    let review = ReviewWrite::lock(request, &project.to_string(), iid).await?;
    finish(request, review, id, true, input.client_mutation_id).await
}

#[derive(sqlx::FromRow)]
struct Entry {
    api_id: i64,
    username: String,
    name: String,
    time_spent: i32,
    spent_at: DateTime<Utc>,
    summary: Option<String>,
}

async fn finish(
    request: &ApiRequest,
    mut review: ReviewWrite,
    id: i64,
    remove: bool,
    client_mutation_id: Option<String>,
) -> Result<TimelogPayload> {
    let (_, review_id) = review.target.ids();
    let entry:Entry=sqlx::query_as(
        "SELECT a.api_id,a.username,coalesce(a.display_name,a.username) AS name,t.time_spent,t.spent_at,t.summary
         FROM timelogs t JOIN accounts a ON a.username=t.actor
         WHERE t.id=$1 AND t.review_id=$2 AND (t.actor=$3 OR $4) FOR UPDATE OF t",
    ).bind(id).bind(review_id).bind(&request.actor).bind(review.maintainer)
        .fetch_optional(&mut *review.tx).await.map_err(internal).map_err(graphql_error)?
        .ok_or_else(||Error::new(DENIED))?;
    if remove {
        sqlx::query("DELETE FROM timelogs WHERE id=$1")
            .bind(id)
            .execute(&mut *review.tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
    }
    let total: i64 =
        sqlx::query_scalar("SELECT coalesce(sum(time_spent),0) FROM timelogs WHERE review_id=$1")
            .bind(review_id)
            .fetch_one(&mut *review.tx)
            .await
            .map_err(internal)
            .map_err(graphql_error)?;
    if !(0..=126_230_400).contains(&total) {
        return Ok(TimelogPayload {
            timelog: None,
            errors: vec!["Total time spent must be between zero and four years.".into()],
            client_mutation_id,
        });
    }
    sqlx::query("UPDATE reviews SET updated_at=now() WHERE id=$1")
        .bind(review_id)
        .execute(&mut *review.tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    review
        .tx
        .commit()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    Ok(TimelogPayload {
        timelog: Some(Timelog {
            target: review.target,
            id: ID(format!("gid://gitlab/Timelog/{id}")),
            time_spent: entry.time_spent,
            spent_at: Some(Time(entry.spent_at, chrono::SecondsFormat::Secs)),
            user: PipelineUser::account(&request.app, entry.api_id, entry.username, entry.name),
            summary: entry.summary,
            note: None,
            user_permissions: TimelogPermissions {
                delete_timelog: !remove,
                admin_timelog: !remove,
            },
        }),
        errors: vec![],
        client_mutation_id,
    })
}
