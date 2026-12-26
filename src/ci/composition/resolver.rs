//! Resolve one document's declarations into its direct children in include order.
//! The caller owns traversal, active-path cycle checks, input parsing and merges.
//! Each load shares its resolver with header lookup, then drops it so a later
//! lint or pipeline sees newly published refs. Cached revisions never grant access.
//! The caller reopens external repositories for each file before reading bytes.

use super::{
    ComponentRevisions, Declaration, EmptyProjectRef, ExternalSource, Include, IncludeContext,
    IncludedFile, LoadLimits, Location, MAX_INCLUDES, ProjectDeclaration, ProjectSources,
    component_file, expand_include_variables, include_entries, include_strings, include_variables,
    interpolation_variables, paths, patterns, project_repo, project_source, wildcard,
};
use crate::{
    App,
    ci::{include_rules, inputs},
    repository::Repo,
};
use anyhow::{Result, ensure};
use std::collections::{BTreeMap, HashMap};
use yaml_serde::Value;

#[derive(Default)]
pub(super) struct Resolver {
    file_cache: HashMap<Option<ExternalSource>, Vec<String>>,
    component_revisions: ComponentRevisions,
    predefined_variables: Option<BTreeMap<String, inputs::ExpansionVariable>>,
    pub(super) input_variables: Option<BTreeMap<String, inputs::ExpansionVariable>>,
    pub(super) sources: ProjectSources,
    pub(super) rules: include_rules::State,
}

/// A submitted lint document can use different refs for its root and local
/// includes. Nested project files read their own tree at the selected SHA.
pub(super) struct Parent<'a> {
    pub root: &'a Repo,
    pub root_sha: Option<&'a str>,
    pub source_repo: &'a Repo,
    pub child_sha: Option<&'a str>,
    pub location: &'a Location,
    pub anonymous: bool,
    pub literal_project_refs: bool,
}

impl Resolver {
    async fn declarations(
        &mut self,
        app: &App,
        context: &mut IncludeContext<'_, '_>,
        parent: &Parent<'_>,
        mut include: Value,
    ) -> Result<Vec<Declaration>> {
        let repo = parent.root;
        let location = parent.location;
        let anonymous = parent.anonymous;
        let anonymous_variables = BTreeMap::new();
        // A plain submitted document has no spec header to rewrite these fields.
        let mut literal_project_refs = parent.literal_project_refs;
        if literal_project_refs {
            include_strings(&mut include, Some(&["project", "ref"]), |value| {
                literal_project_refs &= !value.contains(['$', '%']);
            });
        }
        let tree = (!location.template && (!anonymous || location.external.is_some()))
            .then_some(parent.child_sha)
            .flatten()
            .map(|sha| (parent.source_repo, sha));
        let mut include = Value::Sequence(
            self.rules
                .filter(
                    app,
                    context,
                    include_rules::Source {
                        root: repo,
                        tree,
                        isolated: anonymous || location.template,
                        root_sha: parent.root_sha,
                    },
                    include_entries(include)?,
                )
                .await?,
        );
        let mut needs_expansion = false;
        include_strings(&mut include, None, |value| {
            needs_expansion |= value.contains(['$', '%'])
        });
        if needs_expansion {
            let values = if anonymous {
                &anonymous_variables
            } else if location.template {
                if self.predefined_variables.is_none() {
                    self.predefined_variables = Some(
                        include_variables(app, repo, context)
                            .await?
                            .into_iter()
                            .map(|(key, value)| {
                                (key.to_owned(), inputs::ExpansionVariable::Plain(value))
                            })
                            .collect(),
                    );
                }
                self.predefined_variables.as_ref().unwrap()
            } else {
                if self.input_variables.is_none() {
                    self.input_variables = Some(interpolation_variables(app, repo, context).await?);
                }
                self.input_variables.as_ref().unwrap()
            };
            expand_include_variables(&mut include, values)?;
        }
        let declarations = patterns(include);
        // Only the inline document can prove the requester already saw this project path.
        if literal_project_refs
            && let Err(error) = &declarations
            && let Some(EmptyProjectRef(project)) = error.downcast_ref()
        {
            let project = project.to_ascii_lowercase();
            project_repo(app, context.actor, &project).await?;
            anyhow::bail!("Project `{project}` reference `` does not exist!");
        }

        declarations
    }

