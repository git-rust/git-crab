//! The order in which the existing importers run.

use super::{
    data::Data,
    source::{Project, Source},
};
use crate::migration_plan::{NamespaceType, Support};
use anyhow::{Context, Result};
use serde::Serialize;
use std::collections::BTreeMap;

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Stage {
    Accounts,
    Groups,
    Repository,
    ProjectMembers,
    Labels,
    Milestones,
    Issues,
    Releases,
    Fork,
    MergeRequests,
    #[serde(untagged)]
    Data(Data),
}

impl Stage {
    pub fn name(self) -> &'static str {
        match self {
            Self::Accounts => "accounts",
            Self::Groups => "groups",
            Self::Repository => "repository",
            Self::ProjectMembers => "project_members",
            Self::Labels => "labels",
            Self::Milestones => "milestones",
            Self::Issues => "issues",
            Self::Releases => "releases",
            Self::Fork => "fork",
            Self::MergeRequests => "merge_requests",
            Self::Data(data) => data.name(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "type", content = "source_id", rename_all = "snake_case")]
pub(super) enum Subject {
    Instance,
    Group(i64),
    Project(i64),
}

impl Subject {
    /// Key of the checkpoint row.
    pub fn key(self) -> String {
        match self {
            Self::Instance => "instance".to_owned(),
            Self::Group(id) => format!("group:{id}"),
            Self::Project(id) => format!("project:{id}"),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub(super) struct Step {
    pub subject: Subject,
    pub stage: Stage,
}

pub(super) fn tree(project: i64) -> String {
    format!("projects/{project}/tree")
}

pub(super) fn relation(project: i64, stage: Stage) -> String {
    format!("{}/{}.ndjson", tree(project), stage.name())
}

/// Accounts and groups come first, then every repository, so that source IDs are reserved before
/// anything refers to them. Fork links precede merge requests, which need the fork network.
pub(super) fn order(source: &Source) -> Vec<Step> {
    let mut steps = vec![Step {
        subject: Subject::Instance,
        stage: Stage::Accounts,
    }];
    let roots = source
        .namespaces
        .values()
        .filter(|row| row.kind == NamespaceType::Group && row.parent_id.is_none());
    steps.extend(roots.map(|row| Step {
        subject: Subject::Group(row.id),
        stage: Stage::Groups,
    }));
    let mut each = |stage: Stage, wanted: &dyn Fn(&Project) -> bool| {
        steps.extend(
            source
                .projects
                .values()
                .filter(|project| wanted(project))
                .map(|project| Step {
                    subject: Subject::Project(project.source_project),
                    stage,
                }),
        );
    };
    let exported =
        |stage| move |project: &Project| source.has(&relation(project.source_project, stage));
    each(Stage::Repository, &|_| true);
    each(Stage::ProjectMembers, &exported(Stage::ProjectMembers));
    for &data in Data::BEFORE_DISCUSSIONS {
        each(Stage::Data(data), &|project| data.planned(source, project));
    }
    for stage in [
        Stage::Labels,
        Stage::Milestones,
        Stage::Issues,
        Stage::Releases,
    ] {
        each(stage, &exported(stage));
    }
    // The manifest carries a finding for a fork whose parent is outside the plan.
    each(Stage::Fork, &|project| {
        source.planned_parent(project).is_some()
    });
    each(Stage::MergeRequests, &exported(Stage::MergeRequests));
    for &data in Data::AFTER_DISCUSSIONS {
        each(Stage::Data(data), &|project| data.planned(source, project));
    }
    steps
}

/// Records of one project that another importer still has to transfer.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub(super) struct Remaining {
    pub record_type: String,
    pub action: String,
}

/// Role-only rules are installed and verified alongside Git refs. An optional
/// full snapshot with deploy-key exceptions runs after the key import.
pub(super) const PROTECTION: [(&str, &str); 2] = [
    ("protected_branches", "protected-branches.ndjson"),
    ("protected_tags", "protected-tags.ndjson"),
];

/// Types that the stages above import and the final audit checks.
const COVERED: [&str; 15] = [
    "issue_links",
    "issue_notes",
    "issue_state_events",
    "issues",
    "labels",
    "merge_request_approvals",
    "merge_request_diff_versions",
    "merge_request_links",
    "merge_request_notes",
    "merge_request_state_events",
    "merge_requests",
    "milestones",
    "project_members",
    "release_links",
    "releases",
];

pub(super) fn remaining(source: &Source, project: &Project) -> Vec<Remaining> {
    project
        .support
        .iter()
        .filter_map(|(name, support)| {
            if !matches!(support, Support::Supported | Support::NeedsAction)
                || COVERED.contains(&name.as_str())
            {
                return None;
            }
            let required = if let Some((_, file)) = PROTECTION.iter().find(|(kind, _)| kind == name)
            {
                *file
            } else {
                // Other operator actions (e.g. issuing new tokens) have their own findings.
                let data = Data::all().find(|data| data.name() == name)?;
                if data.planned(source, project) {
                    return None;
                }
                data.required()
            };
            let path = format!("projects/{}/{required}", project.source_project);
            (!source.has(&path)).then(|| Remaining {
                record_type: name.clone(),
                action: format!(
                    "Include {path} in a new approved snapshot and import on a clean target"
                ),
            })
        })
        .collect()
}

/// The local account that owns the project's namespace.
pub(super) fn owner<'a>(
    source: &Source,
    project: &'a Project,
    group_owner: Option<&'a str>,
) -> Result<&'a str> {
    if source.is_personal(project) {
        Ok(project.route()?.0)
    } else {
        group_owner.context("the manifest contains groups; name their owner with --group-owner")
    }
}

/// Keep the plan in execution order and name the prerequisites that cross
/// project boundaries (in particular, merge requests from a fork).
pub(super) fn plan(source: &Source) -> Result<Vec<serde_json::Value>> {
    let ordered = order(source);
    let roots: BTreeMap<_, _> = source.groups().collect();
    let mut previous = BTreeMap::new();
    let mut forks: BTreeMap<i64, Vec<Step>> = BTreeMap::new();
    let mut plan = Vec::new();
    for step in ordered {
        let mut row = serde_json::to_value(step)?;
        let mut requires = Vec::new();
        let accounts = Step {
            subject: Subject::Instance,
            stage: Stage::Accounts,
        };
        match step.subject {
            Subject::Instance => {}
            Subject::Group(_) => requires.push(accounts),
            Subject::Project(id) => {
                let project = &source.projects[&id];
                row["target_path"] = serde_json::json!(project.target_path);
                if let Some(prior) = previous.insert(id, step) {
                    requires.push(prior);
                } else {
                    let root = roots.get(&project.namespace_id);
                    requires.push(root.map_or(accounts, |&root| Step {
                        subject: Subject::Group(root),
                        stage: Stage::Groups,
                    }));
                }
                match step.stage {
                    Stage::Fork => {
                        if let Some(parent) = source.planned_parent(project) {
                            requires.push(Step {
                                subject: Subject::Project(parent),
                                stage: Stage::Repository,
                            });
                            forks.entry(parent).or_default().push(step);
                        }
                    }
                    Stage::MergeRequests => requires.extend(forks.remove(&id).unwrap_or_default()),
                    _ => {}
                }
            }
        }
        row["depends_on"] = serde_json::to_value(requires)?;
        plan.push(row);
    }
    Ok(plan)
}
