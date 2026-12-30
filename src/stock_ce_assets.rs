//! Verified stock GitLab CE browser assets for standalone pages.
mod delivery;
mod page_adaptations;
mod user_select;

use std::{
    collections::BTreeMap, fs::File, io::Read as _, os::unix::fs::OpenOptionsExt as _, path::Path,
};

use anyhow::{Context as _, Result, ensure};
use axum::{Router, body::Bytes, http::HeaderMap, routing::get};
use rustix::fs::{Mode, OFlags, openat};
use serde::Deserialize;
use sha2::{Digest as _, Sha256};

const MANIFEST: &str = "provenance/asset-sha256.json";
const PACKAGE: &[u8] = include_bytes!("stock_ce_assets/ce-19.6.2.json");
const INSTALL: &str = "Prepare the full CE 19.6.2 package with --repository --project and account (docs/ce-assets.md)";
const MANIFEST_SHA256: &str = "ab3ebc26fed014032cfb3ffd545833bf6fd71b2a79888ae568958e62d62dc219";
const PROFILE_MANIFEST_SHA256: &str =
    "fc6e352cf51cfdab92e7c66464e464c1ab95bc405a4abc28eb1d3373bbdf23ed";
const REPOSITORY_SHA256: &str = "f37b7d581f9ba538b2de1d4660432b187e8227962a08f1aec51e18176ef3ba5f";
const PROJECT_SHA256: &str = "37e36f93c7202e629d497f94b4e5ae101d6a7fd38f75d82c63a37f01269ad9de";
const COMPLETE_SHA256: &str = "263920bca27d938f44e89f66037baebdcd37c14a4ef1fd2a5c44349937f2faaa";
const NATIVE_PAGES_SHA256: &str =
    "2774a49a6f0345298c994984de186158c1c62004bc42ff8f18d4887b6681175e";
const NATIVE_DETAIL_SHA256: &str =
    "65d2ca90079e09141678867eba557f528245df655217a989f3712f963934d2f3";
const NATIVE_TABS_SHA256: &str = "0880088d5d0907c7a403374070bf94a8b59eeca6998c4ccfffd0939f61150093";
const NATIVE_ACCOUNT_SHA256: &str =
    "db36d7c4b4d50d2d7ae99e9451748c323acb31a5514ff8e699e7069313c93e82";
const NATIVE_TABS_PIPELINE_SHA256: &str =
    "588f416f952884b35ccfc7280a9dcc08e02ecf1807eba64989085766ff2ec4e7";
const NATIVE_ACCOUNT_PIPELINE_SHA256: &str =
    "73ebb0044aadddf893aaaf5397077576798a50fd6ff46ceecedf0fe8b53ab25c";
const NATIVE_TABS_JOB_SHA256: &str =
    "d6495870c8394b3088e836dfd8fdf95122adb94e5aae5979b165f3677d817ae9";
const NATIVE_ACCOUNT_JOB_SHA256: &str =
    "01557f6965e5f6ef1df874fe3469dd1eadbe664772ca5d832189c1b21642be6b";
const NATIVE_TABS_TESTS_SHA256: &str =
    "7893a550cf7039142c08d6a691fd7682cd7aa93b7b51cadb74ac931ebea38d04";
const NATIVE_ACCOUNT_TESTS_SHA256: &str =
    "9780e5b828f46a6496ea2c87518b56f5ced590de24bb9bdfde3ee8c410936ce2";
const NATIVE_TABS_ARTIFACTS_SHA256: &str =
    "0bd81fc613c8474f8265fb5ea0d5bb8cb756d61eef638e3cfee4a3329996b882";
const NATIVE_ACCOUNT_ARTIFACTS_SHA256: &str =
    "b77f8510dd77c6f6cf47ec963fadb021d2a033b6125e335cad479fc5f05a816a";
const NATIVE_TABS_ENVIRONMENTS_SHA256: &str =
    "3410cb8e60b6c4a92aea3c57ddf1d3d34e4c748e9760e3bf4ddd31afad01e875";