    /// Charge the same count used by spec headers. The loader accounts for
    /// bytes and enforces the shared deadline when each child is opened.
    pub(super) async fn resolve(
        &mut self,
        app: &App,
        context: &mut IncludeContext<'_, '_>,
        parent: Parent<'_>,
        include: Value,
        limits: &mut LoadLimits,
    ) -> Result<Vec<IncludedFile>> {
        let declarations = self.declarations(app, context, &parent, include).await?;
        let Parent {
            location,
            source_repo,
            child_sha,
            anonymous,
            ..
        } = parent;
        let path = &location.path;
        let mut children = Vec::new();
        for declaration in declarations {
            let arguments = declaration.inputs;
            match declaration.source {
                Include::Local(pattern) => {
                    ensure!(
                        !anonymous || location.external.is_some(),
                        "Local file `{pattern}` has no project context"
                    );
                    if pattern.contains('*') {
                        let re = wildcard(&pattern)?;
                        let files = match self.file_cache.entry(location.external.clone()) {
                            std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                            std::collections::hash_map::Entry::Vacant(entry) => {
                                entry.insert(match child_sha {
                                    Some(sha) => paths(source_repo, sha).await?,
                                    None => Vec::new(),
                                })
                            }
                        };
                        for file in files
                            .iter()
                            .filter(|file| *file != path && re.is_match(file))
                        {
                            ensure!(
                                limits.count + children.len() < MAX_INCLUDES,
                                "too many CI includes"
                            );
                            children.push(IncludedFile {
                                location: Location {
                                    path: file.clone(),
                                    external: location.external.clone(),
                                    template: false,
                                    remote: None,
                                    anonymous,
                                    artifact_job: None,
                                },
                                project: None,
                                inputs: arguments.clone(),
                            });
                        }
                    } else {
                        children.push(IncludedFile {
                            location: Location {
                                path: pattern,
                                external: location.external.clone(),
                                template: false,
                                remote: None,
                                anonymous,
                                artifact_job: None,
                            },
                            project: None,
                            inputs: arguments,
                        });
                    }
                }
                Include::Template(path) => children.push(IncludedFile {
                    location: Location {
                        path,
                        external: location.external.clone(),
                        template: true,
                        remote: None,
                        anonymous,
                        artifact_job: None,
                    },
                    project: None,
                    inputs: arguments,
                }),
                Include::Remote(remote) => children.push(IncludedFile {
                    location: Location {
                        path: remote.label().to_string(),
                        external: None,
                        template: false,
                        remote: Some(remote),
                        anonymous,
                        artifact_job: None,
                    },
                    project: None,
                    inputs: arguments,
                }),
                Include::Component(address) => children.push(
                    component_file(
                        app,
                        context,
                        &mut self.component_revisions,
                        location,
                        address,
                        arguments,
                    )
                    .await?,
                ),
                Include::Artifact { path, job } => {
                    ensure!(
                        !anonymous,
                        "remote includes cannot access pipeline artifacts"
                    );
                    children.push(IncludedFile {
                        location: Location {
                            path,
                            external: location.external.clone(),
                            template: false,
                            remote: None,
                            anonymous,
                            artifact_job: Some(job),
                        },
                        project: None,
                        inputs: arguments,
                    });
                }
                Include::Project {
                    project,
                    reference,
                    files,
                } => {
                    let reference = reference.unwrap_or_else(|| "HEAD".to_owned());
                    let source = project_source(
                        app,
                        if anonymous { "" } else { context.actor },
                        &project,
                        &reference,
                        anonymous,
                        &mut self.sources,
                    )
                    .await?;
                    children.extend(files.into_iter().map(|file| IncludedFile {
                        location: Location {
                            path: file,
                            external: Some(source.clone()),
                            template: false,
                            remote: None,
                            anonymous,
                            artifact_job: None,
                        },
                        project: Some(ProjectDeclaration {
                            display_parent: location.external.clone().map(Box::new),
                            display_anonymous: anonymous,
                            reference: reference.clone(),
                            component: None,
                        }),
                        inputs: arguments.clone(),
                    }));
                }
            }
            ensure!(
                limits.count + children.len() <= MAX_INCLUDES,
                "too many CI includes"
            );
        }

        limits.count += children.len();
        Ok(children)
    }
}
