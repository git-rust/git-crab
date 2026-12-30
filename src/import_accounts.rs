use crate::{access, import_export, schema, sessions, v4::admin_accounts};
use anyhow::{Context, Result, ensure};
use clap::Args;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{PgConnection, PgPool, types::Json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Write,
    path::{Path, PathBuf},
    sync::LazyLock,
};

#[derive(Args)]
pub struct Options {
    /// Stable identifier of this GitLab instance, shared by repeated imports.
    #[arg(long)]
    source_instance: String,
    /// NDJSON from scripts/export-accounts.sql on the source database.
    #[arg(long)]
    source: PathBuf,
    /// Explicit source-ID to existing local-username TSV for known accounts.
    #[arg(long)]
    existing: Option<PathBuf>,
    /// Require exact public user IDs on a dedicated offline target.
    #[arg(long)]
    preserve_source_user_ids: bool,
}

impl Options {
    pub(crate) fn preserves_ids(&self) -> bool {
        self.preserve_source_user_ids
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExportedAccount {
    id: i64,
    username: Option<String>,
    name: Option<String>,
    state: Option<String>,
    user_type: Option<i16>,
    #[serde(default = "default_external")]
    external: Option<bool>,
    verified_primary_email: Option<String>,
    profile: Option<Profile>,
}

fn default_external() -> Option<bool> {
    Some(false)
}

#[derive(Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Profile {
    pub(crate) bio: Option<String>,
    pub(crate) location: Option<String>,
    pub(crate) website_url: Option<String>,
    pub(crate) organization: Option<String>,
    pub(crate) job_title: Option<String>,
    pub(crate) pronouns: Option<String>,
    pub(crate) pronunciation: Option<String>,
    pub(crate) linkedin: Option<String>,
    pub(crate) twitter: Option<String>,
    pub(crate) discord: Option<String>,
    pub(crate) bluesky: Option<String>,
    pub(crate) mastodon: Option<String>,
    pub(crate) github: Option<String>,
    pub(crate) orcid: Option<String>,
    pub(crate) preferred_language: Option<String>,
    pub(crate) text_editor: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) project_shortcut_buttons: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) appearance: Option<crate::profile_settings::Appearance>,
    pub(crate) private_profile: Option<bool>,
    pub(crate) timezone: Option<String>,
    pub(crate) include_private_contributions: Option<bool>,
    pub(crate) achievements_enabled: Option<bool>,
}

impl Profile {
    fn validate(&self, source_id: i64) -> Result<()> {
        if let Some(error) = self.validation_error() {
            anyhow::bail!("{error} in source account {source_id}");
        }
        Ok(())
    }

