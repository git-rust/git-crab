"""Create the lightweight tag and publish only a byte-verified draft."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from archive import require
from release import REPO, api, gate, inventory, verify


def gh(*args):
    return subprocess.check_output(["gh", *args])


def existing(tag):
    pages = json.loads(
        gh("api", f"repos/{REPO}/releases?per_page=100", "--paginate", "--slurp")
    )
    matches = [item for page in pages for item in page if item["tag_name"] == tag]
    require(len(matches) <= 1, "Ambiguous release")
    return matches[0] if matches else None


def check_assets(release, files):
    remaining = files.copy()
    for asset in release["assets"]:
        name = asset["name"]
        require(
            name in remaining and asset["state"] == "uploaded",
            f"Unexpected draft asset {name}",
        )
        path = remaining.pop(name)
        with tempfile.TemporaryFile() as output:
            subprocess.run(
                [
                    "gh",
                    "api",
                    "-H",
                    "Accept: application/octet-stream",
                    f"repos/{REPO}/releases/assets/{asset['id']}",
                ],
                stdout=output,
                check=True,
            )
            output.seek(0)
            with path.open("rb") as local:
                while chunk := output.read(1024 * 1024):
                    require(
                        chunk == local.read(len(chunk)), f"Download mismatch {name}"
                    )
                require(not local.read(1), f"Truncated download {name}")
    return remaining


def publish():
    sha, version = os.environ["GITHUB_SHA"], os.environ["VERSION"]
    gate()
    folder = Path("assets")
    data = verify(folder, sha, version)
    require(str(data["run_id"]) == os.environ["GITHUB_RUN_ID"], "Foreign run")
    tag = f"v{version}"
    _, paths = inventory(folder, sha, version)
    names = {p.name for p in paths} | {
        "release.json",
        "SHA256SUMS",
        "files.jsonl",
        "docker.jsonl",
        "ghcr.jsonl",
    }
    files = {path.name: path for path in folder.iterdir()}
    require(names == files.keys(), "Unexpected release files")
    notes = (
        Path("CHANGELOG.md")
        .read_text()
        .split(f"## {version}\n")[1]
        .split("\n## ")[0]
        .strip()
    )
    notes += (
        f"\n\n[Verified build]({data['workflow']}) · [Quality]({data['quality']})\n\n"
    )
    for repo, image in data["images"].items():
        notes += f"- `{repo}@{image['index']}`\n"
    finish(tag, sha, notes, files)


def finish(tag, sha, notes, files):
    current = existing(tag)
    if current:
        require(
            current["prerelease"]
            and current["name"] == f"GitCrab {tag}"
            and current["body"].strip() == notes.strip(),
            "Conflicting release",
        )
        if not current["draft"]:
            # The previous PATCH may have succeeded before the runner lost its response.
            obj = api(f"git/ref/tags/{tag}")["object"]
            require(
                obj["type"] == "commit"
                and obj["sha"] == sha
                and not check_assets(current, files),
                "Published release mismatch",
            )
            print(current["html_url"])
            return
    refs = api(f"git/matching-refs/tags/{tag}")
    ref = f"refs/tags/{tag}"
    if not any(item["ref"] == ref for item in refs):
        gh("api", f"repos/{REPO}/git/refs", "-f", f"ref={ref}", "-f", f"sha={sha}")
    require(api(f"git/ref/tags/{tag}")["object"]["sha"] == sha, "Tag mismatch")
    if not current:
        gh(
            "release",
            "create",
            tag,
            "--verify-tag",
            "--target",
            sha,
            "--draft",
            "--prerelease",
            "--latest=false",
            "--title",
            f"GitCrab {tag}",
            "--notes",
            notes,
        )
        current = existing(tag)
    require(current and current["draft"], "Expected draft")
    remaining = check_assets(current, files)
    if remaining:
        gh("release", "upload", tag, *map(str, remaining.values()))
    draft = api(f"releases/{current['id']}")
    require(
        draft["draft"]
        and draft["prerelease"]
        and draft["tag_name"] == tag
        and draft["body"].strip() == notes.strip()
        and not check_assets(draft, files),
        "Incomplete draft",
    )
    gate()
    require(api(f"git/ref/tags/{tag}")["object"]["sha"] == sha, "Tag moved")
    published = json.loads(
        gh(
            "api",
            "--method",
            "PATCH",
            f"repos/{REPO}/releases/{draft['id']}",
            "-F",
            "draft=false",
            "-F",
            "prerelease=true",
            "-f",
            "make_latest=false",
        )
    )
    require(
        not published["draft"] and published["prerelease"],
        "Expected published prerelease",
    )
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            print(f"published_attempt={os.environ['GITHUB_RUN_ATTEMPT']}", file=stream)
    print(published["html_url"])


if __name__ == "__main__":
    publish()
