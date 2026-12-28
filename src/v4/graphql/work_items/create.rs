//! Input widgets and project-scoped choices for the CE new work item page.
use super::{WorkItemsTypeId, data, detail};
use crate::v4::{
    self, Project, description_templates,
    graphql::{
        ApiRequest, DENIED, graphql_error,
        personal_access_tokens::{Date, UserId},
        repository::BigInt,
    },
    input::WriteError,
    issues, members, open_repository,
};
use async_graphql::{Context, Error, ID, InputObject, MaybeUndefined, Result, SimpleObject};
use axum::Json;

#[derive(InputObject)]
pub(in crate::v4::graphql) struct WorkItemWidgetDescriptionInput {
    pub(in crate::v4::graphql) description: Option<String>,
}

#[derive(InputObject)]
struct WorkItemWidgetAssigneesInput {
    assignee_ids: Vec<UserId>,
}

#[derive(InputObject)]
struct WorkItemWidgetLabelsCreateInput {
    label_ids: Vec<ID>,
}

#[derive(InputObject)]
pub(super) struct WorkItemWidgetMilestoneInput {
    milestone_id: MaybeUndefined<ID>,
}

impl WorkItemWidgetMilestoneInput {
    pub(super) fn value(self) -> Result<Option<i64>> {
        match self.milestone_id {
            MaybeUndefined::Value(id) => global_id(&id, &["Milestone"]).map(Some),
            MaybeUndefined::Null => Ok(None),
            MaybeUndefined::Undefined => Err(Error::new("Specify milestoneId")),
        }
    }
}

#[derive(InputObject)]
pub(super) struct WorkItemWidgetStartAndDueDateUpdateInput {
    start_date: MaybeUndefined<Date>,
    due_date: MaybeUndefined<Date>,
}

impl WorkItemWidgetStartAndDueDateUpdateInput {
    pub(super) fn fields(self) -> [Option<Option<String>>; 2] {
        // An omitted endpoint stays unchanged. An explicit null clears it.
        [self.start_date, self.due_date]
            .map(|date| date.map_value(|date| date.0.to_string()).into())
    }
}

pub(super) fn date_error(body: &serde_json::Value) -> Option<String> {
    body["message"]["due_date"][0]
        .as_str()
        .map(|message| format!("Due date {message}"))
}

