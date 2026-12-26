"""Measure the pinned CE browser contract, then repeat it without a running CE."""
from contextlib import contextmanager
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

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


def render_check(result, status):
    # Manifest strings and exception messages may include private browser data.
    if result == "observed":
        return "observed" if status == 200 else "http-error"
    if result in ("http-error", "content-mismatch", "login-redirect", "incomplete-render",
                  "no-browser-document", "stock-shell-mismatch", "stock-project-mismatch"):
        return result
    return "unknown-render"


def stock_check(row):
    # The fixture has a second branch with the same README. The project root and
    # main branch must match independently, even if both browsers got lost.
    project = f"/{USER}/{fixture.NAME}"
    tree = project + "/-/tree/main"
    if row.get("entry") != project:
        return False, "unexpected-entry"
    if row.get("destination") != "/users/sign_in" or row.get("session_status") != 401:
        return False, "sign-out-mismatch"
    if row.get("repository_destination") == tree:
        return True, "tree"
    if row.get("repository_destination") == tree + "?ref_type=heads":
        return True, "tree-explicit-heads"
    return False, "unexpected-repository"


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


def issue_drawer(row, canonical):
    # Build the pinned UI's payload from the fixture and independent REST read.
    # Never treat the contents of the browser's show parameter as an expected ID.
    issue_id = row.get("issue_api_id")
    if type(issue_id) is not int or issue_id <= 0:
        return False
    project, iid = canonical.rsplit("/-/work_items/", 1)
    values = {"iid": iid, "full_path": project.removeprefix("/"), "id": issue_id}
    show = base64.b64encode(json.dumps(values, separators=(",", ":")).encode()).decode()
    query = urlencode({"sort": "created_date", "state": "opened", "first_page_size": 20, "show": show})
    return row.get("destination") == f"{project}/-/work_items?{query}"


def journey_check(row, targets):
    if row["result"] != "passed":
        if row["result"] in ("http-error", "deep-link-http-error", "missing-link-or-content",
                             "no-browser-document", "session-active-after-sign-out"):
            return False, row["result"]
        return False, "unknown-journey"
    if row["flow"] == "stock-navigation":
        return stock_check(row)
    entry, destinations = targets[row["flow"]]
    if row.get("entry") != entry:
        return False, "unexpected-entry"
    if row.get("clicks") != FLOWS[row["flow"]]:
        return False, "unexpected-clicks"
    check = "passed"
    if row.get("destination") not in destinations:
        if row["flow"] != "open-issue" or not issue_drawer(row, destinations[1]):
            return False, "unexpected-destination"
        check = "issue-drawer"
    if row.get("deep_link_destination") != row["destination"]:
        return False, "deep-link-mismatch"
    return True, check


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
            ce = render_check(row["reference_result"], row["reference_status"])
            forge = render_check(row["candidate_result"], row["candidate_status"])
            view = {"viewport": size, "page": page, "ce_rendered": ce == "observed",
                    "forge_rendered": forge == "observed", "ce_check": ce, "forge_check": forge}
            if "different_pixels" not in row:
                yield view | {"measured": False, "passed": False}
                continue
            require(row["dimensions_match"] and row["pixels"] == width * height)
            yield view | {"same_destination": row["matching_url"], "different_pixels": row["different_pixels"],
                          "pixels": row["pixels"], "pixels_over_16": row["pixels_over_16"],
                          "over_16_percent": row["over_16_percent"],
                          "passed": row["grade"] == "exact" and ce == forge == "observed"}
        for name in FLOWS:
            ce, forge = (journeys[side][size, name] for side in ("ce", "forge"))
            ce_ok, ce_check = journey_check(ce, targets["ce"])
            forge_ok, forge_check = journey_check(forge, targets["forge"])
            key = "repository_destination" if name == "stock-navigation" else "destination"
            same = ce_ok and forge_ok and ce[key] == forge[key]
            journey = {"viewport": size, "flow": name, "ce_passed": ce_ok, "forge_passed": forge_ok,
                       "ce_check": ce_check, "forge_check": forge_check, "same_navigation": same, "passed": same}
            if ce_check == forge_check == "issue-drawer":
                journey["same_issue_id"] = ce["issue_api_id"] == forge["issue_api_id"]
            yield journey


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
