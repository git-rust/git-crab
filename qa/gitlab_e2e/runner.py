"""One isolated attempt of an original GitLab QA scenario."""

import json
import math
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import time


if __package__:
    from .refresh_catalog import PIN
else:
    from refresh_catalog import PIN


DIAGNOSTIC_CLASSES = frozenset("""
RuntimeError StandardError ArgumentError KeyError TypeError NameError NoMethodError IndexError
FrozenError IOError EOFError Errno::ENOENT Errno::EACCES JSON::ParserError Timeout::Error
Capybara::ExpectationNotMet Capybara::Ambiguous Capybara::ModalNotFound Capybara::WindowError
Selenium::WebDriver::Error::WebDriverError Selenium::WebDriver::Error::TimeoutError
Selenium::WebDriver::Error::StaleElementReferenceError Selenium::WebDriver::Error::ElementClickInterceptedError
Selenium::WebDriver::Error::ElementNotInteractableError Selenium::WebDriver::Error::InvalidArgumentError
QA::Page::Base::NoRequiredElementsError QA::Page::Validator::ValidationError
QA::Page::Validatable::PageValidationError
QA::Runtime::Browser::NotRespondingError QA::Runtime::User::InvalidTokenError
QA::Runtime::User::InvalidCredentialsError QA::Runtime::Feature::SetFeatureError
QA::Runtime::Feature::UnknownFeatureFlagError QA::Support::PageErrorChecker::PageError
QA::Support::Run::CommandError QA::Support::Run::CommandTimeoutError QA::Service::Shellout::CommandError
QA::Resource::Errors::ResourceNotFoundError QA::Resource::Errors::ResourceFabricationFailedError
QA::Resource::Errors::ResourceUpdateFailedError QA::Resource::Errors::ResourceQueryError
QA::Resource::Errors::ResourceNotDeletedError QA::Resource::Errors::ResourceURLMissingError
QA::Resource::Errors::InternalServerError QA::Resource::Base::NoValueError
""".split())
EXAMPLE_TIMEOUT = 300
ID = re.compile(r"\./qa/specs/features/(api|browser_ui)/[a-zA-Z0-9_/-]+_spec\.rb\[\d+(?::\d+)*\]")
REASONS = {
    "passed": {""}, "pending": {"upstream_pending"}, "skipped": {"upstream_skip"},
    "failed": {
        "assertion", "exception", "application_settings_422", "feature_flag_404", "feature_flag_rejected",
        "missing_notification",
        "element_not_found", "browser_session", "network_error", "wait_exceeded",
        "http_400", "http_401", "http_403", "http_404", "http_409", "http_422", "http_429",
        "http_500", "http_502", "http_503", "http_504",
    },
}
SETUP_REASONS = (REASONS["failed"] - {"exception"}) | {"authentication_failed"}
STARTUP_MARKER = re.compile(rb"\(([\w:]+)\)|^[ \t]*([\w:]+):[ \t\r]*$", re.MULTILINE)
STARTUP_ERRORS = {
    b"Bundler::GemNotFound": ("dependencies", "bundle_unavailable"),
    b"Bundler::LockfileError": ("dependencies", "bundle_unavailable"),
    b"Gem::LoadError": ("dependencies", "bundle_unavailable"),
    b"OptionParser::InvalidOption": ("scenario", "invalid_arguments"),
    b"OptionParser::MissingArgument": ("scenario", "invalid_arguments"),
    b"QA::Runtime::User::InvalidCredentialsError": ("setup", "authentication_failed"),
    b"QA::Runtime::User::ExpiredPasswordError": ("setup", "authentication_failed"),
    b"RestClient::Unauthorized": ("setup", "authentication_failed"),
    b"Errno::ECONNREFUSED": ("setup", "unavailable_service"),
    b"Errno::EHOSTUNREACH": ("setup", "unavailable_service"),
    b"Selenium::WebDriver::Error::SessionNotCreatedError": ("browser", "setup_failed"),
}
UNSET = {
    "CI_PROJECT_NAME", "CI_JOB_NAME", "QA_RUN_TYPE",
    "SPEC_OPTS", "RSPEC_OPTS", "QA_RSPEC_DRY_RUN", "QA_RSPEC_RETRIED", "QA_RUNTIME_SCENARIO_ATTRIBUTES",
    "QA_RETRY_FAILED_SPECS", "QA_RUN_IN_PARALLEL", "TEST_ENV_NUMBER", "RUBYOPT",
}