#[derive(InputObject)]
struct WorkItemWidgetCrmContactsCreateInput {
    contact_ids: Vec<ID>,
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct WorkItemCreateInput {
    title: String,
    namespace_path: ID,
    // Optional source attribution supplied by the CE creation dialog.
    #[graphql(name = "createSource")]
    _create_source: Option<String>,
    work_item_type_id: WorkItemsTypeId,
    confidential: Option<bool>,
    description_widget: Option<WorkItemWidgetDescriptionInput>,
    assignees_widget: Option<WorkItemWidgetAssigneesInput>,
    labels_widget: Option<WorkItemWidgetLabelsCreateInput>,
    milestone_widget: Option<WorkItemWidgetMilestoneInput>,
    start_and_due_date_widget: Option<WorkItemWidgetStartAndDueDateUpdateInput>,
    crm_contacts_widget: Option<WorkItemWidgetCrmContactsCreateInput>,
    client_mutation_id: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct WorkItemCreatePayload {
    work_item: Option<detail::WorkItem>,
    errors: Vec<String>,
    client_mutation_id: Option<String>,
}

pub(in crate::v4::graphql) fn global_id(id: &ID, models: &[&str]) -> Result<i64> {
    id.strip_prefix("gid://gitlab/")
        .and_then(|value| value.split_once('/'))
        .filter(|(model, _)| models.contains(model))
        .and_then(|(_, value)| value.parse().ok())
        .filter(|n| *n > 0)
        .ok_or_else(|| Error::new("Invalid global ID"))
}

pub(in crate::v4::graphql) async fn create(
    ctx: &Context<'_>,
    input: WorkItemCreateInput,
) -> Result<WorkItemCreatePayload> {
    let request = ctx.data::<ApiRequest>()?;
    if !input.namespace_path.contains('/') || request.actor.is_empty() {
        return Err(Error::new(DENIED));
    }
    let mut payload = WorkItemCreatePayload {
        work_item: None,
        errors: vec![],
        client_mutation_id: input.client_mutation_id,
    };
    let Some((kind, _, _)) = data::TYPES
        .iter()
        .find(|(_, id, _)| *id == input.work_item_type_id.0)
    else {
        payload.errors.push("Invalid work item type".into());
        return Ok(payload);
    };
    let assignees = input
        .assignees_widget
        .map(|w| w.assignee_ids)
        .unwrap_or_default();
    if assignees.len() > 1 {
        payload.errors.push("Only one assignee is supported".into());
    }
    if input
        .crm_contacts_widget
        .is_some_and(|w| !w.contact_ids.is_empty())
    {
        payload.errors.push("CRM contacts are unavailable".into());
    }
    if !payload.errors.is_empty() {
        return Ok(payload);
    }
    let mut issue = issues::NewIssue::report(
        input.title,
        input.description_widget.and_then(|w| w.description),
        input.confidential.unwrap_or_default(),
    );
    issue.issue_type = Some((*kind).to_owned());
    issue.assignment = members::Assignment::single(assignees.first().map(|user| user.0));
    issue.milestone_id = input
        .milestone_widget
        .map(WorkItemWidgetMilestoneInput::value)
        .transpose()?
        .flatten();
    if let Some(dates) = input.start_and_due_date_widget {
        [issue.start_date, issue.due_date] = dates.fields();
    }
    if let Some(labels) = input.labels_widget {
        issue.label_ids = labels
            .label_ids
            .iter()
            .map(|id| global_id(id, &["ProjectLabel", "GroupLabel"]))
            .collect::<Result<_>>()?;
    }
    match issues::create_report(&request.app, &request.headers, &input.namespace_path, issue).await
    {
        Ok((project, issue)) => {
            payload.work_item = detail::read(ctx, &project.project, &issue.iid.to_string()).await?;
        }
        Err(WriteError::Access(error)) => return Err(graphql_error(error)),
        Err(WriteError::Validation(_, Json(body))) => {
            payload.errors.push(date_error(&body).unwrap_or_else(|| {
                body["message"]
                    .as_str()
                    .or_else(|| body["error"].as_str())
                    .unwrap_or("Invalid work item")
                    .to_owned()
            }))
        }
    }
    Ok(payload)
}

#[derive(SimpleObject)]
#[graphql(name = "WorkItemDescriptionTemplate")]
struct DescriptionTemplate {
    name: String,
    project_id: BigInt,
    category: &'static str,
}

#[derive(SimpleObject)]
#[graphql(name = "WorkItemDescriptionTemplateConnection")]
pub(in crate::v4::graphql) struct DescriptionTemplateConnection {
    nodes: Vec<DescriptionTemplate>,
}

pub(in crate::v4::graphql) async fn templates(
    ctx: &Context<'_>,
    project: &Project,
) -> Result<DescriptionTemplateConnection> {
    let request = ctx.data::<ApiRequest>()?;
    let mut nodes = vec![];
    if project.code_visible() {
        let (_, repo) = open_repository(&request.app, request.actor.clone(), project.clone())
            .map_err(graphql_error)?;
        for entry in description_templates::entries(&repo, "issues")
            .await
            .map_err(graphql_error)?
        {
            if let Some(name) = entry.name.strip_suffix(".md") {
                nodes.push(DescriptionTemplate {
                    name: name.to_owned(),
                    project_id: BigInt(project.api_id as u64),
                    category: "Project Templates",
                });
            }
        }
    }
    Ok(DescriptionTemplateConnection { nodes })
}

#[derive(InputObject)]
pub(in crate::v4::graphql) struct TemplateContentInput {
    name: String,
    project_id: BigInt,
    from_namespace: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct DescriptionTemplateContent {
    content: String,
}

pub(in crate::v4::graphql) async fn template_content(
    ctx: &Context<'_>,
    input: TemplateContentInput,
) -> Result<Option<DescriptionTemplateContent>> {
    let request = ctx.data::<ApiRequest>()?;
    let by_id = input.from_namespace.is_none();
    let target = input
        .from_namespace
        .unwrap_or_else(|| input.project_id.0.to_string());
    let (project, repo) =
        match v4::readable_repository(&request.app, &request.headers, &target).await {
            Ok(found) => found,
            Err(error) if by_id && error.0 == axum::http::StatusCode::NOT_FOUND => return Ok(None),
            Err(error) => return Err(graphql_error(error)),
        };
    if project.api_id as u64 != input.project_id.0 {
        return Err(Error::new(DENIED));
    }
    Ok(description_templates::content(&repo, "issues", &input.name)
        .await
        .map_err(graphql_error)?
        .map(|content| DescriptionTemplateContent { content }))
}