const NATIVE_ACCOUNT_ENVIRONMENTS_SHA256: &str =
    "ac98c176b10085861406e578e570f311f5ff4d38e2b66cc95ca389127cfe02de";
const NATIVE_TABS_GIT_PAGES_SHA256: &str =
    "78ee47fa38a80f1c8a0762fbaa8ef00e5b96ea6c7d3d3f3fd30cf17078066bc0";
const NATIVE_ACCOUNT_GIT_PAGES_SHA256: &str =
    "8e6a96c3869bce8a2b6c722f2f768de080d781bbf809e9183e8679256f49d5c2";
const NATIVE_ACCOUNT_MFA_SHA256: &str =
    "bd0e02cb9ed3e0321c69d9947be8e5122bf930ec8d1d82830f02bb09b2c1a991";
const NATIVE_ACCOUNT_WEBHOOKS_SHA256: &str =
    "0f5cde2baee84adb1e8655bc96c64e79691636b75011887cedd08dbcc377e9de";
const NATIVE_TABS_TRACKERS_SHA256: &str =
    "43652186b0c71bc60994272fa85230610d3758ad9119e45765e78682c95b764a";
const NATIVE_ACCOUNT_TRACKERS_SHA256: &str =
    "0477f81d3b0a6e9cdcf9299d7bec99e0aed18827d12cdbdd379a511bdd0d5c51";
const TRACKERS_CATALOG_SHA256: &str =
    "994434177982bca0a49d679069520ae0977ece3ac919b47d0ec637e0245d56b3";
const NATIVE_TABS_NAVIGATION_SHA256: &str =
    "28ac26460ebda006f3e98713a8f7f21ec469f81c1ff20a765517ad229ddc7b5f";
const NATIVE_ACCOUNT_NAVIGATION_SHA256: &str =
    "89f0c3cb8a7733e73b5867545fbd2f4a3a522c192c328d23b8b49a60db4597e4";
const CACHE_CONTROL: &str = "public, max-age=31536000, immutable";

pub(crate) struct Assets {
    assets: Vec<Asset>,
    pub(crate) repository_pages: bool,
    pub(crate) project_overview: bool,
}

struct Asset {
    path: String,
    mime: &'static str,
    body: Bytes,
    etag: String,
}

#[derive(Deserialize)]
struct ManifestEntry {
    sha256: String,
    bytes: usize,
}

#[derive(Deserialize)]
struct Package {
    asset_manifest_sha256: String,
    release_license_files: BTreeMap<String, ManifestEntry>,
    page_entries: BTreeMap<String, Vec<String>>,
}

fn verified_file(root: &File, path: &str, entry: &ManifestEntry) -> Result<Vec<u8>> {
    let body = read(root, path, entry.bytes)?;
    ensure!(
        body.len() == entry.bytes && format!("{:x}", Sha256::digest(&body)) == entry.sha256,
        "Stock CE asset digest or size mismatch: {path}"
    );
    Ok(body)
}

fn verify_package(
    root: &File,
    digest: &str,
    manifest: &BTreeMap<String, ManifestEntry>,
) -> Result<()> {
    // Only the embedded catalog supplies filenames and size limits.
    let package: Package = serde_json::from_slice(PACKAGE)?;
    // Both releases share the page entries and license files. The earlier
    // archive has its own pinned provenance and omits the lazy filter assets.
    let previous = digest == NATIVE_ACCOUNT_TRACKERS_SHA256;
    ensure!(
        previous || digest == package.asset_manifest_sha256,
        "Incomplete or incompatible CE asset manifest: {digest}"
    );
    let provenance = read(root, "provenance/provenance.json", PACKAGE.len())?;
    ensure!(
        if previous {
            format!("{:x}", Sha256::digest(&provenance)) == TRACKERS_CATALOG_SHA256
        } else {
            provenance == PACKAGE
        },
        "CE package version, page entries or provenance mismatch"
    );
    for (name, urls) in package.page_entries {
        ensure!(
            !urls.is_empty() && urls.iter().all(|url| manifest.contains_key(url)),
            "Missing CE page entry: {name}"
        );
    }
    for (path, entry) in package.release_license_files {
        verified_file(root, &path, &entry)?;
    }
    Ok(())
}