    pub(crate) fn validation_error(&self) -> Option<String> {
        if self
            .appearance
            .as_ref()
            .is_some_and(|appearance| !appearance.valid())
        {
            return Some("Unknown appearance preference".into());
        }
        if !matches!(
            self.text_editor.as_deref(),
            None | Some("plain_text_editor" | "rich_text_editor" | "not_set")
        ) {
            return Some("Unknown text editor".into());
        }
        for (label, value, limit) in [
            ("Bio", &self.bio, 255),
            ("Location", &self.location, 500),
            ("Website URL", &self.website_url, 500),
            ("Organization", &self.organization, 500),
            ("Job title", &self.job_title, 200),
            ("Pronouns", &self.pronouns, 50),
            ("Pronunciation", &self.pronunciation, 255),
            ("LinkedIn", &self.linkedin, 500),
            ("Twitter", &self.twitter, 500),
            ("Discord", &self.discord, 500),
            ("Bluesky", &self.bluesky, 500),
            ("Mastodon", &self.mastodon, 500),
            ("GitHub", &self.github, 500),
            ("ORCID", &self.orcid, 500),
            ("Preferred language", &self.preferred_language, 64),
        ] {
            if let Some(value) = value {
                if value.contains('\0') {
                    return Some(format!("{label} contains an invalid character"));
                }
                if value.chars().count() > limit {
                    return Some(format!(
                        "{label} is too long (maximum is {limit} characters)"
                    ));
                }
            }
        }
        if self.website_url.as_deref().is_some_and(|value| {
            !value.trim().is_empty()
                && !url::Url::parse(value)
                    .is_ok_and(|url| matches!(url.scheme(), "http" | "https") && url.has_host())
        }) {
            return Some("Website URL is not a valid URL".into());
        }

        static DISCORD: LazyLock<regex::Regex> =
            LazyLock::new(|| regex::Regex::new(r"\A[0-9]{17,20}\z").unwrap());
        static BLUESKY: LazyLock<regex::Regex> =
            LazyLock::new(|| regex::Regex::new(r"\Adid:plc:[a-z0-9]{24}\z").unwrap());
        static MASTODON: LazyLock<regex::Regex> = LazyLock::new(|| {
            regex::Regex::new(
                r"\A@?[A-Za-z0-9_][A-Za-z0-9_.%+-]*@[A-Za-z0-9_.-]+\.[A-Za-z0-9_]{2,}\z",
            )
            .unwrap()
        });
        static ORCID: LazyLock<regex::Regex> =
            LazyLock::new(|| regex::Regex::new(r"\A(?:[0-9]{4}-){3}[0-9]{3}[0-9X]\z").unwrap());
        for (value, pattern, error) in [
            (
                &self.discord,
                &*DISCORD,
                "Discord must contain only a discord user ID.",
            ),
            (
                &self.bluesky,
                &*BLUESKY,
                "Bluesky must contain only a bluesky did:plc identifier.",
            ),
            (
                &self.mastodon,
                &*MASTODON,
                "Mastodon must contain only a mastodon handle.",
            ),
            (
                &self.orcid,
                &*ORCID,
                "ORCID must contain only a valid ORCID.",
            ),
        ] {
            if value
                .as_deref()
                .is_some_and(|value| !value.trim().is_empty() && !pattern.is_match(value))
            {
                return Some(error.into());
            }
        }
        None
    }

    pub(crate) fn fill_entity(&self, user: &mut Value, account_details: bool) {
        user["bio"] = json!(self.bio);
        user["location"] = json!(self.location);
        user["website_url"] = json!(self.website_url);
        user["organization"] = json!(self.organization);
        user["job_title"] = json!(self.job_title);
        user["pronouns"] = json!(self.pronouns);
        for (field, value) in [
            ("linkedin", &self.linkedin),
            ("twitter", &self.twitter),
            ("discord", &self.discord),
            ("github", &self.github),
        ] {
            if let Some(value) = value {
                user[field] = json!(value);
            }
        }
        if account_details {
            user["preferred_language"] = json!(self.preferred_language);
            user["private_profile"] = json!(self.private_profile);
        }
    }
}

impl ExportedAccount {
    fn active_human(&self) -> bool {
        active_human(self.state.as_deref(), self.user_type)
    }

    async fn require_matching_external(
        &self,
        connection: &mut PgConnection,
        username: &str,
    ) -> Result<()> {
        let local: Option<bool> =
            sqlx::query_scalar("SELECT external IS TRUE FROM accounts WHERE username=$1 FOR SHARE")
                .bind(username)
                .fetch_optional(connection)
                .await?;
        let local = local.with_context(|| {
            format!(
                "source account {} is mapped to a missing local user",
                self.id
            )
        })?;
        ensure!(
            local == (self.external == Some(true)),
            "source account {} has a different external flag than the mapped local user",
            self.id
        );
        Ok(())
    }

