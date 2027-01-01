use crate::{
    access::{WebResult, internal},
    v4::Project,
};
use async_graphql::{Interface, SimpleObject};

#[derive(Default, SimpleObject)]
pub(in crate::v4::graphql) struct NamespaceAvailableFeatures {
    has_issue_weights_feature: bool,
    has_iterations_feature: bool,
    has_subepics_feature: bool,
    has_issuable_health_status_feature: bool,
    has_epics_feature: bool,
    has_scoped_labels_feature: bool,
    has_linked_items_epics_feature: bool,
    has_blocked_issues_feature: bool,
    has_custom_fields_feature: bool,
    has_duo_remote_flows_feature: bool,
}

#[derive(Default, SimpleObject)]
pub(in crate::v4::graphql) struct NamespacePermissions {
    pub(in crate::v4::graphql) create_work_item: bool,
    set_new_work_item_metadata: bool,
    create_label: bool,
    pub(in crate::v4::graphql) create_projects: bool,
    admin_issue: bool,
    admin_project: bool,
    import_work_items: bool,
    read_crm_contact: bool,
    read_crm_organization: bool,
    create_saved_view: bool,
}

impl NamespacePermissions {
    pub(in crate::v4::graphql) fn group(group: &crate::v4::groups::Namespace) -> Self {
        let writable = !group.archived;
        Self {
            set_new_work_item_metadata: writable && group.access_level >= 10,
            create_label: writable && group.access_level >= 30,
            admin_issue: writable && group.access_level >= 15,
            ..Default::default()
        }
    }