def run(root: Path, url: str, env: dict, cases: list[dict], *, seed: int, timeout: int,
        problems: list[str] | None = None) -> list[dict]:
    ids = [case["id"] for case in cases]
    scenarios = {case["scenario"] for case in cases}
    if (len(scenarios) != 1 or len(ids) != len(set(ids)) or not all(ID.fullmatch(key) for key in ids)
            or not re.fullmatch(r"Test(?:::[A-Za-z0-9_]+)+", cases[0]["scenario"])):
        raise ValueError("expected unique RSpec IDs from a single QA scenario")
    root = root.resolve()
    qa = root / "source/qa"
    ruby = root / "ruby/bin"
    child = {k: v for k, v in env.items() if k not in UNSET}
    child.update(BUNDLE_FROZEN="true", BUNDLE_GEMFILE=str(qa / "Gemfile"), BUNDLE_PATH=str(root / "gems"),
                 PATH=os.pathsep.join((str(ruby), child.get("PATH", os.defpath))), NO_KNAPSACK="true")
    rows = {key: dict(id=key, status="not_run", started=False, duration=0.0,
                      stage="rspec", reason="missing_result") for key in ids}
    command = [ruby / "ruby", ruby / "bundle", "exec", "ruby", "bin/qa", cases[0]["scenario"], url, "--"]
    ordinary = all(case.get("profile") == "ordinary" for case in cases)
    deadline = time.monotonic() + timeout
    pending = rows
    while pending:
        can_resume = _invoke(root, command, child, pending, seed, deadline, ordinary, problems)
        if not ordinary or not can_resume or problems or time.monotonic() >= deadline:
            break
        pending = {key: row for key, row in pending.items()
                   if not row["started"] and row["status"] == "not_run" and row["reason"] == "missing_result"}
    return list(rows.values())


