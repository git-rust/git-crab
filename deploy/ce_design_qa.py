"""Private paired #213 check. Accept no caller-provided endpoints or credentials."""
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/compat"))
from run import PIN, git, server, smoke

SPEC = "./qa/specs/features/browser_ui/2_plan/design_management/add_design_content_spec.rb"
EXAMPLE = SPEC + "[1:1:1]"
FILE = "qa/qa/fixtures/designs/testfile.png"
BROWSER_IMAGE = "banana_sample.gif"
BINARY = ROOT / "target/debug/forge-server"

# Line numbers in SPEC at PIN. Both nested factories run on the same line.
FAILURE_STEPS = {
    "7": "image-fixture", "11": "issue-setup", "13": "group-or-project-setup", "18": "sign-in",
    "22": "visit-issue", "24": "load-work-item", "25": "upload", "26": "open-design",
    "27": "add-annotation", "29": "check-annotation",
}
HOOK_STEPS = {"83": "user-setup", "112": "request-check", "113": "page-check",
              "158": "user-reset", "163": "browser-reset"}
MULTIPLE = "RSpec::Core::MultipleExceptionError"
FAILURE_KINDS = {
    MULTIPLE: "multiple-errors",
    "QA::Support::PageErrorChecker::PageError": "page-error",
    "QA::Runtime::Browser::NotRespondingError": "browser-response",
    "QA::Runtime::User::InvalidTokenError": "authentication",
    "QA::Page::Base::ElementNotFound": "missing-element",
    "Net::ReadTimeout": "network-timeout",
    "Errno::ENOENT": "missing-file",
    "Errno::EACCES": "access-denied",
    "Selenium::WebDriver::Error::NoSuchDriverError": "browser-driver",
    "Selenium::WebDriver::Error::SessionNotCreatedError": "browser-session",
    "Selenium::WebDriver::Error::WebDriverError": "browser-driver",
    "Selenium::WebDriver::Error::JavascriptError": "browser-script",
    "Selenium::WebDriver::Error::ElementClickInterceptedError": "browser-click",
    "QA::Resource::Errors::ResourceFabricationFailedError": "resource-creation",
    "QA::Resource::Errors::ResourceNotFoundError": "resource-not-found",
    "QA::Runtime::User::InvalidCredentialsError": "authentication",
    "QA::Runtime::User::ExpiredPasswordError": "authentication",
    "QA::Page::Base::NoRequiredElementsError": "page-elements",
    "Capybara::ElementNotFound": "missing-element",
    "Capybara::ExpectationNotMet": "expectation",
    "RSpec::Expectations::ExpectationNotMetError": "expectation",
    "Selenium::WebDriver::Error::TimeoutError": "browser-timeout",
}


def require(condition):
    if not condition:
        raise ValueError("Missing or inconsistent design evidence")


def environment(root):
    # No inherited QA credentials, RSpec selectors, preload hooks or external endpoints.
    return {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root),
            "LANG": "C.UTF-8", "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_LAZY_FETCH": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "NO_PROXY": "127.0.0.1,localhost", "SE_OFFLINE": "true", "SE_AVOID_STATS": "true"}


def prepare(bundle):
    source = bundle / "source"
    env = environment(bundle)

    def upstream(*args):
        return subprocess.run(["git", "-C", source, *args], env=env, capture_output=True,
                              check=True, timeout=90).stdout

    revision = upstream("rev-parse", "HEAD").decode().strip()
    require(revision == PIN)
    ids = json.loads((ROOT / "tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json").read_bytes())["qa"]
    require([key for key in ids if key.startswith(SPEC + "[")] == [EXAMPLE])
    require(BROWSER_IMAGE.encode() in upstream("show", PIN + ":qa/" + SPEC.removeprefix("./")))
    image = upstream("show", PIN + ":" + FILE)
    require(len(image) == 36978 and image.startswith(b"\x89PNG\r\n\x1a\n"))
    documents = subprocess.run(["node", ROOT / "deploy/ce_design_documents.cjs", bundle],
                               env=env, capture_output=True, timeout=120, check=True).stdout
    return json.loads(documents), image, revision


def loopback_port(base):
    url = urlsplit(base)
    require(url.port and base == f"http://127.0.0.1:{url.port}")
    return url.port


def request(base, token, path, body=None, content_type="application/json", created=False):
    # Never follow a redirect with the private token.
    client = HTTPConnection("127.0.0.1", loopback_port(base), timeout=60)
    try:
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        client.request("GET" if body is None else "POST", path, body,
                       {"PRIVATE-TOKEN": token, "Content-Type": content_type})
        response = client.getresponse()
        require(response.status == (201 if created else 200))
        data = json.loads(response.read())
        if path == "/api/graphql":
            require(not data.get("errors"))
            return data["data"]
        return data
    finally:
        client.close()


