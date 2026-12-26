use super::{WorkItemSort, WorkItemsTypeId};
use crate::{
    access::{authenticated_v4, internal, lock_token},
    v4::graphql::{ApiRequest, graphql_error, sidebar},
};
use async_graphql::{
    Context, Error, ID, InputObject, InputType, Name, Result, SimpleObject, Value,
};
use serde_json::Value as Json;
use std::collections::BTreeSet;

#[derive(Clone, Copy, PartialEq, Eq, async_graphql::Enum)]
enum MergeRequestsDashboardListType {
    ActionBased,
    RoleBased,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct UserPreferences {
    work_items_display_settings: Option<Json>,
    merge_request_dashboard_list_type: MergeRequestsDashboardListType,
    merge_request_dashboard_show_drafts: bool,
    wiki_use_auto_commit_message: bool,
}

impl From<(Json, bool, bool, bool)> for UserPreferences {
    fn from(
        (settings, role_based, show_drafts, wiki_use_auto_commit_message): (Json, bool, bool, bool),
    ) -> Self {
        Self {
            work_items_display_settings: Some(settings),
            merge_request_dashboard_list_type: if role_based {
                MergeRequestsDashboardListType::RoleBased
            } else {
                MergeRequestsDashboardListType::ActionBased
            },
            merge_request_dashboard_show_drafts: show_drafts,
            wiki_use_auto_commit_message,
        }
    }
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct WorkItemTypesUserPreference {
    display_settings: Option<Json>,
    sort: Option<WorkItemSort>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct WorkItemUserPreferenceUpdateInput {
    namespace_path: ID,
    work_item_type_id: Option<WorkItemsTypeId>,
    display_settings: Option<Json>,
    sort: Option<WorkItemSort>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct WorkItemUserPreferenceUpdatePayload {
    user_preferences: Option<WorkItemTypesUserPreference>,
    client_mutation_id: Option<String>,
    errors: Vec<String>,
}

#[derive(Copy, Clone, PartialEq, Eq, async_graphql::Enum)]
enum VisibilityPipelineIdType {
    Id,
    Iid,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct UserPreferencesUpdateInput {
    visibility_pipeline_id_type: Option<VisibilityPipelineIdType>,
    merge_requests_sort: Option<crate::v4::graphql::mr_list::Sort>,
    work_items_display_settings: Option<Json>,
    merge_request_dashboard_list_type: Option<MergeRequestsDashboardListType>,
    merge_request_dashboard_show_drafts: Option<bool>,
    wiki_use_auto_commit_message: Option<bool>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct UserPreferencesUpdatePayload {
    user_preferences: UserPreferences,
    client_mutation_id: Option<String>,
    errors: Vec<String>,
}

pub(in crate::v4::graphql) async fn user_preferences(
    ctx: &Context<'_>,
    user: &str,
) -> Result<Option<UserPreferences>> {
    let request = ctx.data::<ApiRequest>()?;
    if user != request.actor || user.is_empty() {
        return Ok(None);
    }
    let settings: Option<(Json, bool, bool, bool)> = sqlx::query_as(
        "SELECT display_settings,mr_dashboard_role_based,mr_dashboard_show_drafts,wiki_use_auto_commit_message
         FROM work_item_user_preferences WHERE username=$1",
    )
    .bind(user)
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    Ok(Some(
        settings
            .unwrap_or_else(|| (Json::Object(Default::default()), false, true, false))
            .into(),
    ))
}

pub(in crate::v4::graphql) async fn project_preferences(
    ctx: &Context<'_>,
    user: &str,
    namespace: ID,
    item_type: Option<WorkItemsTypeId>,
) -> Result<Option<WorkItemTypesUserPreference>> {
    let request = ctx.data::<ApiRequest>()?;
    if user != request.actor || user.is_empty() {
        return Ok(None);
    }
    let Some(namespace) = sidebar::project(ctx, &namespace).await? else {
        ctx.add_error(ctx.set_error_path(
            graphql_error(crate::access::missing()).into_server_error(ctx.item.pos),
        ));
        return Ok(None);
    };
    let scope = namespace.work_item_scope()?;
    let row: Option<(Option<Json>, Option<String>)> = sqlx::query_as(
        "SELECT display_settings,sort FROM work_item_namespace_preferences
         WHERE username=$1 AND (project_id=$2 OR group_id=$3) AND work_item_type_id=$4",
    )
    .bind(user)
    .bind(scope.project())
    .bind(scope.group())
    .bind(item_type.map_or(0, |id| id.0))
    .fetch_optional(&request.app.db)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    row.map(preference).transpose()
}

pub(in crate::v4::graphql) async fn update_project(
    ctx: &Context<'_>,
    input: WorkItemUserPreferenceUpdateInput,
) -> Result<WorkItemUserPreferenceUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (actor, token) = authenticated_v4(&request.app.db, &request.headers)
        .await
        .map_err(graphql_error)?;
    let scope = sidebar::project(ctx, &input.namespace_path)
        .await?
        .ok_or_else(|| graphql_error(crate::access::missing()))?
        .work_item_scope()?;
    let item_type = input.work_item_type_id.map_or(0, |id| id.0);
    if item_type != 0
        && !crate::v4::work_items::TYPES
            .iter()
            .any(|(_, id, _)| *id == item_type)
    {
        return Err(Error::new("Unknown work item type"));
    }
    if let Some(settings) = &input.display_settings
        && !valid_project_settings(settings)
    {
        return Ok(WorkItemUserPreferenceUpdatePayload {
            user_preferences: None,
            client_mutation_id: input.client_mutation_id,
            errors: vec!["Invalid display settings".to_owned()],
        });
    }
    let sort = input.sort.map(sort_name);
    let mut tx = request
        .app
        .db
        .begin()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    lock_token(&mut tx, &actor, &token)
        .await
        .map_err(graphql_error)?;
    let row = sqlx::query_as(
        "INSERT INTO work_item_namespace_preferences AS prefs
           (username,project_id,group_id,work_item_type_id,display_settings,sort)
           VALUES($1,$2,$3,$4,$5,$6)
         ON CONFLICT(username,project_id,group_id,work_item_type_id) DO UPDATE SET
           display_settings=coalesce(excluded.display_settings,prefs.display_settings),
           sort=coalesce(excluded.sort,prefs.sort)
         RETURNING display_settings,sort",
    )
    .bind(&actor)
    .bind(scope.project())
    .bind(scope.group())
    .bind(item_type)
    .bind(input.display_settings)
    .bind(sort)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(WorkItemUserPreferenceUpdatePayload {
        user_preferences: Some(preference(row)?),
        client_mutation_id: input.client_mutation_id,
        errors: Vec::new(),
    })
}

pub(in crate::v4::graphql) async fn update_user(
    ctx: &Context<'_>,
    input: UserPreferencesUpdateInput,
) -> Result<UserPreferencesUpdatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    let (actor, token) = authenticated_v4(&request.app.db, &request.headers)
        .await
        .map_err(graphql_error)?;
    let role_based = input
        .merge_request_dashboard_list_type
        .map(|v| v == MergeRequestsDashboardListType::RoleBased);
    let show_drafts = input.merge_request_dashboard_show_drafts;
    let settings = input.work_items_display_settings;
    if settings.is_none()
        && role_based.is_none()
        && show_drafts.is_none()
        && input.wiki_use_auto_commit_message.is_none()
        && input.visibility_pipeline_id_type.is_none()
        && input.merge_requests_sort.is_none()
    {
        return Err(Error::new("Display settings are required"));
    }
    if let Some(value) = &settings
        && !value.as_object().is_some_and(|settings| {
            settings.len() == 1
                && settings
                    .get("shouldOpenItemsInSidePanel")
                    .is_some_and(Json::is_boolean)
        })
    {
        return Err(Error::new("Invalid display settings"));
    }
    let mut tx = request
        .app
        .db
        .begin()
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    lock_token(&mut tx, &actor, &token)
        .await
        .map_err(graphql_error)?;
    if let Some(sort) = input.merge_requests_sort {
        let Value::Enum(name) = sort.to_value() else {
            unreachable!("merge request sort is a GraphQL enum")
        };
        sqlx::query(
            "UPDATE accounts SET profile_details=coalesce(profile_details,'{}'::jsonb) ||
            jsonb_build_object('merge_requests_sort',$2::text) WHERE username=$1",
        )
        .bind(&actor)
        .bind(name.as_str())
        .execute(&mut *tx)
        .await
        .map_err(internal)
        .map_err(graphql_error)?;
    }
    if let Some(visibility) = input.visibility_pipeline_id_type {
        sqlx::query("UPDATE accounts SET profile_details=coalesce(profile_details,'{}'::jsonb) || jsonb_build_object('visibility_pipeline_id_type',$2::text) WHERE username=$1")
        .bind(&actor).bind(if visibility==VisibilityPipelineIdType::Iid {"iid"}else{"id"})
        .execute(&mut *tx).await.map_err(internal).map_err(graphql_error)?;
    }
    let prefs: (Json, bool, bool, bool) = sqlx::query_as(
        "INSERT INTO work_item_user_preferences AS prefs
            (username,display_settings,mr_dashboard_role_based,mr_dashboard_show_drafts,wiki_use_auto_commit_message)
         VALUES($1,coalesce($2,'{}'::jsonb),coalesce($3,false),coalesce($4,true),coalesce($5,false))
         ON CONFLICT(username) DO UPDATE SET
            display_settings=coalesce($2,prefs.display_settings),
            mr_dashboard_role_based=coalesce($3,prefs.mr_dashboard_role_based),
            mr_dashboard_show_drafts=coalesce($4,prefs.mr_dashboard_show_drafts),
            wiki_use_auto_commit_message=coalesce($5,prefs.wiki_use_auto_commit_message)
         RETURNING display_settings,mr_dashboard_role_based,mr_dashboard_show_drafts,wiki_use_auto_commit_message",
    )
    .bind(&actor)
    .bind(&settings)
    .bind(role_based)
    .bind(show_drafts)
    .bind(input.wiki_use_auto_commit_message)
    .fetch_one(&mut *tx)
    .await
    .map_err(internal)
    .map_err(graphql_error)?;
    tx.commit().await.map_err(internal).map_err(graphql_error)?;
    Ok(UserPreferencesUpdatePayload {
        user_preferences: prefs.into(),
        client_mutation_id: input.client_mutation_id,
        errors: Vec::new(),
    })
}

fn preference(
    (display_settings, sort): (Option<Json>, Option<String>),
) -> Result<WorkItemTypesUserPreference> {
    let sort = sort.map(stored_sort).transpose()?;
    Ok(WorkItemTypesUserPreference {
        display_settings,
        sort,
    })
}

pub(super) fn sort_name(sort: WorkItemSort) -> String {
    match sort.to_value() {
        Value::Enum(name) => name.to_string(),
        _ => unreachable!("work item sort is a GraphQL enum"),
    }
}

pub(super) fn stored_sort(name: String) -> Result<WorkItemSort> {
    WorkItemSort::parse(Some(Value::Enum(Name::new(name))))
        .map_err(|_| Error::new("Invalid stored work item sort"))
}

pub(super) fn valid_project_settings(settings: &Json) -> bool {
    let Some(fields) = settings.as_object() else {
        return false;
    };
    settings.to_string().len() <= 8192
        && fields.iter().all(|(key, value)| match key.as_str() {
            "hiddenMetadataKeys" | "collapsedGroups" | "visibleGroups" | "groupOrder"
            | "tableColumnOrder" => {
                if key == "visibleGroups" && value.is_null() {
                    return true;
                }
                value.as_array().is_some_and(|values| {
                    if values.len() > 100 {
                        return false;
                    }
                    let mut unique = BTreeSet::new();
                    values.iter().all(|value| {
                        value.as_str().is_some_and(|value| {
                            value.chars().count() <= 256 && unique.insert(value)
                        })
                    })
                })
            }
            "showEmptyGroups" => value.is_boolean(),
            "groupSort" => matches!(value.as_str(), Some("asc" | "desc" | "manual")),
            "viewMode" => matches!(value.as_str(), Some("list" | "board" | "table")),
            _ => false,
        })
}
