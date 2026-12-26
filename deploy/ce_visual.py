"""Measure the pinned CE browser contract, then repeat it without a running CE."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from PIL import Image

from ce_lab import VERSION, disposable, require, run
from ce_profiles import ROOT, candidate, environment

VISUAL = ROOT / "tests/visual"
sys.path.insert(0, str(VISUAL))
import compare
import fixture

VIEWPORTS = {"desktop": [1440, 900], "mobile": [390, 844]}
PAGES = ("project", "sign-in", "tree", "blob", "issues", "issue", "merge-requests",
         "merge-request", "branches", "tags", "commits", "readme", "profile")
FLOWS = {"browse-source": ["src", "main.rs"], "open-issue": [fixture.ISSUE],
         "open-merge-request": [fixture.MERGE_REQUEST], "stock-navigation": None}
OPTIONS = ("--suite", "frontend-contracts", "--stock-project", "--stock-shell", "--local-origin-only")
USER = "rollbackpeer"


def indexed(report, field, names):
    rows = {(row["viewport"], row[field]): row for row in report["results"]}
    require(len(rows) == len(report["results"]) and set(rows) == {
        (size, name) for size in VIEWPORTS for name in names})
    return rows


def stock_completed(row):
    # The fixture has a second branch with the same README. The project root and
    # main branch must match independently, even if both browsers got lost.
    project = f"/{USER}/{fixture.NAME}"
    tree = project + "/-/tree/main"
    return (row["result"] == "passed" and row.get("entry") == project
            and row.get("repository_destination") in (tree, tree + "?ref_type=heads")
            and row.get("destination") == "/users/sign_in" and row.get("session_status") == 401)


def click_targets(metadata):
    project = "/" + metadata["path"]
    for key in ("issue", "merge_request"):
        iid = metadata.get(key)
        require(type(iid) is int and iid > 0)
    blob = project + "/-/blob/main/src/main.rs"
    issues = project + "/-/issues"
    reviews = project + "/-/merge_requests"
    return {
        "browse-source": (project, (blob, blob + "?ref_type=heads")),
        "open-issue": (issues, (f"{issues}/{metadata['issue']}", f"{project}/-/work_items/{metadata['issue']}")),
        "open-merge-request": (reviews, (f"{reviews}/{metadata['merge_request']}",)),
    }


def click_completed(row, targets):
    entry, destinations = targets[row["flow"]]
    return (row["result"] == "passed" and row.get("entry") == entry and row.get("clicks") == FLOWS[row["flow"]]
            and row.get("destination") in destinations and row.get("deep_link_destination") == row["destination"])


def evidence(root, revision, digest):
    """Only emit fixed identifiers and measurements. Even error strings can contain credentials."""
    journeys = {}
    targets = {}
    for side, expected in (("ce", VERSION[0]), ("forge", revision)):
        doc = json.loads((root / side / "capture.json").read_bytes())
        flow = json.loads((root / side / "journeys.json").read_bytes())
        require(doc["revision"] == expected and doc["side"] == flow["side"] == side)
        require(doc["blocked_origins"] == flow["blocked_origins"] == [])
        require(doc["fixture"] == flow["fixture"] and doc["fixture"]["path"] == USER + "/" + fixture.NAME)
        require(doc["account"] == {"username": USER, "name": USER})
        require(doc["chromium"] and doc["chromium"] == flow["chromium"])
        require(doc["settings"]["viewports"] == VIEWPORTS and doc["settings"]["masked_regions"] == [])
        if side == "forge":
            require(doc["executable_sha256"] == digest)
        for (size, page), row in indexed(doc, "page", PAGES).items():
            if "image" in row:
                require(row["image"] == f"{size}-{page}.webp")
                with Image.open(root / side / row["image"]) as image:
                    require(list(image.size) == VIEWPORTS[size])
            else:
                require(row["result"] != "observed")
        journeys[side] = indexed(flow, "flow", FLOWS)
        targets[side] = click_targets(flow["fixture"])

    measured = compare.compare(root / "ce", root / "forge", root / "diff")
    pages = indexed(measured, "page", PAGES)
    for size, (width, height) in VIEWPORTS.items():
        for page in PAGES:
            row = pages[size, page]
            if "different_pixels" not in row:
                yield {"viewport": size, "page": page, "ce_rendered": row["reference_result"] == "observed",
                       "forge_rendered": row["candidate_result"] == "observed", "measured": False, "passed": False}
                continue
            require(row["dimensions_match"] and row["pixels"] == width * height)
            yield {"viewport": size, "page": page, "ce_rendered": row["reference_result"] == "observed"
                   and row["reference_status"] == 200, "forge_rendered": row["candidate_result"] == "observed"
                   and row["candidate_status"] == 200, "same_destination": row["matching_url"],
                   "different_pixels": row["different_pixels"], "pixels": row["pixels"],
                   "pixels_over_16": row["pixels_over_16"], "over_16_percent": row["over_16_percent"],
                   "passed": row["grade"] == "exact" and row["reference_status"] == row["candidate_status"] == 200}
        for name in FLOWS:
            ce, forge = (journeys[side][size, name] for side in ("ce", "forge"))
            if name == "stock-navigation":
                passed = [stock_completed(item) for item in (ce, forge)]
                same = all(passed) and ce["repository_destination"] == forge["repository_destination"]
            else:
                passed = [click_completed(ce, targets["ce"]), click_completed(forge, targets["forge"])]
                same = all(passed) and ce["destination"] == forge["destination"]
            yield {"viewport": size, "flow": name, "ce_passed": passed[0], "forge_passed": passed[1],
                   "same_navigation": same, "passed": all(passed) and same}


def browser(script, args, env, config=None):
    process = subprocess.run([sys.executable, "-B", VISUAL / script, *args], env=env, timeout=1600,
                             input=json.dumps(config).encode() if config else None, capture_output=True)
    # A nonzero exit can still have a complete manifest of actual gaps. Inspect it on both sides.
    return process.returncode == 0


@contextmanager
def fixture_environment(env):
    # fixture.py invokes Git via the process environment.
    saved = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(env)
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def reference(root, env, private, cid):
    require(re.fullmatch(r"[a-f0-9]{64}", cid))
    require(re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", private["FORGE_TEST_CE_URL"]))
    require(private["QA_PEER_USERNAME"] == USER)
    # As in the reverse lab, disable external browser integrations on the fresh instance.
    run("docker", "exec", "-i", cid, "gitlab-rails", "runner", "-", timeout=240, data=b"""