    /// Create the local account without credentials. A restricted account keeps only its name.
    async fn provision(
        &self,
        connection: &mut PgConnection,
        username: &str,
        preserve_ids: bool,
    ) -> Result<()> {
        let restricted = !self.active_human();
        let name = self
            .name
            .as_deref()
            .map(str::trim)
            .filter(|name| !name.is_empty());
        ensure!(
            name.is_none_or(|name| name.len() <= 1024 && !name.chars().any(char::is_control)),
            "invalid display name in source account {}",
            self.id
        );
        let email = self
            .verified_primary_email
            .as_deref()
            .filter(|_| !restricted);
        ensure!(
            email.is_none_or(sessions::valid_email),
            "invalid verified address in source account {}",
            self.id
        );
        let profile = self.profile.as_ref().filter(|_| !restricted);
        if let Some(profile) = profile {
            profile.validate(self.id)?;
        }
        if let Some(email) = email {
            sessions::registration::lock_identity(connection, username, email).await
        } else {
            sessions::registration::lock_username(connection, username).await
        }
        .map_err(|error| anyhow::anyhow!(error.1))?;
        let (_, digest) = access::random_credential("unissued_");
        let insert = if preserve_ids {
            "INSERT INTO accounts(username, display_name, primary_email, token_digest, profile_details, external, blocked, api_id, color_scheme_id)
             OVERRIDING SYSTEM VALUE SELECT $1,$2,$3,$4,$5,$6,$7,$8,NULL"
        } else {
            "INSERT INTO accounts(username, display_name, primary_email, token_digest, profile_details, external, blocked, color_scheme_id)
             SELECT $1,$2,$3,$4,$5,$6,$7,NULL"
        };
        let statement = format!(
            "{insert} WHERE NOT EXISTS (
                SELECT FROM account_registrations WHERE username=$1 OR lower(email)=lower($3)
             ) ON CONFLICT DO NOTHING"
        );
        let mut query = sqlx::query(&statement)
            .bind(username)
            .bind(name)
            .bind(email)
            .bind(digest.as_slice())
            .bind(profile.map(Json))
            .bind(self.external)
            .bind(restricted);
        if preserve_ids {
            query = query.bind(self.id);
        }
        let inserted = query.execute(connection).await?;
        ensure!(
            inserted.rows_affected() == 1,
            "source account {} conflicts with a local account or registration",
            self.id
        );
        Ok(())
    }

    /// Use the local account that the operator chose for this author, or create it.
    async fn attribute(
        &self,
        connection: &mut PgConnection,
        username: &str,
        requested: bool,
        preserve_ids: bool,
    ) -> Result<()> {
        let local = if requested {
            blocked(connection, username).await?
        } else {
            None
        };
        ensure!(
            local != Some(false),
            "restricted source account {} is mapped to an active local user; \
             block that user or choose a new name",
            self.id
        );
        if local.is_none() {
            self.provision(connection, username, preserve_ids).await?;
        }
        Ok(())
    }
}

async fn blocked(connection: &mut PgConnection, username: &str) -> Result<Option<bool>> {
    Ok(
        sqlx::query_scalar("SELECT blocked FROM accounts WHERE username=$1 FOR NO KEY UPDATE")
            .bind(username)
            .fetch_optional(connection)
            .await?,
    )
}

/// Block an account that the source restricted after its first import.
async fn restrict(
    connection: &mut PgConnection,
    options: &Options,
    id: i64,
    username: &str,
) -> Result<()> {
    let admin: bool = sqlx::query_scalar(
        "SELECT instance_admin FROM accounts WHERE username=$1 FOR NO KEY UPDATE",
    )
    .bind(username)
    .fetch_one(&mut *connection)
    .await?;
    ensure!(
        !admin,
        "source account {id} is restricted now, but its local account is an administrator"
    );
    admin_accounts::suspend(connection, username).await?;
    sqlx::query(
        "UPDATE gitlab_account_imports SET restricted=true WHERE source_instance=$1 AND source_user=$2",
    )
    .bind(&options.source_instance)
    .bind(id)
    .execute(connection)
    .await?;
    Ok(())
}

/// Serialize account imports with the imports that turn a mapping into access.
pub(crate) async fn lock(connection: &mut PgConnection) -> Result<()> {
    sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended('forge-import-accounts',0))")
        .execute(connection)
        .await?;
    Ok(())
}

/// A local block and a source restriction both prohibit new grants. Hold
/// the account lock until the caller finishes applying the grant.
pub(crate) async fn grants_forbidden(
    connection: &mut PgConnection,
    username: &str,
) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT a.blocked OR EXISTS(SELECT FROM gitlab_account_imports i
            WHERE i.username=a.username AND i.restricted)
         FROM accounts a WHERE a.username=$1 FOR SHARE",
    )
    .bind(username)
    .fetch_optional(connection)
    .await?
    .unwrap_or(false))
}

