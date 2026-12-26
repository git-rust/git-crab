use crate::{
    App,
    access::{WebResult, internal, missing, profile_actor},
};
use axum::{Json, extract::State, http::HeaderMap};
use serde_json::Value;

pub(super) async fn current(State(app): State<App>, headers: HeaderMap) -> WebResult<Json<Value>> {
    // CE's API::Users allows read_user on GET and HEAD, including preferences.
    let actor = profile_actor(&app.db, &headers).await?;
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
    .fetch_optional(&app.db)
    .await
    .map_err(internal)?
    .ok_or_else(missing)?;
    Ok(Json(prefs))
}