const ARCHIVE: &[u8] = include_bytes!("../web/ce.zip");

// Keep the original Rspack dependency order, including shared chunks. Only emit
// each script once when Rails would have included multiple entry points.
pub(crate) fn scripts(entries: &[&str]) -> String {
    scripts_excluding(entries, "")
}

pub(crate) fn scripts_excluding(entries: &[&str], base: &str) -> String {
    #[derive(Deserialize)]
    struct Entry {
        assets: Vec<String>,
    }
    #[derive(Deserialize)]
    struct Manifest {
        entrypoints: BTreeMap<String, Entry>,
    }
    static MANIFEST: std::sync::LazyLock<Manifest> = std::sync::LazyLock::new(|| {
        let mut archive =
            zip::ZipArchive::new(std::io::Cursor::new(ARCHIVE)).expect("CE distribution");
        serde_json::from_reader(
            archive
                .by_name("provenance/rspack.json")
                .expect("Rspack manifest"),
        )
        .expect("CE entry points")
    });
    let mut seen = std::collections::HashSet::new();
    entries
        .iter()
        .flat_map(|name| &MANIFEST.entrypoints[*name].assets)
        .map(|file| page_adaptations::filename(user_select::filename(file)))
        .filter(|file| seen.insert(*file) && !base.contains(*file))
        .map(|file| format!(r#"<script defer src="/assets/webpack/{file}"></script>"#))
        .collect()
}

impl Assets {
    pub(crate) fn bundled(external: Option<Self>) -> Result<Self> {
        let mut archive = zip::ZipArchive::new(std::io::Cursor::new(ARCHIVE))?;
        let mut assets = external.map(|loaded| loaded.assets).unwrap_or_default();
        let existing = assets.len();
        for index in 0..archive.len() {
            let mut file = archive.by_index(index)?;
            if !file.name()?.starts_with("assets/") {
                continue;
            }
            let path = format!("/{}", file.name()?);
            if assets[..existing]
                .binary_search_by_key(&path.as_str(), |asset| asset.path.as_str())
                .is_ok()
            {
                continue;
            }
            let mime =
                asset_type(&path).with_context(|| format!("Unsupported CE asset path {path}"))?;
            let mut body = Vec::with_capacity(file.size() as usize);
            file.read_to_end(&mut body)?;
            assets.push(Asset {
                path,
                mime,
                etag: format!("\"{:x}\"", Sha256::digest(&body)),
                body: body.into(),
            });
        }
        user_select::install(&mut assets)?;
        page_adaptations::install(&mut assets)?;
        assets.sort_unstable_by(|a, b| a.path.cmp(&b.path));
        Ok(Self {
            assets,
            repository_pages: true,
            project_overview: true,
        })
    }

    pub(crate) fn contains(&self, path: &str) -> bool {
        self.assets
            .binary_search_by(|asset| asset.path.as_str().cmp(path))
            .is_ok()
    }

    pub(crate) fn load(directory: &Path, require_complete: bool) -> Result<Self> {
        let root = File::options()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(directory)
            .with_context(|| format!("Open stock CE asset directory {}. Check FORGE_STOCK_ASSETS_DIR and read permissions", directory.display()))?;
        let load = || -> Result<Self> {
            let raw = read(&root, MANIFEST, 128 * 1024)?;
            let digest = format!("{:x}", Sha256::digest(&raw));
            let project_and_repository = matches!(
                digest.as_str(),
                COMPLETE_SHA256
                    | NATIVE_PAGES_SHA256
                    | NATIVE_DETAIL_SHA256
                    | NATIVE_TABS_SHA256
                    | NATIVE_ACCOUNT_SHA256
                    | NATIVE_TABS_PIPELINE_SHA256
                    | NATIVE_ACCOUNT_PIPELINE_SHA256
                    | NATIVE_TABS_JOB_SHA256
                    | NATIVE_ACCOUNT_JOB_SHA256
                    | NATIVE_TABS_TESTS_SHA256
                    | NATIVE_ACCOUNT_TESTS_SHA256
                    | NATIVE_TABS_ARTIFACTS_SHA256
                    | NATIVE_ACCOUNT_ARTIFACTS_SHA256
                    | NATIVE_TABS_ENVIRONMENTS_SHA256
                    | NATIVE_ACCOUNT_ENVIRONMENTS_SHA256
                    | NATIVE_TABS_GIT_PAGES_SHA256
                    | NATIVE_ACCOUNT_GIT_PAGES_SHA256
                    | NATIVE_ACCOUNT_MFA_SHA256
                    | NATIVE_ACCOUNT_WEBHOOKS_SHA256
                    | NATIVE_TABS_TRACKERS_SHA256
                    | NATIVE_ACCOUNT_TRACKERS_SHA256
                    | NATIVE_TABS_NAVIGATION_SHA256
                    | NATIVE_ACCOUNT_NAVIGATION_SHA256
            );
            ensure!(
                project_and_repository
                    || matches!(
                        digest.as_str(),
                        MANIFEST_SHA256
                            | PROFILE_MANIFEST_SHA256
                            | REPOSITORY_SHA256
                            | PROJECT_SHA256
                    ),
                "Invalid {MANIFEST}: expected a GitLab FOSS CE 19.6.2 asset manifest"
            );
            let manifest: BTreeMap<String, ManifestEntry> = serde_json::from_slice(&raw)?;
            if require_complete {
                verify_package(&root, &digest, &manifest).context(INSTALL)?;
            }
            let assets = manifest
                .into_iter()
                .map(|(path, entry)| {
                    let mime = asset_type(&path)
                        .with_context(|| format!("Unsupported stock CE asset path {path}"))?;
                    let body = verified_file(&root, &path[1..], &entry)?;
                    Ok(Asset {
                        path,
                        mime,
                        body: body.into(),
                        etag: format!("\"{}\"", entry.sha256),
                    })
                })
                .collect::<Result<Vec<_>>>()?;
            Ok(Self {
                assets,
                repository_pages: project_and_repository || digest == REPOSITORY_SHA256,
                project_overview: project_and_repository || digest == PROJECT_SHA256,
            })
        };
        load().with_context(|| format!("Load stock CE assets from {}", directory.display()))
    }

    pub(crate) fn locale(&self, name: &str) -> Option<&str> {
        let directory = format!("/assets/locale/{name}/");
        self.assets
            .iter()
            .map(|asset| asset.path.as_str())
            .find(|path| path.starts_with(&directory))
    }

    pub(crate) fn routes(&self) -> Router<crate::App> {
        let mut router = Router::new();
        for asset in &self.assets {
            let body = asset.body.clone();
            let tag = axum::http::HeaderValue::from_str(&asset.etag).expect("SHA-256 ETag");
            let mime = asset.mime;
            let cache = std::sync::Arc::new(delivery::Cache::default());
            router = router.route(
                &asset.path,
                get(move |headers: HeaderMap| {
                    let body = body.clone();
                    let tag = tag.clone();
                    let cache = cache.clone();
                    async move { cache.serve(&headers, body, mime, tag) }
                }),
            );
        }
        router
    }
}

fn asset_type(path: &str) -> Option<&'static str> {
    let relative = path.strip_prefix("/assets/")?;
    if !relative.split('/').all(|part| {
        part.as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
            && part
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'))
    }) {
        return None;
    }
    if let Some((directory, tail)) = relative.split_once('/') {
        if directory == "locale" {
            let (_, filename) = tail.split_once('/')?;
            let digest = filename.strip_prefix("app-")?.strip_suffix(".js")?;
            return (digest.len() == 64 && digest.bytes().all(|b| b.is_ascii_hexdigit()))
                .then_some("text/javascript; charset=utf-8");
        }
        if !matches!(
            directory,
            "file_icons"
                | "gitlab-mono"
                | "gitlab-sans"
                | "highlight"
                | "page_bundles"
                | "webpack"
                | "lazy_bundles"
                | "illustrations"
                | "sprite_icons"
                | "blooms"
        ) {
            return None;
        }
    } else {
        let (stem, _) = relative.rsplit_once('.')?;
        let (_, fingerprint) = stem.rsplit_once('-')?;
        if fingerprint.len() != 64 || !fingerprint.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
    }
    match relative.rsplit_once('.')?.1 {
        "css" => Some("text/css; charset=utf-8"),
        "js" => Some("text/javascript; charset=utf-8"),
        "png" => Some("image/png"),
        "svg" => Some("image/svg+xml"),
        "json" if relative == "webpack/ci.bc95747b.json" => Some("application/json"),
        "woff2" => Some("font/woff2"),
        "ttf" if relative.starts_with("webpack/") => Some("font/ttf"),
        _ => None,
    }
}

fn read(root: &File, path: &str, limit: usize) -> Result<Vec<u8>> {
    let read = || -> Result<Vec<u8>> {
        let components = path.split('/');
        let mut parts = components.peekable();
        let mut current = root.try_clone()?;
        let flags = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
        while let Some(part) = parts.next() {
            let kind = if parts.peek().is_some() {
                OFlags::DIRECTORY
            } else {
                OFlags::empty()
            };
            current = openat(&current, part, flags | kind, Mode::empty())?.into();
        }
        let info = current.metadata()?;
        ensure!(info.is_file(), "Expected a regular file");
        ensure!(info.len() <= limit as u64, "File exceeds expected size");
        let mut bytes = Vec::new();
        current.take(limit as u64 + 1).read_to_end(&mut bytes)?;
        ensure!(bytes.len() <= limit, "File exceeds expected size");
        Ok(bytes)
    };
    read().with_context(|| format!("Read {path}"))
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use super::*;

    #[test]
    fn embedded_assets_include_dashboard_and_login_dependencies() -> Result<()> {
        let assets = Assets::bundled(None)?;
        let tags = scripts(&[
            "main",
            "super_sidebar",
            "pages.sessions",
            "pages.sessions.new",
            "pages.dashboard.projects",
            "pages.dashboard.activity",
            "pages.dashboard.home",
            "pages.dashboard.todos.index",
            "pages.dashboard.work_items",
            "pages.projects.releases.index",
            "pages.projects.releases.show",
            "pages.projects.releases.new",
            "pages.projects.releases.edit",
            "pages.projects.forks.new",
            "pages.projects.boards",
            "pages.groups.boards",
            "pages.registrations.new",
            "pages.passwords.new",
            "pages.profiles.passkeys.new",
            "pages.dashboard.groups.index",
            "pages.explore.projects",
            "pages.explore.groups",
        ]);
        let mut seen = std::collections::HashSet::new();
        for tag in tags.split("src=\"").skip(1) {
            let path = tag.split('"').next().unwrap();
            assert!(assets.contains(path), "missing {path}");
            assert!(seen.insert(path), "duplicate {path}");
        }
        assert!(seen.len() >= 9);
        assert!(assets.contains("/assets/webpack/47513.d0d1e11d.chunk.js"));
        assert!(assets.contains("/assets/webpack/gfm_markdown_table.9c722fdb.chunk.js"));
        assert!(assets.locale("ru").is_some());
        Ok(())
    }

    #[test]
    fn full_package_requires_catalog_notices_and_each_page_chunk() -> Result<()> {
        let package: Package = serde_json::from_slice(PACKAGE)?;
        assert_eq!(
            package.asset_manifest_sha256,
            NATIVE_ACCOUNT_NAVIGATION_SHA256
        );
        assert!(
            package
                .page_entries
                .contains_key("pages.projects.blob.show")
        );
        assert!(
            package
                .page_entries
                .contains_key("pages.user_settings.profiles.show")
        );
        let dir = tempfile::tempdir()?;
        let root = File::open(dir.path())?;
        let manifest = BTreeMap::new();
        let error = |digest, entries: &BTreeMap<_, _>| {
            format!("{:#}", verify_package(&root, digest, entries).unwrap_err())
        };
        assert!(error(PROFILE_MANIFEST_SHA256, &manifest).contains("Incomplete"));
        let file = dir.path().join("provenance/provenance.json");
        fs::create_dir(dir.path().join("provenance"))?;
        fs::write(&file, "{}")?;
        assert!(error(NATIVE_ACCOUNT_NAVIGATION_SHA256, &manifest).contains("provenance mismatch"));
        fs::write(&file, PACKAGE)?;
        assert!(error(NATIVE_ACCOUNT_TRACKERS_SHA256, &manifest).contains("provenance mismatch"));
        assert!(
            error(NATIVE_ACCOUNT_NAVIGATION_SHA256, &manifest).contains("Missing CE page entry")
        );
        let previous = std::str::from_utf8(PACKAGE)?.replace(
            NATIVE_ACCOUNT_NAVIGATION_SHA256,
            NATIVE_ACCOUNT_TRACKERS_SHA256,
        );
        fs::write(&file, previous)?;
        assert!(error(NATIVE_ACCOUNT_TRACKERS_SHA256, &manifest).contains("Missing CE page entry"));
        assert!(error(NATIVE_ACCOUNT_NAVIGATION_SHA256, &manifest).contains("provenance mismatch"));
        fs::write(&file, PACKAGE)?;
        let entries = package
            .page_entries
            .into_values()
            .flatten()
            .map(|path| {
                (
                    path,
                    ManifestEntry {
                        bytes: 1,
                        sha256: String::new(),
                    },
                )
            })
            .collect();
        assert!(error(NATIVE_ACCOUNT_NAVIGATION_SHA256, &entries).contains("licenses/"));
        Ok(())
    }

    #[test]
    fn strict_loader_rejects_an_authentic_partial_package_before_reading_chunks() -> Result<()> {
        let dir = tempfile::tempdir()?;
        fs::create_dir(dir.path().join("provenance"))?;
        fs::write(
            dir.path().join(MANIFEST),
            include_bytes!("../scripts/ce-19.6.2-blob-assets.json"),
        )?;
        let Err(error) = Assets::load(dir.path(), true) else {
            panic!("accepted Blob-only package");
        };
        assert!(format!("{error:#}").contains("Incomplete or incompatible"));
        Ok(())
    }

    #[test]
    fn accepts_manifest_assets_and_reserves_forge_paths() {
        assert_eq!(
            asset_type("/assets/gitlab-sans/Font.woff2"),
            Some("font/woff2")
        );
        let fingerprint = "a".repeat(64);
        assert_eq!(
            asset_type(&format!("/assets/locale/ru/app-{fingerprint}.js")),
            Some("text/javascript; charset=utf-8")
        );
        for path in [
            "/assets/webpack/../app.js",
            "/assets/webpack//tree.js",
            "/assets/webpack/%2e%2e/app.js",
            "/assets/webpack/{name}.js",
            "/assets/app.js",
            "/assets/gitlab-ui/blob.js",
            "/assets/webpack/page.html",
            "/assets/locale/ru/app.js",
            "/assets/locale/ru/other/app.js",
        ] {
            assert_eq!(asset_type(path), None, "{path}");
        }
    }

    #[test]
    fn asset_loader_rejects_symlinks_and_oversize_files() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let directory = temp.path();
        fs::create_dir(directory.join("assets"))?;
        fs::write(directory.join("assets/file.js"), b"ok")?;
        symlink("file.js", directory.join("assets/link.js"))?;
        symlink("assets", directory.join("linked-assets"))?;
        let root = File::open(directory)?;
        assert_eq!(read(&root, "assets/file.js", 2)?, b"ok");
        assert!(read(&root, "assets/file.js", 1).is_err());
        assert!(read(&root, "assets/link.js", 2).is_err());
        assert!(read(&root, "linked-assets/file.js", 2).is_err());
        assert!(read(&root, "assets", 4096).is_err());
        Ok(())
    }
}