    pub(in crate::v4::graphql) async fn project(
        db: &sqlx::PgPool,
        project: &Project,
        actor: &str,
    ) -> WebResult<(Self, bool)> {
        let (writable, available): (bool, bool) = sqlx::query_as(
            "SELECT NOT p.archived AND p.deletion_marked_at IS NULL AND NOT forge_group_pending_deletion(p.namespace_id)
             AND NOT forge_group_archived(p.namespace_id),forge_issues_available(p.id,$2)
             FROM forge_projects p WHERE p.id=$1",
        )
        .bind(project.id)
        .bind(actor)
        .fetch_one(db)
        .await
        .map_err(internal)?;
        let level = project
            .direct_level
            .max(project.group_level)
            .unwrap_or_default();
        let can_plan = writable && level >= 15;
        Ok((
            Self {
                create_work_item: available && writable && !actor.is_empty(),
                set_new_work_item_metadata: available && writable && level >= 10,
                create_label: can_plan,
                create_projects: false,
                admin_issue: can_plan && available,
                admin_project: writable && level >= 40,
                import_work_items: can_plan && available,
                read_crm_contact: false,
                read_crm_organization: false,
                create_saved_view: !actor.is_empty()
                    && level >= super::saved_views::MINIMUM_WRITE_ROLE,
            },
            writable && available,
        ))
    }
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct ProjectNamespaceLinks {
    issues_list: String,
    new_issue_path: String,
    sign_in: String,
    register: String,
    namespace_full_path: String,
    group_path: Option<String>,
    releases_path: String,
    contribution_guide_path: Option<String>,
    labels_manage: Option<String>,
    new_project: Option<String>,
    report_abuse: Option<String>,
    user_export_email: Option<String>,
    emails_help_page_path: Option<String>,
    markdown_help_path: Option<String>,
    quick_actions_help_path: Option<String>,
    calendar_path: Option<String>,
    rss_path: Option<String>,
    autocomplete_award_emojis_path: Option<String>,
    new_work_item_email_address: Option<String>,
    project_import_jira_path: Option<String>,
    export_csv_path: Option<String>,
}

#[derive(Interface)]
#[expect(
    clippy::duplicated_attributes,
    reason = "GraphQL fields share return types"
)]
#[graphql(
    field(name = "issuesList", method = "issues_list", ty = "&String"),
    field(name = "newIssuePath", method = "new_issue_path", ty = "&String"),
    field(name = "signIn", method = "sign_in", ty = "&String"),
    field(name = "register", ty = "&String"),
    field(
        name = "namespaceFullPath",
        method = "namespace_full_path",
        ty = "&String"
    ),
    field(name = "groupPath", method = "group_path", ty = "&Option<String>"),
    field(
        name = "contributionGuidePath",
        method = "contribution_guide_path",
        ty = "&Option<String>"
    ),
    field(
        name = "labelsManage",
        method = "labels_manage",
        ty = "&Option<String>"
    ),
    field(name = "newProject", method = "new_project", ty = "&Option<String>"),
    field(name = "reportAbuse", method = "report_abuse", ty = "&Option<String>"),
    field(
        name = "userExportEmail",
        method = "user_export_email",
        ty = "&Option<String>"
    ),
    field(
        name = "emailsHelpPagePath",
        method = "emails_help_page_path",
        ty = "&Option<String>"
    ),
    field(
        name = "markdownHelpPath",
        method = "markdown_help_path",
        ty = "&Option<String>"
    ),
    field(
        name = "quickActionsHelpPath",
        method = "quick_actions_help_path",
        ty = "&Option<String>"
    ),
    field(
        name = "calendarPath",
        method = "calendar_path",
        ty = "&Option<String>"
    ),
    field(name = "rssPath", method = "rss_path", ty = "&Option<String>"),
    field(
        name = "autocompleteAwardEmojisPath",
        method = "autocomplete_award_emojis_path",
        ty = "&Option<String>"
    )
)]
pub(in crate::v4::graphql) enum NamespacesLinkPaths {
    Project(ProjectNamespaceLinks),
    Group(GroupNamespaceLinks),
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct GroupNamespaceLinks {
    issues_list: String,
    new_issue_path: String,
    sign_in: String,
    register: String,
    namespace_full_path: String,
    group_path: Option<String>,
    contribution_guide_path: Option<String>,
    labels_manage: Option<String>,
    new_project: Option<String>,
    report_abuse: Option<String>,
    user_export_email: Option<String>,
    emails_help_page_path: Option<String>,
    markdown_help_path: Option<String>,
    quick_actions_help_path: Option<String>,
    calendar_path: Option<String>,
    rss_path: Option<String>,
    autocomplete_award_emojis_path: Option<String>,
}

impl NamespacesLinkPaths {
    pub(in crate::v4::graphql) fn group(
        group: &crate::v4::groups::Namespace,
        user_export_email: Option<String>,
    ) -> Self {
        let path = format!("/groups/{}/-", group.full_path);
        GroupNamespaceLinks {
            issues_list: format!("{path}/issues"),
            new_issue_path: format!("{path}/work_items"),
            sign_in: "/users/sign_in?redirect_to_referer=yes".to_owned(),
            register: "/users/sign_up?redirect_to_referer=yes".to_owned(),
            namespace_full_path: group.full_path.clone(),
            group_path: Some(group.full_path.clone()),
            contribution_guide_path: None,
            labels_manage: Some(format!("{path}/labels")),
            new_project: Some(format!("/projects/new?namespace_id={}", group.id)),
            report_abuse: Some("/-/abuse_reports/add_category".to_owned()),
            user_export_email,
            emails_help_page_path: Some("/help/development/emails.md#email-namespace".to_owned()),
            markdown_help_path: Some("/help/user/markdown.md".to_owned()),
            quick_actions_help_path: Some("/help/user/project/quick_actions.md".to_owned()),
            calendar_path: None,
            rss_path: None,
            autocomplete_award_emojis_path: Some("/-/autocomplete/award_emojis".to_owned()),
        }
        .into()
    }
}

impl ProjectNamespaceLinks {
    pub(in crate::v4::graphql) fn project(
        project: &Project,
        user_export_email: Option<String>,
    ) -> Self {
        let path = format!("/{}/{}", project.owner, project.name);
        Self {
            issues_list: format!("{path}/-/issues"),
            new_issue_path: format!("{path}/-/issues/new"),
            sign_in: "/users/sign_in?redirect_to_referer=yes".to_owned(),
            register: "/users/sign_up?redirect_to_referer=yes".to_owned(),
            namespace_full_path: project.owner.clone(),
            group_path: (project.namespace_kind == "group").then(|| project.owner.clone()),
            releases_path: format!("{path}/-/releases.json"),
            contribution_guide_path: None,
            labels_manage: Some(format!("{path}/-/labels")),
            new_project: Some(if project.namespace_kind == "group" {
                format!("/projects/new?namespace_id={}", project.namespace_id)
            } else {
                "/projects/new".to_owned()
            }),
            report_abuse: Some("/-/abuse_reports/add_category".to_owned()),
            user_export_email,
            emails_help_page_path: Some("/help/development/emails.md#email-namespace".to_owned()),
            markdown_help_path: Some("/help/user/markdown.md".to_owned()),
            quick_actions_help_path: Some("/help/user/project/quick_actions.md".to_owned()),
            calendar_path: Some(format!("{path}/-/work_items.ics")),
            rss_path: Some(format!("{path}/-/work_items.atom")),
            autocomplete_award_emojis_path: Some("/-/autocomplete/award_emojis".to_owned()),
            new_work_item_email_address: None,
            project_import_jira_path: Some(format!("{path}/-/import/jira")),
            export_csv_path: Some(format!("{path}/-/issues/export_csv")),
        }
    }
}

#[derive(Interface)]
#[expect(
    clippy::duplicated_attributes,
    reason = "GraphQL fields share return types"
)]
#[graphql(
    name = "NamespaceMetadata",
    field(
        name = "timeTrackingLimitToHours",
        ty = "&bool",
        method = "time_tracking_limit_to_hours"
    ),
    field(
        name = "isIssueRepositioningDisabled",
        ty = "&bool",
        method = "is_issue_repositioning_disabled"
    ),
    field(name = "showNewWorkItem", ty = "&bool", method = "show_new_work_item"),
    field(
        name = "maxAttachmentSize",
        ty = "&String",
        method = "max_attachment_size"
    )
)]
pub(in crate::v4::graphql) enum Metadata {
    Project(ProjectNamespaceMetadata),
    Group(GroupNamespaceMetadata),
}

