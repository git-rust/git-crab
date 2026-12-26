"""Build and independently verify release metadata for one Actions run."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import archive
import registry

REPO = "git-rust/git-crab"
RUNS = f"https://github.com/{REPO}/actions/runs"


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"]))


def check_quality(run, sha):
    archive.require(
        run["head_sha"] == sha
        and run["event"] == "push"
        and run["head_branch"] == "main"
        and run["conclusion"] == "success",
        "Need successful Quality push on this main SHA",
    )


def check_tag(obj, sha):
    archive.require(
        obj is None or (obj["type"] == "commit" and obj["sha"] == sha),
        "Conflicting Git tag",
    )


def check_inputs(sha, expected, version):
    archive.require(re.fullmatch("[0-9a-f]{40}", sha) and expected == sha, "Commit mismatch")
    archive.require(
        version == archive.version()
        and re.fullmatch(r"\d+\.\d+\.\d+-alpha\.\d+", version),
        "Expected the alpha version from Cargo.toml",
    )


def gate():
    env = os.environ
    sha, version = env["GITHUB_SHA"], env["VERSION"]
    check_inputs(sha, env["EXPECTED_SHA"], version)
    archive.require(
        env["GITHUB_REPOSITORY"] == REPO
        and env["GITHUB_REF"] == "refs/heads/main"
        and env["GITHUB_EVENT_NAME"] == "workflow_dispatch",
        "Manual main releases only",
    )
    run = api(f"actions/runs/{env['GITHUB_RUN_ID']}")
    archive.require(
        run["head_sha"] == sha
        and run["head_branch"] == "main"
        and run["event"] == "workflow_dispatch"
        and run["path"] == ".github/workflows/dockerhub.yml"
        and run["repository"]["full_name"] == REPO,
        "Unexpected workflow run",
    )
    archive.require(
        api("commits/main")["sha"]
        == sha
        == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "main or checkout changed",
    )
    quality = api(
        f"actions/workflows/quality.yml/runs?event=push&branch=main&head_sha={sha}"
    )
    latest = quality["workflow_runs"][0]
    check_quality(latest, sha)
    refs = api(f"git/matching-refs/tags/v{version}")
    for ref in refs:
        if ref["ref"] == f"refs/tags/v{version}":
            check_tag(ref["object"], sha)
    return latest["id"]


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(folder, sha, version):
    check_inputs(sha, sha, version)
    platforms = {}
    files = []
    for arch in archive.ARCHES:
        base = f"gitcrab-v{version}-linux-{arch}"
        package = folder / f"{base}.tar.gz"
        files.append(package)
        meta = archive.validate(package, version, arch, sha)
        platforms[arch] = {
            "archive": package.name,
            "sha256": checksum(package),
            "config": meta["config"],
        }
        for kind in ("archive", "image"):
            path = folder / f"{base}.{kind}.spdx.json"
            files.append(path)
            sbom = json.loads(path.read_bytes())
            packages = {p["name"]: p.get("versionInfo") for p in sbom["packages"]}
            required = {"axum", "vue", "@gitlab/ui"}
            if kind == "image":
                required.update({"git", "postgresql-client-17"})
            archive.require(
                sbom["spdxVersion"].startswith("SPDX-2.")
                and required <= packages.keys()
                and packages.get("forge-server") == version,
                f"Incomplete SBOM {path}",
            )
    archive.require(
        len({p["config"] for p in platforms.values()}) == len(archive.ARCHES), "Duplicate image"
    )
    return platforms, files


def tested_images(sha, version, configs):
    for arch, config in configs.items():
        ref = f"gitcrab-ci:{sha}-{arch}"
        image = json.loads(
            subprocess.check_output(["docker", "image", "inspect", ref])
        )[0]
        labels = image["Config"]["Labels"]
        archive.require(
            image["Id"] == config
            and image["Architecture"] == arch
            and image["Os"] == "linux"
            and labels["org.opencontainers.image.revision"] == sha
            and labels["org.opencontainers.image.version"] == version,
            f"Wrong image {ref}",
        )


def manifest(folder, sha, version, run_id, quality_id, publish=False):
    platforms, files = inventory(folder, sha, version)
    configs = {arch: entry["config"] for arch, entry in platforms.items()}
    if publish:
        tested_images(sha, version, configs)
        for repo in registry.REGISTRIES:
            registry.promote(repo, sha, version, configs)

    # Authenticate only for promotion. Public manifests must match the tested IDs.
    with tempfile.TemporaryDirectory() as public:
        original = os.environ.get("DOCKER_CONFIG")
        os.environ["DOCKER_CONFIG"] = public
        try:
            images = {
                repo: registry.verify(repo, sha, version, configs)
                for repo in registry.REGISTRIES
            }
        finally:
            if original is None:
                del os.environ["DOCKER_CONFIG"]
            else:
                os.environ["DOCKER_CONFIG"] = original
    data = {
        "version": version,
        "commit": sha,
        "repository": REPO,
        "run_id": run_id,
        "workflow": f"{RUNS}/{run_id}",
        "quality": f"{RUNS}/{quality_id}",
        "platforms": platforms,
        "images": images,
    }
    path = folder / "release.json"
    if publish:
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    else:
        archive.require(json.loads(path.read_bytes()) == data, "Release metadata mismatch")
    sums = "".join(f"{checksum(f)}  {f.name}\n" for f in sorted([*files, path]))
    if publish:
        (folder / "SHA256SUMS").write_text(sums)
    else:
        archive.require((folder / "SHA256SUMS").read_text() == sums, "Checksum mismatch")
    return data


def verify(folder, sha, version):
    data = json.loads((folder / "release.json").read_bytes())
    run_id = int(data["run_id"])
    quality_id = int(data["quality"].split("/")[-1])
    archive.require(run_id > 0 and quality_id > 0, "Invalid run identifier")
    return manifest(folder, sha, version, run_id, quality_id)


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "gate":
        gate()
    elif command == "verify":
        verify(Path(sys.argv[2]), *sys.argv[3:])
    elif command == "publish":
        quality = gate()
        manifest(
            Path("assets"),
            os.environ["GITHUB_SHA"],
            os.environ["VERSION"],
            int(os.environ["GITHUB_RUN_ID"]),
            quality,
            publish=True,
        )
    else:
        raise SystemExit("Expected gate, publish or verify")
