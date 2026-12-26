use anyhow::{Context, Result, ensure};
use ring::aead::{AES_256_GCM, Aad, LessSafeKey, Nonce, UnboundKey};
use sha2::{Digest, Sha256};
use sqlx::PgPool;
use std::{
    fs,
    io::{Read, Write},
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::Path,
};
use uuid::Uuid;

pub(crate) mod rotate;

pub const KEY_FILE: &str = ".forge-ci-variable-key";
pub struct Key(LessSafeKey);

pub enum Scope<'a> {
    Instance,
    Project(&'a str),
    Group(i64, &'a str),
    Pipeline(i64),
    PipelineImport { partition: i64, pipeline: i64 },
    ManualJob(i64),
    JobInputs(i64),
    JobDotenv(i64),
    Schedule(i64),
    ScheduleInputs(i64),
    ScheduleImport(i64),
    MergeRequestPipelineRequest(Uuid),
    Trigger(i64),
    ProjectWebhook(i64),
    ProjectWebhookSigning(i64),
    Integration(i64, i64),
    SystemWebhook(i64),
    SystemWebhookSigning(i64),
    SecureFile(i64),
    AccountTotp(i64),
    Conan,
    TerraformDownload,
}

impl Key {
    pub async fn load(root: &Path, db: &PgPool) -> Result<Self> {
        let path = root.join(KEY_FILE);
        let previous: Option<Vec<u8>> =
            sqlx::query_scalar("SELECT fingerprint FROM ci_variable_key_state WHERE singleton")
                .fetch_optional(db)
                .await?;
        if fs::symlink_metadata(&path).is_err_and(|err| err.kind() == std::io::ErrorKind::NotFound)
        {
            ensure!(
                previous.is_none(),
                "the CI variable encryption key is missing"
            );
            let mut file = tempfile::NamedTempFile::new_in(root)?;
            file.write_all(&rand::random::<[u8; 32]>())?;
            file.as_file().sync_all()?;
            file.persist_noclobber(&path)?;
            fs::File::open(root)?.sync_all()?;
        }
        let bytes = Self::read_bytes(&path)?;
        let fingerprint = Sha256::digest(bytes);
        if let Some(old) = previous {
            ensure!(
                old.as_slice() == fingerprint.as_slice(),
                "CI variable key does not match this database"
            );
        } else {
            let saved: Vec<u8> = sqlx::query_scalar(
                "INSERT INTO ci_variable_key_state(singleton,fingerprint) VALUES(true,$1)
                ON CONFLICT(singleton) DO UPDATE SET singleton=true RETURNING fingerprint",
            )
            .bind(fingerprint.as_slice())
            .fetch_one(db)
            .await?;
            ensure!(
                saved.as_slice() == fingerprint.as_slice(),
                "CI variable key does not match this database"
            );
        }
        Self::from_bytes(&bytes)
    }

    /// Verify existing encrypted imports without initializing a missing key or database binding.
    pub(crate) async fn verify_existing(root: &Path, db: &PgPool) -> Result<()> {
        Self::load_existing(root, db).await.map(|_| ())
    }

    pub(crate) async fn load_existing(root: &Path, db: &PgPool) -> Result<Self> {
        let bytes =
            Self::read_bytes(&root.join(KEY_FILE)).context("read existing CI variable key")?;
        let expected: Vec<u8> =
            sqlx::query_scalar("SELECT fingerprint FROM ci_variable_key_state WHERE singleton")
                .fetch_optional(db)
                .await?
                .context("missing CI variable key binding")?;
        ensure!(
            expected.as_slice() == Sha256::digest(bytes).as_slice(),
            "CI variable key does not match this database"
        );
        Self::from_bytes(&bytes)
    }

    fn read_bytes(path: &Path) -> Result<[u8; 32]> {
        let mut file = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.len() == 32 && meta.permissions().mode() & 0o077 == 0,
            "invalid CI variable encryption key or permissions"
        );
        let mut bytes = [0; 32];
        file.read_exact(&mut bytes)?;
        Ok(bytes)
    }

    fn from_bytes(bytes: &[u8; 32]) -> Result<Self> {
        let key = UnboundKey::new(&AES_256_GCM, bytes)
            .map_err(|_| anyhow::anyhow!("invalid CI variable key"))?;
        Ok(Self(LessSafeKey::new(key)))
    }
    fn aad(project: Uuid, key: &str, scope: Scope<'_>) -> Vec<u8> {
        match scope {
            Scope::Instance => [
                b"forge.ci.instance.variable.v1\0".as_slice(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::Project(environment) => [
                b"forge.ci.variable.v1\0".as_slice(),
                project.as_bytes(),
                key.as_bytes(),
                b"\0",
                environment.as_bytes(),
            ]
            .concat(),
            Scope::Group(id, environment) => [
                b"forge.ci.group.variable.v1\0".as_slice(),
                &id.to_be_bytes(),
                key.as_bytes(),
                b"\0",
                environment.as_bytes(),
            ]
            .concat(),
            Scope::Pipeline(id) => [
                b"forge.ci.pipeline.variable.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::PipelineImport {
                partition,
                pipeline,
            } => [
                b"forge.ci.pipeline.import.variables.v1\0".as_slice(),
                project.as_bytes(),
                &partition.to_be_bytes(),
                &pipeline.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::ManualJob(id) => [
                b"forge.ci.job.manual-variable.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::JobInputs(id) => [
                b"forge.ci.job.inputs.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::JobDotenv(id) => [
                b"forge.ci.job.dotenv.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::Schedule(id) => [
                b"forge.ci.schedule.variable.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::ScheduleInputs(id) => [
                b"forge.ci.schedule.inputs.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::ScheduleImport(id) => [
                b"forge.ci.schedule.import.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::Trigger(id) => [
                b"forge.ci.trigger.token.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::ProjectWebhook(id) => [
                b"forge.project.webhook.token.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::MergeRequestPipelineRequest(id) => [
                b"forge.ci.merge-request-pipeline-request.v1\0".as_slice(),
                project.as_bytes(),
                id.as_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::ProjectWebhookSigning(id) => [
                b"forge.project.webhook.signing.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::Integration(id, group) => [
                b"forge.integration.properties.v1\0".as_slice(),
                project.as_bytes(),
                &group.to_be_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::SystemWebhook(id) => [
                b"forge.system.webhook.token.v1\0".as_slice(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::SystemWebhookSigning(id) => [
                b"forge.system.webhook.signing.v1\0".as_slice(),
                &id.to_be_bytes(),
            ]
            .concat(),
            Scope::SecureFile(id) => [
                b"forge.ci.secure-file.v1\0".as_slice(),
                project.as_bytes(),
                &id.to_be_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::TerraformDownload => [
                b"forge.terraform.download.v1\0".as_slice(),
                project.as_bytes(),
                key.as_bytes(),
            ]
            .concat(),
            Scope::AccountTotp(id) => {
                [b"forge.account.totp.v1\0".as_slice(), &id.to_be_bytes()].concat()
            }
            Scope::Conan => [
                b"forge.package.conan.v1\0".as_slice(),
                project.as_bytes(),
                key.as_bytes(),
            ]
            .concat(),
        }
    }
    pub fn seal(&self, project: Uuid, key: &str, scope: Scope<'_>, value: &str) -> Result<Vec<u8>> {
        self.seal_bytes(project, key, scope, value.as_bytes())
    }
    pub fn seal_bytes(
        &self,
        project: Uuid,
        key: &str,
        scope: Scope<'_>,
        value: &[u8],
    ) -> Result<Vec<u8>> {
        let nonce: [u8; 12] = rand::random();
        let mut sealed = value.to_vec();
        self.0
            .seal_in_place_append_tag(
                Nonce::assume_unique_for_key(nonce),
                Aad::from(Self::aad(project, key, scope)),
                &mut sealed,
            )
            .map_err(|_| anyhow::anyhow!("could not encrypt CI variable"))?;
        Ok([nonce.as_slice(), &sealed].concat())
    }
    pub fn open(
        &self,
        project: Uuid,
        key: &str,
        scope: Scope<'_>,
        sealed: &[u8],
    ) -> Result<String> {
        Ok(String::from_utf8(
            self.open_bytes(project, key, scope, sealed)?,
        )?)
    }
    pub fn open_bytes(
        &self,
        project: Uuid,
        key: &str,
        scope: Scope<'_>,
        sealed: &[u8],
    ) -> Result<Vec<u8>> {
        let (nonce, body) = sealed
            .split_at_checked(12)
            .context("incomplete CI variable ciphertext")?;
        let mut buffer = body.to_owned();
        let length = self
            .0
            .open_in_place(
                Nonce::try_assume_unique_for_key(nonce)
                    .map_err(|_| anyhow::anyhow!("invalid nonce"))?,
                Aad::from(Self::aad(project, key, scope)),
                &mut buffer,
            )
            .map_err(|_| anyhow::anyhow!("invalid CI variable ciphertext"))?
            .len();
        buffer.truncate(length);
        Ok(buffer)
    }
}