/// Source users who cannot receive access, whatever the current snapshot says.
/// The target may still have the schema of an older build.
pub(crate) async fn attribution_only_ids(
    connection: &mut PgConnection,
    source_instance: &str,
) -> Result<BTreeSet<i64>> {
    if !schema::has_column(connection, "gitlab_account_imports", "restricted").await? {
        return Ok(BTreeSet::new());
    }
    let ids: Vec<i64> = sqlx::query_scalar(
        "SELECT i.source_user FROM gitlab_account_imports i JOIN accounts a USING(username)
         WHERE i.source_instance=$1 AND (a.blocked OR EXISTS(
            SELECT FROM gitlab_account_imports r WHERE r.username=a.username AND r.restricted))",
    )
    .bind(source_instance)
    .fetch_all(connection)
    .await?;
    Ok(ids.into_iter().collect())
}

/// The local account of a source user whose credentials are about to be imported.
/// A restriction from any source instance applies, as it does to memberships.
pub(crate) async fn credential_owner(
    connection: &mut PgConnection,
    source_instance: &str,
    source_user: i64,
) -> Result<Option<String>> {
    lock(connection).await?;
    let account: Option<String> = sqlx::query_scalar(
        "SELECT username FROM gitlab_account_imports
         WHERE source_instance=$1 AND source_user=$2 FOR SHARE",
    )
    .bind(source_instance)
    .bind(source_user)
    .fetch_optional(&mut *connection)
    .await?;
    if let Some(username) = &account {
        ensure!(
            !grants_forbidden(connection, username).await?,
            "source account {source_user} is restricted and cannot own credentials"
        );
    }
    Ok(account)
}

fn load(path: &Path) -> Result<BTreeMap<i64, ExportedAccount>> {
    let meta = fs::symlink_metadata(path)?;
    ensure!(meta.is_file(), "expected a regular account snapshot");
    let mut rows = BTreeMap::new();
    import_export::read_rows(path, |line, _| {
        let account: ExportedAccount = serde_json::from_slice(line)?;
        ensure!(
            account.id > 0 && !rows.contains_key(&account.id),
            "invalid or duplicate source account ID"
        );
        rows.insert(account.id, account);
        Ok(())
    })?;
    Ok(rows)
}

/// One personal namespace per provisioned account, including restricted authors.
/// On an empty target, the insert trigger allocates these in source user ID order.
/// A restricted author takes a slot but cannot own an imported personal project.
pub(crate) fn fresh_namespace_owners(path: &Path) -> Result<Vec<(i64, Option<String>)>> {
    let mut names = BTreeSet::new();
    load(path)?
        .into_values()
        .map(|row| {
            let active = row.active_human();
            let name = row.username.context("missing source username")?;
            ensure!(
                row.id < i64::MAX && access::valid_name(&name) && names.insert(name.clone()),
                "account needs an explicit mapping"
            );
            Ok((row.id, active.then_some(name)))
        })
        .collect()
}

/// Source IDs the accounts step must map before it can finish.
pub(crate) fn active_ids(path: &Path) -> Result<BTreeSet<i64>> {
    Ok(load(path)?
        .into_values()
        .filter(ExportedAccount::active_human)
        .map(|account| account.id)
        .collect())
}

pub(crate) fn active_human(state: Option<&str>, user_type: Option<i16>) -> bool {
    state == Some("active") && user_type.is_none_or(|value| value == 0)
}