abort if Project.exists?
ApplicationSetting.current.update!(gravatar_enabled: false, snowplow_enabled: false,
                                   gitlab_product_usage_data_enabled: false)
abort if Gitlab::Tracking::EventEligibilityChecker.send_frontend_events?
peer = User.find_by_username!('rollbackpeer')
abort if peer.admin?
peer.update!(name: peer.username)
""")
    config = {"base": private["FORGE_TEST_CE_URL"], "username": USER, "no_redirects": True,
              "password": private["QA_PEER_PASSWORD"], "token": private["QA_PEER_TOKEN"]}
    print("Seeding isolated CE project", flush=True)
    repo = root / "seed"
    repo.mkdir()
    with fixture_environment(env):
        fixture.prepare(repo)
        metadata = fixture.seed(repo, config)
    manifest = root / "fixture.json"
    manifest.write_text(json.dumps({"ce": metadata}))
    common = ["--config", "/dev/stdin", "--side", "ce", "--fixture", manifest]
    print("Capturing CE desktop and mobile", flush=True)
    capture = browser("capture.py", [*common, *OPTIONS, "--require-pass", "--revision", VERSION[0],
                                    "--output", root / "ce"], env, config)
    require(json.loads((root / "ce/capture.json").read_bytes())["blocked_origins"] == [])
    print("Checking CE navigation", flush=True)
    flows = browser("journeys.py", [*common, "--local-origin-only", "--stock-shell", "--require-pass",
                                   "--output", root / "ce/journeys.json"], env, config)
    return capture and flows


def exercise():
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(len(sys.argv) == 1 and re.fullmatch(r"[a-f0-9]{40}", revision))
    require(revision == os.environ.get("GITHUB_SHA") and os.environ.get("GITHUB_REF") == "refs/heads/main")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
    require(Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT)
    require(not run("git", "status", "--porcelain").strip())
    binary, _ = candidate(False)
    with binary.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        require(not root.is_relative_to(ROOT))
        with disposable(peer=True, with_container=True) as (private, cid):
            env = environment(private, "forge") | {
                "TMPDIR": work, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "FORGE_GRAVATAR_ENABLED": "false", "FORGE_SENDMAIL": "/bin/false", "PYTHONDONTWRITEBYTECODE": "1"}
            ce_ok = reference(root, env, private, cid)
        # Keep the second server independent of CE, including its network and volumes.
        print("Capturing standalone GitCrab desktop and mobile", flush=True)
        forge_ok = browser("candidate.py", [*OPTIONS, "--with-journeys", "--binary", binary, "--revision", revision,
                                            "--fixture", root / "fixture.json", "--output", root / "forge"], env)
        print("Checking paired pages and journeys", flush=True)
        rows = list(evidence(root, revision, digest))
        for row in rows:
            print(json.dumps(row), flush=True)
        gaps = sum(not row["passed"] for row in rows)
        print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": digest,
                          "ce_completed": ce_ok, "forge_completed": forge_ok, "paired_views": len(VIEWPORTS) * len(PAGES),
                          "paired_journeys": len(VIEWPORTS) * len(FLOWS), "gaps": gaps}), flush=True)
        require(len(rows) == len(VIEWPORTS) * (len(PAGES) + len(FLOWS)) and ce_ok and forge_ok and not gaps)


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("CE browser comparison failed. Review reported gaps and check for incomplete evidence or cleanup.")