def multipart(query, project, issue, image):
    boundary = "Design" + secrets.token_hex(16)
    parts = []

    def part(name, content, extra=""):
        parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'.encode(),
                      content, b"\r\n"])

    variables = {"projectPath": project["path_with_namespace"], "iid": str(issue["iid"]), "files": [None]}
    part("operations", json.dumps({"query": query, "variables": variables}).encode())
    part("map", b'{"0":["variables.files.0"]}')
    part("0", image, '; filename="testfile.png"\r\nContent-Type: image/png')
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def designs(base, token, query, issue):
    variables = {"id": f"gid://gitlab/WorkItem/{issue['id']}"}
    result = request(base, token, "/api/graphql", {"query": query, "variables": variables})
    return result["workItem"]["features"]["designs"]["designCollection"]["designs"]["nodes"]


def single(rows, filename):
    require(isinstance(rows, list) and len(rows) == 1)
    item = rows[0]
    require(item["filename"] == filename and isinstance(item["id"], str) and item["id"])
    return item


def replay(base, token, documents, image):
    name = "design-" + secrets.token_hex(8)
    project = request(base, token, "/api/v4/projects", {
        "name": name, "path": name, "visibility": "private", "initialize_with_readme": True,
    }, created=True)
    require(project["visibility"] == "private" and project["path"] == name and type(project["id"]) is int)
    issue = request(base, token, f"/api/v4/projects/{project['id']}/issues",
                    {"title": "Synthetic design review"}, created=True)
    require(designs(base, token, documents["list"], issue) == [])
    body, kind = multipart(documents["upload"], project, issue, image)
    result = request(base, token, "/api/graphql", body, kind)["designManagementUpload"]
    require(result["errors"] == [] and result["skippedDesigns"] == [])
    uploaded = single(result["designs"], Path(FILE).name)
    for delay in (0, 1):
        if delay:
            time.sleep(delay)
        current = single(designs(base, token, documents["list"], issue), Path(FILE).name)
        require(current["id"] == uploaded["id"])
    return project["id"]


def failure_categories(exception, primary):
    # RSpec 3.13 formats backtraces relative to the QA working directory.
    # Keep only the innermost pinned spec or hook. Never inspect the message.
    details = exception if isinstance(exception, dict) else {}
    source = "stock"
    multiple = details.get("class") == MULTIPLE
    if primary:
        try:
            first = json.loads(primary)
        except ValueError:
            first = None
        if (isinstance(first, dict) and first.get("id") == EXAMPLE
                and isinstance(first.get("class"), str) and isinstance(first.get("backtrace"), list)
                and first.get("multiple") is multiple and type(first.get("has_frames")) is bool
                and (multiple or first["class"] == details.get("class"))):
            details = first
            source = "primary" if multiple else "single"
    kind = details.get("class")
    frames = details.get("backtrace")
    step = "unknown"
    location = "other" if frames or details.get("has_frames") is True else "empty"
    if isinstance(frames, list):
        for frame in frames:
            if isinstance(frame, str) and frame.startswith(SPEC + ":"):
                location = "spec"
                step = FAILURE_STEPS.get(frame.split(":", 2)[1], "unknown")
                break
            if isinstance(frame, str) and frame.startswith("./qa/specs/spec_helper.rb:"):
                location = "hook"
                step = HOOK_STEPS.get(frame.split(":", 2)[1], "unknown")
                break
    return {"failure_step": step, "failure_frame": location, "failure_source": source,
            "failure_kind": FAILURE_KINDS.get(kind, "unknown") if isinstance(kind, str) else "unknown"}


def verify_example(raw, console, code, primary=b""):
    report = json.loads(raw)
    example, = report["examples"]
    status = example["status"]
    require(example["id"] == EXAMPLE and status in ("passed", "failed", "pending"))
    counts = {"example_count": 1, "failure_count": int(status == "failed"),
              "pending_count": int(status == "pending"), "errors_outside_of_examples_count": 0}
    summary = report["summary"]
    require(all(type(summary[k]) is int and summary[k] == value for k, value in counts.items()))
    require(code == counts["failure_count"])
    log = re.sub(r"\x1b\[[0-9;]*m", "", console.decode(errors="replace"))
    started = re.findall(r"Starting test: ([^\r\n]+)", log)
    require(started == [example["full_description"]] or (not started and status == "pending"))
    categories = failure_categories(example.get("exception"), primary) if status == "failed" else {}
    return {"status": status, "started": len(started), "rspec_sha256": hashlib.sha256(raw).hexdigest(),
            **counts, **categories}