pub async fn run(db: &PgPool, options: Options) -> Result<()> {
    import_export::validate_source_instance(&options.source_instance)?;
    let rows = load(&options.source)?;
    let mappings = options
        .existing
        .as_deref()
        .map(crate::import_members::mapping)
        .transpose()?
        .unwrap_or_default();
    ensure!(
        mappings.keys().all(|id| rows.contains_key(id)),
        "explicit mapping references an account absent from the snapshot"
    );
    let mut tx = db.begin().await?;
    lock(&mut tx).await?;
    let preserve = options.preserve_source_user_ids;
    if preserve {
        ensure!(
            !rows.contains_key(&i64::MAX),
            "source user ID exhausts the public ID sequence"
        );
        // Fence ordinary account creation through the transactional sequence restart.
        sqlx::query("LOCK TABLE accounts IN SHARE ROW EXCLUSIVE MODE")
            .execute(&mut *tx)
            .await?;
    }
    let mut output = Vec::new();
    let mut unnamed = Vec::new();
    let (mut created, mut associated, mut previous, mut restricted) = (0, 0, 0, 0);
    let (mut newly_blocked, mut kept_restricted) = (0, 0);
    for (id, account) in rows {
        let active = account.active_human();
        restricted += usize::from(!active);
        let prior: Option<(String, bool)> = sqlx::query_as(
            "SELECT username,restricted FROM gitlab_account_imports
             WHERE source_instance=$1 AND source_user=$2 FOR UPDATE",
        )
        .bind(&options.source_instance)
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?;
        let requested = mappings.get(&id);
        // Fresh accounts get their ID directly from INSERT ... OVERRIDING SYSTEM VALUE.
        let verify_mapping = preserve && (prior.is_some() || requested.is_some());
        let username = if let Some((prior, was_restricted)) = prior {
            ensure!(
                requested.is_none_or(|name| *name == prior),
                "cannot reassign source account {id}"
            );
            match (active, was_restricted) {
                (true, false) => {
                    account.require_matching_external(&mut tx, &prior).await?;
                    previous += 1;
                }
                // Giving access back is a decision for the target administrator, who may have
                // unblocked the account already.
                (true, true) => kept_restricted += 1,
                (false, false) => {
                    restrict(&mut tx, &options, id, &prior).await?;
                    newly_blocked += 1;
                }
                (false, true) => {}
            }
            prior
        } else {
            let name = requested.or(account.username.as_ref());
            // CE has system accounts whose names GitCrab does not accept. Most of them wrote nothing.
            if !active && requested.is_none() && !name.is_some_and(|name| access::valid_name(name))
            {
                ensure!(
                    !preserve,
                    "source account {id} needs an explicit username mapping to preserve its ID"
                );
                unnamed.push(id.to_string());
                continue;
            }
            let target = name.with_context(|| format!("source account {id} has no username"))?;
            ensure!(
                access::valid_name(target),
                "source account {id} requires an explicit local username mapping"
            );
            if !active {
                account
                    .attribute(&mut tx, target, requested.is_some(), preserve)
                    .await?;
            } else if requested.is_some() {
                account.require_matching_external(&mut tx, target).await?;
                associated += 1;
            } else {
                account.provision(&mut tx, target, preserve).await?;
                created += 1;
            }
            sqlx::query(
                "INSERT INTO gitlab_account_imports(source_instance,source_user,username,restricted)
                 VALUES ($1,$2,$3,$4)",
            )
            .bind(&options.source_instance)
            .bind(id)
            .bind(target)
            .bind(!active)
            .execute(&mut *tx)
            .await
            .with_context(|| format!("record mapping for source account {id}"))?;
            target.to_owned()
        };
        if verify_mapping {
            let actual: i64 = sqlx::query_scalar("SELECT api_id FROM accounts WHERE username=$1")
                .bind(&username)
                .fetch_one(&mut *tx)
                .await?;
            ensure!(
                actual == id,
                "source account {id} maps to a different public user ID"
            );
        }
        // The export contains only IDs and validated account names, including
        // mappings read back from an earlier import.
        ensure!(
            access::valid_name(&username),
            "invalid mapped username for account {id}"
        );
        writeln!(&mut output, "{id}\t{username}")?;
    }
    if preserve && !output.is_empty() {
        let highest: i64 = sqlx::query_scalar("SELECT max(api_id) FROM accounts")
            .fetch_one(&mut *tx)
            .await?;
        import_export::records::advance_identity_sequence(&mut tx, "accounts_api_id_seq", highest)
            .await?;
    }
    tx.commit().await?;
    std::io::stdout().lock().write_all(&output)?;
    eprintln!(
        "Accounts: {created} provisioned, {associated} associated, {previous} previously imported, \
         {restricted} restricted, {newly_blocked} newly blocked, {kept_restricted} kept restricted."
    );
    if !unnamed.is_empty() {
        eprintln!(
            "Restricted accounts without a usable name: {}. Map the authors among them with --existing.",
            unnamed.join(", ")
        );
    }
    Ok(())
}
