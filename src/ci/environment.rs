use anyhow::{Context, Result, ensure};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::PgConnection;
use std::{collections::BTreeMap, sync::LazyLock};
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(untagged)]
pub(super) enum Definition {
    Name(String),
    Details(Environment),
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Environment {
    pub name: String,
    #[serde(default)]
    pub action: Action,
    pub url: Option<String>,
    pub deployment_tier: Option<String>,
    pub auto_stop_in: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub on_stop: Option<String>,
}

impl Environment {
    pub(super) fn stop_seconds(&self) -> Result<Option<f64>> {
        self.auto_stop_in
            .as_deref()
            .map(super::artifact_expiry::seconds)
            .transpose()
            .map(Option::flatten)
            .context("invalid CI environment auto_stop_in")
    }

    pub(super) async fn link(&self, db: &mut PgConnection, project: Uuid) -> Result<i64> {
        let existing = sqlx::query_scalar(
            "SELECT id FROM ci_environments WHERE project_id=$1 AND name=$2 FOR KEY SHARE",
        )
        .bind(project)
        .bind(&self.name)
        .fetch_optional(&mut *db)
        .await?;
        if let Some(id) = existing {
            return Ok(id);
        }
        let id = sqlx::query_scalar(
            "INSERT INTO ci_environments(project_id,name,slug,tier,auto_stop_at)
             VALUES($1,$2,$3,$4,clock_timestamp()+$5::double precision*interval '1 second')
             ON CONFLICT(project_id,name) DO UPDATE SET name=excluded.name RETURNING id",
        )
        .bind(project)
        .bind(&self.name)
        .bind(slug(&self.name))
        .bind(
            self.deployment_tier
                .as_deref()
                .unwrap_or_else(|| guess_tier(&self.name)),
        )
        .bind(self.stop_seconds()?)
        .fetch_one(db)
        .await?;
        Ok(id)
    }
}

#[derive(Default, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Action {
    #[default]
    Start,
    Stop,
    Prepare,
    Verify,
    Access,
}

impl Action {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Start => "start",
            Self::Stop => "stop",
            Self::Prepare => "prepare",
            Self::Verify => "verify",
            Self::Access => "access",
        }
    }
}

impl Definition {
    pub fn resolve(self, variables: Option<&BTreeMap<String, String>>) -> Result<Environment> {
        let mut environment = match self {
            Self::Name(name) => Environment {
                name,
                action: Action::Start,
                url: None,
                deployment_tier: None,
                auto_stop_in: None,
                on_stop: None,
            },
            Self::Details(environment) => environment,
        };
        resolve_name(&mut environment.name, variables)?;
        if let Some(variables) = variables
            && let Some(timeout) = &mut environment.auto_stop_in
        {
            expand(timeout, variables).context("invalid CI environment auto_stop_in")?;
        }
        if let Some(url) = &environment.url {
            ensure!(
                url.len() <= 255
                    && !url.contains('$')
                    && url::Url::parse(url).is_ok_and(|url| {
                        matches!(url.scheme(), "http" | "https")
                            && url.has_host()
                            && url.username().is_empty()
                            && url.password().is_none()
                    }),
                "invalid or unsupported CI environment URL"
            );
        }
        ensure!(
            environment.deployment_tier.as_deref().is_none_or(|tier| {
                matches!(
                    tier,
                    "production" | "staging" | "testing" | "development" | "other"
                )
            }),
            "invalid CI environment deployment tier"
        );
        if variables.is_some()
            || environment
                .auto_stop_in
                .as_deref()
                .is_some_and(|v| !v.contains('$'))
        {
            environment.stop_seconds()?;
        }
        Ok(environment)
    }
}

