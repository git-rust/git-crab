"""One isolated attempt of an original GitLab QA scenario."""

import json
import math
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import tempfile
import time


ID = re.compile(r"\./qa/specs/features/(api|browser_ui)/[a-zA-Z0-9_/-]+_spec\.rb\[\d+(?::\d+)*\]")
REASONS = {
    "passed": {""}, "pending": {"upstream_pending"}, "skipped": {"upstream_skip"},
    "failed": {
        "assertion", "exception", "application_settings_422", "feature_flag_404", "missing_notification",
        "element_not_found", "browser_session", "network_error", "wait_exceeded",
        "http_400", "http_401", "http_403", "http_404", "http_409", "http_422", "http_429",
        "http_500", "http_502", "http_503", "http_504",
    },
}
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


def run(root: Path, url: str, env: dict, cases: list[dict], *, seed: int, timeout: int) -> list[dict]:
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
    try:
        with tempfile.TemporaryDirectory(dir=root) as work:
            events = Path(work) / "events.jsonl"
            command = [ruby / "ruby", ruby / "bundle", "exec", "ruby", "bin/qa", cases[0]["scenario"],
                       url, "--", *ids, "--seed", str(seed), "--require", Path(__file__).with_name("events.rb").resolve(),
                       "--format", "GitCrabEvents", "--out", events]
            with subprocess.Popen(command, cwd=qa, env=child, start_new_session=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                try:
                    code, issue = _wait(process, timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    code, issue = None, None
            stream = events.read_bytes() if events.exists() else b""
            if not stream and code is not None:
                fallback = ("scenario", "setup_failed") if code else ("collect", "invalid_result")
                _problem(rows, "setup_error", *(issue or fallback))
            else:
                _reconcile(rows, stream, seed, code)
    except OSError:
        _problem(rows, "setup_error", "runner", "runner_failed")
    except (ValueError, KeyError, TypeError, OverflowError):
        _problem(rows, "setup_error", "collect", "invalid_result")
    return list(rows.values())


def _wait(process, timeout):
    # Match exception classes across reads without retaining the QA log.
    deadline = time.monotonic() + timeout
    issue = None
    tail = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([process.stdout], [], [], remaining)[0]:
            break
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            return process.wait(timeout=max(0, deadline - time.monotonic())), issue
        if not issue:
            data = tail + chunk
            for marker in STARTUP_MARKER.finditer(data):
                issue = STARTUP_ERRORS.get(marker[1] or marker[2])
                if issue:
                    break
            tail = data[-128:]
    raise subprocess.TimeoutExpired(process.args, timeout)


def _problem(rows, status, stage, reason):
    for row in rows.values():
        row.update(status=status, stage=stage, reason=reason)


def _reconcile(rows, stream, seed, code):
    # A kill may cut the last write short. Only consume entire flushed events.
    if code is None and not stream.endswith(b"\n"):
        stream = stream[:stream.rfind(b"\n") + 1]
    if not stream:
        _problem(rows, "timeout", "runner", "timeout")
        return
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
    for event in events:
        if summary is not None or not isinstance(event, list) or len(event) < 2:
            raise ValueError("invalid event sequence")
        if event[0] == "summary":
            _, total, failed, errors = event
            if any(type(n) is not int or n < 0 for n in (total, failed, errors)):
                raise ValueError("invalid summary")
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
            _, _, status, duration, reason = event
            if (key not in active or reason not in REASONS[status] or type(duration) not in (int, float)
                    or not 0 <= duration <= 86400 or (not row["started"] and status not in ("failed", "skipped"))):
                raise ValueError("invalid result")
            del active[key]
            finished.add(key)
            failures += status == "failed"
            stage = "example"
            if status == "failed" and not row["started"]:
                status, stage = "setup_error", "setup"
                if reason == "exception":
                    reason = "setup_failed"
            row.update(status=status, stage=stage, duration=float(duration), reason=reason)
        else:
            raise ValueError("unknown event")

    if code is None:
        if not active:
            unfinished = {key: row for key, row in rows.items() if key not in finished}
            _problem(unfinished or rows, "timeout", "runner", "timeout")
        for key, timestamp in active.items():
            rows[key].update(status="timeout", stage="runner", reason="timeout",
                             duration=min(86400.0, max(0.0, time.time() - timestamp)))
    elif summary and summary[2]:
        _problem(rows, "setup_error", "teardown" if finished else "setup",
                 "cleanup_failed" if finished else "setup_failed")
    elif active or len(finished) != count or summary != (count, failures, 0) or code != int(failures > 0):
        raise ValueError("incomplete or conflicting RSpec outcome")