def browser(bundle, root, base, user, password, token):
    loopback_port(base)
    # QA writes per-run artifacts in its checkout. Keep each side in its own local clone.
    checkout = root / "source"
    env = environment(root)
    subprocess.run(["git", "clone", "--shared", "--no-checkout", bundle / "source", checkout],
                   capture_output=True, check=True, env=env, timeout=120)
    subprocess.run(["git", "-C", checkout, "checkout", "--detach", PIN],
                   capture_output=True, check=True, env=env, timeout=300)
    # The pinned example creates a public subgroup and project. Only the
    # synthetic browser sandbox on this disposable instance needs that visibility.
    name = "design-qa-" + secrets.token_hex(8)
    group = request(base, token, "/api/v4/groups", {"name": name, "path": name, "visibility": "public"},
                    created=True)
    require(group["visibility"] == "public" and group["path"] == name)
    qa = checkout / "qa"
    env.update(GIT_CONFIG_GLOBAL=str(root / ".gitconfig"), GIT_ALLOW_PROTOCOL="file:http",
               GITLAB_USERNAME=user, GITLAB_PASSWORD=password, GITLAB_QA_ACCESS_TOKEN=token,
               GITLAB_SANDBOX_NAME=name, QA_NO_ADMIN_ENV="true",
               QA_CREATE_UNIQUE_TEST_USERS="false", WEBDRIVER_HEADLESS="true",
               BUNDLE_GEMFILE=str(qa / "Gemfile"), BUNDLE_FROZEN="true", BUNDLE_PATH=str(bundle / "gems"))
    evidence = root / "rspec.json"
    primary = root / "primary.json"
    command = ["bundle", "exec", "ruby", "bin/qa", "Test::Instance::All", base, "--", "--seed", "20261",
               "--format", "progress", "--format", "json", "--out", evidence,
               "--require", ROOT / "deploy/ce_design_failures.rb",
               "--format", "GitCrabDesignFailures", "--out", primary, EXAMPLE]
    with subprocess.Popen(command, cwd=qa, env=env, start_new_session=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        try:
            console, _ = proc.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    return group, verify_example(evidence.read_bytes(), console, proc.returncode,
                                 primary.read_bytes() if primary.exists() else b"")


def annotated(base, token, query, group):
    # Only the fresh browser group's own issue can satisfy this check.
    project, = request(base, token, f"/api/v4/groups/{group['id']}/projects?include_subgroups=true")
    sandbox, subgroup, name = project["path_with_namespace"].split("/")
    require(sandbox == group["path"] and re.fullmatch(r"design-management-[0-9a-f]{8}", subgroup)
            and name and project["visibility"] == "public")
    issue, = request(base, token, f"/api/v4/projects/{project['id']}/issues")
    item = single(designs(base, token, query, issue), BROWSER_IMAGE)
    require(type(item["notesCount"]) is int and item["notesCount"] > 0)


@contextmanager
def candidate(root):
    env = environment(root)
    env.update(FORGE_SENDMAIL="/bin/false", FORGE_GRAVATAR_ENABLED="false")
    require(Path(smoke.BINARY) == BINARY)
    with server(root, env, None) as (base, user, token):
        password = secrets.token_hex(32) + "Qa!"
        subprocess.run([BINARY, "set-password", user], input=(password + "\n").encode(),
                       env=env, capture_output=True, check=True, timeout=60)
        yield base, token, user, password, token


def measure(side, bundle, documents, image, target):
    base, owner_token, user, password, token = target
    loopback_port(base)
    row = {"side": side, "expected_uploads": 2, "qa": {"status": "missing"}, "annotated": False}
    projects = set()
    for _ in range(row["expected_uploads"]):
        try:
            projects.add(replay(base, owner_token, documents, image))
        except (HTTPException, OSError, AttributeError, KeyError, TypeError, ValueError):
            # Attempt both projects and the independent QA example even after API divergence.
            continue
    row["verified_uploads"] = len(projects)
    try:
        with tempfile.TemporaryDirectory(prefix="design-browser-") as work:
            group, row["qa"] = browser(bundle, Path(work), base, user, password, token)
            if row["qa"]["status"] == "passed":
                annotated(base, token, documents["list"], group)
                row["annotated"] = True
    except (HTTPException, OSError, AttributeError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        # Never include private output, browser artifacts or credentials.
        row["failed_stage"] = "qa" if row["qa"]["status"] == "missing" else "annotation-readback"
    print(json.dumps(row), flush=True)
    return (len(projects) == row["expected_uploads"] and row["qa"]["status"] == "passed"
            and row["annotated"] and "failed_stage" not in row)


def trusted_revision():
    revision = git(ROOT, "rev-parse", "HEAD")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_REF") == "refs/heads/main" and revision == os.environ.get("GITHUB_SHA")
            and not git(ROOT, "status", "--porcelain", "--untracked-files=no"))
    return revision


def exercise():
    from ce_lab import disposable
    os.chdir(ROOT)
    os.umask(0o077)
    revision = trusted_revision()
    bundle = Path(os.environ["RUNNER_TEMP"]) / "paired-design"
    documents, image, ce_revision = prepare(bundle)
    with BINARY.open("rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    require(re.fullmatch("[a-f0-9]{40}", revision) and re.fullmatch("[a-f0-9]{40}", ce_revision))
    with tempfile.TemporaryDirectory(prefix="design-forge-") as work, candidate(Path(work)) as target:
        forge = measure("forge", bundle, documents, image, target)
    with disposable(peer=True) as private:
        target = (private["FORGE_TEST_CE_URL"], private["QA_TOKEN"], private["QA_PEER_USERNAME"],
                  private["QA_PEER_PASSWORD"], private["QA_PEER_TOKEN"])
        ce = measure("ce", bundle, documents, image, target)
    with BINARY.open("rb") as binary:
        require(hashlib.file_digest(binary, "sha256").hexdigest() == digest)
    require(forge and ce and trusted_revision() == revision)


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated design QA failed. Missing evidence or unverified cleanup blocks completion.")