pub(super) fn validate_stop_jobs(jobs: &yaml_serde::Mapping) -> Result<()> {
    use yaml_serde::Value;
    for (name, job) in jobs {
        let Some(environment) = job.get("environment") else {
            continue;
        };
        let Some(stop) = environment.get("on_stop").and_then(Value::as_str) else {
            continue;
        };
        let name = name.as_str().unwrap_or("");
        let job = jobs
            .get(stop)
            .with_context(|| format!("{name} job: on_stop job {stop} is not defined"))?;
        let stop_environment = job.get("environment").with_context(|| {
            format!("{name} job: on_stop job {stop} does not have environment defined")
        })?;
        let stop_name = stop_environment
            .as_str()
            .or_else(|| stop_environment.get("name").and_then(Value::as_str));
        ensure!(
            environment.get("name").and_then(Value::as_str) == stop_name,
            "{name} job: on_stop job {stop} have different environment name"
        );
        ensure!(
            stop_environment.get("action").and_then(Value::as_str) == Some("stop"),
            "{name} job: on_stop job {stop} needs to have action stop defined"
        );
    }
    Ok(())
}

pub(super) fn resolve_name(
    name: &mut String,
    variables: Option<&BTreeMap<String, String>>,
) -> Result<()> {
    if let Some(variables) = variables {
        expand(name, variables).context("invalid CI environment name")?;
    }
    ensure!(
        !name.trim().is_empty()
            && name.len() <= 255
            && !name.starts_with('/')
            && !name.ends_with('/')
            && name.bytes().all(|byte| byte.is_ascii_alphanumeric()
                || b"_/. -".contains(&byte)
                || (variables.is_none() && b"${}".contains(&byte))),
        "invalid or unsupported CI environment name"
    );
    Ok(())
}

fn expand(value: &mut String, variables: &BTreeMap<String, String>) -> Result<()> {
    for _ in 0..8 {
        if !value.contains('$') {
            break;
        }
        ensure!(value.len() <= 255, "field exceeds 255 bytes");
        let expanded = super::expand_variables(value, variables, false);
        if expanded == *value {
            break;
        }
        *value = expanded;
    }
    Ok(())
}

pub(crate) fn slug(name: &str) -> String {
    let mut result = String::new();
    if !name.starts_with(|c: char| c.is_ascii_alphabetic()) {
        result.push_str("env-");
    }
    for byte in name.bytes() {
        if byte.is_ascii_alphanumeric() {
            result.push(char::from(byte.to_ascii_lowercase()));
        } else if !result.ends_with('-') {
            result.push('-');
        }
    }
    if result == name && result.len() <= 24 {
        result.truncate(result.trim_end_matches('-').len());
        return result;
    }
    result.truncate(17);
    if !result.ends_with('-') {
        result.push('-');
    }
    // The last six base-36 digits are the SHA-256 value modulo 36^6.
    let modulo = 36_u64.pow(6);
    let mut remainder = Sha256::digest(name).into_iter().fold(0_u64, |value, byte| {
        (value * 256 + u64::from(byte)) % modulo
    });
    let mut suffix = ['0'; 6];
    for digit in suffix.iter_mut().rev() {
        *digit = char::from_digit((remainder % 36) as u32, 36).expect("base 36 digit");
        remainder /= 36;
    }
    result.extend(suffix);
    result
}

pub(crate) fn guess_tier(name: &str) -> &'static str {
    static TIERS: LazyLock<[(Regex, &str); 4]> = LazyLock::new(|| {
        [
            (Regex::new("(?i)dev|review|trunk").unwrap(), "development"),
            (
                Regex::new("(?i)test|tst|int|ac(ce)?pt|qa|qc|control|quality").unwrap(),
                "testing",
            ),
            (
                Regex::new("(?i)sta?g|mode?l|pre|demo|non").unwrap(),
                "staging",
            ),
            (Regex::new("(?i)pro?d|live").unwrap(), "production"),
        ]
    });
    TIERS
        .iter()
        .find(|(pattern, _)| pattern.is_match(name))
        .map_or("other", |(_, tier)| *tier)
}
