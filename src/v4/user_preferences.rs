use super::input::{Input, WriteResult};
use crate::{
    App,
    access::{WebResult, authenticated_v4, internal, lock_token, missing, profile_actor},
};
use axum::{
    Json,
    extract::State,
    http::{HeaderMap, StatusCode},
};
use serde_json::{Map, Value, json};

pub(super) async fn current(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    // CE's API::Users allows read_user on GET and HEAD, including preferences.
    let actor = profile_actor(&app.db, &headers).await?;
    read(&app.db, &actor).await
}

pub(super) async fn update(
    State(app): State<App>,
    headers: HeaderMap,
    Input(mut params): Input<Map<String, Value>>,
) -> WriteResult<Json<Value>> {
    let (actor, digest) = authenticated_v4(&app.db, &headers).await?;
    let mut flag = |name: &str| {
        params
            .remove(name)
            .map(super::boolean)
            .transpose()
            .map_err(|_| {
                (
                    StatusCode::BAD_REQUEST,
                    Json(json!({"error": format!("{name} is invalid")})),
                )
            })
    };
    let view = flag("view_diffs_file_by_file")?;
    let space = flag("show_whitespace_in_diffs")?;
    // Keep the numeric values in sync with CE UserPreference::EMOJI_SKIN_TONES.
    let tone = match params.remove("emoji_skin_tone") {
        None => None,
        Some(value) => Some(match value.as_str() {
            Some("default") => 0_i16,
            Some("light") => 1,
            Some("medium_light") => 2,
            Some("medium") => 3,
            Some("medium_dark") => 4,
            Some("dark") => 5,
            _ => {
                return Err((
                    StatusCode::BAD_REQUEST,
                    Json(json!({"error":"emoji_skin_tone does not have a valid value"})),
                )
                    .into());
            }
        }),
    };
    // Reject mixed updates that include settings we cannot persist yet.
    if !params.is_empty() || (view.is_none() && space.is_none() && tone.is_none()) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"Expected diff preferences"})),
        )
            .into());
    }
    let mut tx = app.db.begin().await.map_err(internal)?;
    // Serialize the initial save for one account. A fresh statement after
    // the lock sees a preference inserted by a concurrent request.
    let id: i64 = sqlx::query_scalar(
        "SELECT api_id FROM accounts WHERE username=$1 AND NOT blocked FOR UPDATE",
    )
    .bind(&actor)
    .fetch_optional(&mut *tx)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    lock_token(&mut tx, &actor, &digest).await?;
    // Only the INSERT branch allocates a preference id. Updates keep
    // omitted fields and repeated values leave the row unchanged.
    sqlx::query(
        "MERGE INTO user_preferences AS prefs
         USING (VALUES ($1::bigint,$2::boolean,$3::boolean,$4::smallint))
            AS desired(user_id,files,whitespace,tone)
            ON prefs.user_id=desired.user_id
         WHEN MATCHED AND (
              prefs.view_diffs_file_by_file<>desired.files OR
              prefs.show_whitespace_in_diffs<>desired.whitespace OR
              prefs.emoji_skin_tone<>desired.tone
         ) THEN UPDATE SET
            view_diffs_file_by_file=coalesce(desired.files,prefs.view_diffs_file_by_file),
            show_whitespace_in_diffs=coalesce(desired.whitespace,prefs.show_whitespace_in_diffs),
            emoji_skin_tone=coalesce(desired.tone,prefs.emoji_skin_tone),
            updated_at=statement_timestamp()
         WHEN NOT MATCHED THEN INSERT
            (user_id,created_at,updated_at,view_diffs_file_by_file,show_whitespace_in_diffs,emoji_skin_tone)
         VALUES (desired.user_id,statement_timestamp(),statement_timestamp(),
                 coalesce(desired.files,false),coalesce(desired.whitespace,true),coalesce(desired.tone,0))",
    )
    .bind(id)
    .bind(view)
    .bind(space)
    .bind(tone)
    .execute(&mut *tx)
    .await
    .map_err(internal)?;
    let saved = read(&mut *tx, &actor).await?;
    tx.commit().await.map_err(internal)?;
    Ok(saved)
}

async fn read<'a>(db: impl sqlx::PgExecutor<'a>, actor: &str) -> WebResult<Json<Value>> {
    // CE User#user_preference builds an unsaved preference when none exists.
    // Its id is null. A GET must neither allocate an id nor change settings.
    let prefs = sqlx::query_scalar::<_, Value>(
        "SELECT jsonb_build_object(
            'id', p.id,
            'user_id', a.api_id,
            'view_diffs_file_by_file', coalesce(p.view_diffs_file_by_file, false),
            'show_whitespace_in_diffs', coalesce(p.show_whitespace_in_diffs, true),
            'pass_user_identities_to_ci_jwt', coalesce(p.pass_user_identities_to_ci_jwt, false),
            'policy_advanced_editor', coalesce(p.policy_advanced_editor, false),
            'emoji_skin_tone', CASE coalesce(p.emoji_skin_tone, 0)
                WHEN 0 THEN 'default' WHEN 1 THEN 'light' WHEN 2 THEN 'medium_light'
                WHEN 3 THEN 'medium' WHEN 4 THEN 'medium_dark' WHEN 5 THEN 'dark' END,
            'mobile_push_working_hours_enabled', coalesce(p.mobile_push_working_hours->'enabled', 'false'::jsonb),
            'mobile_push_working_hours_start', p.mobile_push_working_hours->'start',
            'mobile_push_working_hours_end', p.mobile_push_working_hours->'end',
            'mobile_push_working_days', coalesce(p.mobile_push_working_hours->'days',
                jsonb_build_array('monday','tuesday','wednesday','thursday','friday')),
            'mobile_push_working_hours_time_zone', p.mobile_push_working_hours->'time_zone')
         FROM accounts a LEFT JOIN user_preferences p ON p.user_id=a.api_id
         WHERE a.username=$1 AND NOT a.blocked",
    )
    .bind(actor)
    .fetch_optional(db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(Json(prefs))
}
