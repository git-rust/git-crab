use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};

/// GitLab accepts a bare image name and an expanded mapping with executor options.
#[derive(Clone, Deserialize)]
#[serde(untagged)]
pub(super) enum Config {
    Name(String),
    Detailed(Details),
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Details {
    name: String,
    entrypoint: Option<Vec<String>>,
    pull_policy: Option<Policies>,
}

#[derive(Clone, Deserialize)]
#[serde(untagged)]
enum Policies {
    Single(Policy),
    List(Vec<Policy>),
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
enum Policy {
    Always,
    IfNotPresent,
    Never,
}

#[derive(Clone, Serialize)]
pub(super) struct Image {
    name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    entrypoint: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pull_policy: Option<Vec<Policy>>,
}

impl Config {
    pub(super) fn resolve(self) -> Result<Image> {
        let Details {
            name,
            entrypoint,
            pull_policy,
        } = match self {
            Self::Name(name) => Details {
                name,
                entrypoint: None,
                pull_policy: None,
            },
            Self::Detailed(details) => details,
        };
        ensure!(
            !name.trim().is_empty() && name.len() <= 1024 && !name.contains('\0'),
            "invalid image name"
        );
        if let Some(args) = &entrypoint {
            ensure!(
                args.len() <= 128 && args.iter().all(|s| s.len() <= 8192 && !s.contains('\0')),
                "invalid image entrypoint"
            );
        }
        let pull_policy = pull_policy.map(|value| match value {
            Policies::Single(item) => vec![item],
            Policies::List(list) => list,
        });
        if let Some(policies) = &pull_policy {
            ensure!(
                !policies.is_empty() && policies.len() <= 32,
                "invalid image pull policy"
            );
        }
        Ok(Image {
            name,
            entrypoint,
            pull_policy,
        })
    }
}

pub(super) fn services(configs: Vec<Config>) -> Result<Vec<Image>> {
    ensure!(configs.len() <= 100, "too many service images");
    configs.into_iter().map(Config::resolve).collect()
}