impl Metadata {
    pub(in crate::v4::graphql) fn group(has_projects: bool) -> Self {
        // CE creates issues inside the selected project, never on a group.
        GroupNamespaceMetadata {
            time_tracking_limit_to_hours: false,
            is_issue_repositioning_disabled: false,
            show_new_work_item: false,
            max_attachment_size: format!("{} MiB", crate::v4::uploads::SIZE_LIMIT / (1024 * 1024)),
            has_projects,
        }
        .into()
    }

    pub(in crate::v4::graphql) fn project(project: &Project, show_new_work_item: bool) -> Self {
        ProjectNamespaceMetadata {
            time_tracking_limit_to_hours: false,
            is_issue_repositioning_disabled: false,
            show_new_work_item,
            max_attachment_size: format!("{} MiB", crate::v4::uploads::SIZE_LIMIT / (1024 * 1024)),
            default_branch: project
                .code_visible()
                .then(|| project.default_branch.clone()),
        }
        .into()
    }
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct ProjectNamespaceMetadata {
    time_tracking_limit_to_hours: bool,
    is_issue_repositioning_disabled: bool,
    show_new_work_item: bool,
    max_attachment_size: String,
    default_branch: Option<String>,
}

#[derive(SimpleObject)]
pub(in crate::v4::graphql) struct GroupNamespaceMetadata {
    time_tracking_limit_to_hours: bool,
    is_issue_repositioning_disabled: bool,
    show_new_work_item: bool,
    max_attachment_size: String,
    has_projects: bool,
}