def _invoke(root, command, child, rows, seed, deadline, ordinary, problems):
    try:
        with tempfile.TemporaryDirectory(dir=root) as work:
            events = Path(work) / "events.jsonl"
            args = [*command, *rows, "--seed", str(seed), "--require", Path(__file__).with_name("events.rb").resolve(),
                    "--format", "GitCrabEvents", "--out", events]
            with events.open("w+b") as trace, subprocess.Popen(
                    args, cwd=root / "source/qa", env=child, start_new_session=True,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                try:
                    code, issue = _wait(process, deadline, trace if ordinary else None)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        # Reap a child that exited between the deadline and killpg.
                        process.wait()
                    if not isinstance(error, subprocess.TimeoutExpired):
                        raise
                    code, issue = None, None
            stream = events.read_bytes() if events.exists() else b""
            if not stream and code is not None:
                fallback = ("scenario", "setup_failed") if code else ("collect", "invalid_result")
                _problem(rows, "setup_error", *(issue or fallback))
            else:
                details = {}
                can_resume = _reconcile(rows, stream, seed, code, problems=problems, details=details)
                if details:
                    _log_exceptions(root / "source", details)
                return can_resume
    except OSError:
        _problem(rows, "setup_error", "runner", "runner_failed")
    except (ValueError, KeyError, TypeError, OverflowError):
        _problem(rows, "setup_error", "collect", "invalid_result")
    return False


def _pinned_files(source):
    try:
        tree = subprocess.check_output(
            ["git", "-C", source, "ls-tree", "-r", "--name-only", PIN, "--", "qa/qa"],
            env={"PATH": os.defpath, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1"},
            stderr=subprocess.DEVNULL, text=True, timeout=10)
        return set(tree.splitlines())
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return set()


def _valid_line(file, line):
    try:
        if file.resolve(strict=True) != file or not file.is_file():
            return False
        with file.open("rb") as handle:
            return line <= sum(1 for _ in handle)
    except (OSError, RuntimeError):
        return False


def _log_exceptions(source, details):
    files = _pinned_files(source)
    for key, (name, path, line) in details.items():
        name = name if isinstance(name, str) and name in DIAGNOSTIC_CLASSES else "unknown"
        location = ""
        if (type(line) is int and line > 0 and isinstance(path, str) and path in files
                and re.fullmatch(r"qa/qa/[A-Za-z0-9_/-]+\.rb", path) and _valid_line(source / path, line)):
            location = f" {path}:{line}"
        if name != "unknown" or location:
            print(f"QA exception {key} {name}{location}", file=sys.stderr)


def _wait(process, deadline, trace):
    started = time.monotonic()
    issue = None
    tail = partial = b""
    readers = [process.stdout]
    limit = deadline
    while True:
        if trace is not None:
            # The formatter flushes one JSON line per event. A read may split that line.
            *lines, partial = (partial + trace.read()).split(b"\n")
            for line in lines:
                match json.loads(line):
                    case ["start", _, _]:
                        limit = min(deadline, time.monotonic() + EXAMPLE_TIMEOUT)
                    case ["finish", *_]:
                        limit = deadline
        remaining = limit - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, max(0, limit - started))
        if not readers and process.poll() is not None:
            return process.returncode, issue
        if not select.select(readers, [], [], min(0.5, remaining) if trace is not None else remaining)[0]:
            continue
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            if trace is None:
                return process.wait(timeout=max(0, deadline - time.monotonic())), issue
            readers.clear()
            continue
        if not issue:
            # Match exception classes across reads without retaining the QA log.
            data = tail + chunk
            for marker in STARTUP_MARKER.finditer(data):
                issue = STARTUP_ERRORS.get(marker[1] or marker[2])
                if issue:
                    break
            tail = data[-128:]


def _problem(rows, status, stage, reason):
    for row in rows.values():
        row.update(status=status, stage=stage, reason=reason)


def _reconcile(rows, stream, seed, code, *, problems=None, details=None):
    # A kill may cut the last write short. Only consume entire flushed events.
    if code is None and not stream.endswith(b"\n"):
        stream = stream[:stream.rfind(b"\n") + 1]
    if not stream:
        _problem(rows, "timeout", "runner", "timeout")
        return False
    events = (json.loads(line) for line in stream.splitlines())
    header = next(events, None)
    if (not isinstance(header, list) or len(header) != 4 or header[0] != "suite"
            or header[1] != seed or header[3] is not False):
        raise ValueError("missing suite, wrong seed or dry run")
    count = header[2]
    if type(count) is not int or not 0 <= count <= len(rows):
        raise ValueError("unexpected selection")
    active = {}
    finished = set()
    failures = 0
    summary = None
    hook_detail = None
    setup_reason = "setup_failed"
    for event in events:
        if summary is not None or not isinstance(event, list) or len(event) < 2:
            raise ValueError("invalid event sequence")
        if event[0] == "summary":
            _, total, failed, errors, *extra = event
            if any(type(n) is not int or n < 0 for n in (total, failed, errors)):
                raise ValueError("invalid summary")
            if extra and total:
                match extra:
                    case [[("after_suite" | "after_context") as hook, str() as reason]] if (
                        errors == 1 and reason in REASONS["failed"]
                    ):
                        hook_detail = hook, reason
                    case _:
                        raise ValueError("invalid RSpec hook diagnostic")
            elif extra:
                if (len(extra) != 1 or extra[0] not in SETUP_REASONS or total or failed or not errors
                        or finished or active):
                    raise ValueError("invalid suite setup failure")
                setup_reason = extra[0]
            summary = total, failed, errors
            continue
        key = event[1]
        row = rows[key]
        if key in finished:
            raise ValueError("unexpected repeat")
        if event[0] in ("start", "excluded"):
            _, _, timestamp = event
            if key in active or not math.isfinite(timestamp):
                raise ValueError("invalid start")
            row["started"] = event[0] == "start"
            active[key] = timestamp
        elif event[0] == "finish":
            _, _, status, duration, reason, *extra = event
            if extra:
                if (reason != "exception" or len(extra) != 1
                        or not isinstance(extra[0], list) or len(extra[0]) != 3):
                    raise ValueError("invalid exception detail")
                if details is not None:
                    details[key] = extra[0]
            if (key not in active or reason not in REASONS[status] or type(duration) not in (int, float)
                    or not 0 <= duration <= 86400 or (not row["started"] and status not in ("failed", "skipped"))):
                raise ValueError("invalid result")
            del active[key]
            finished.add(key)
            failures += status == "failed"
            stage = "example"
            if reason == "browser_session":
                status, stage = "setup_error", "browser"
            elif status == "failed" and not row["started"]:
                status, stage = "setup_error", "setup"
                if reason == "exception":
                    reason = "setup_failed"
            row.update(status=status, stage=stage, duration=float(duration), reason=reason)
        else:
            raise ValueError("unknown event")

    complete = not active and len(finished) == count > 0
    outside_errors = summary is not None and summary[2] > 0
    if hook_detail:
        if not complete or summary[:2] != (count, failures):
            raise ValueError("unconfirmed RSpec hook diagnostic")
        print("rspec_outside_examples", *hook_detail, file=sys.stderr)
    if complete and isinstance(problems, list) and (code is None or outside_errors):
        if summary and summary[:2] != (count, failures):
            raise ValueError("conflicting RSpec counts")
        if outside_errors:
            problems.append("rspec_outside_examples")
        if code is None:
            problems.append("teardown_timeout")
        return False

    if code is None:
        if not active:
            unfinished = {key: row for key, row in rows.items() if key not in finished}
            _problem(unfinished or rows, "timeout", "runner", "timeout")
        for key, timestamp in active.items():
            rows[key].update(status="timeout", stage="runner", reason="timeout",
                             duration=min(86400.0, max(0.0, time.time() - timestamp)))
        # A finished excluded example can have its own setup failure without ending the suite.
        return (count == len(rows) and summary is None and len(active) == 1
                and any(rows[key]["started"] for key in active)
                and all(rows[key]["stage"] in ("example", "setup") for key in finished))
    elif outside_errors:
        if finished:
            _problem(rows, "setup_error", "teardown", "cleanup_failed")
        else:
            stage = "browser" if setup_reason == "browser_session" else "setup"
            _problem(rows, "setup_error", stage, setup_reason)
    elif active or len(finished) != count or summary != (count, failures, 0) or code != int(failures > 0):
        raise ValueError("incomplete or conflicting RSpec outcome")
    return False
