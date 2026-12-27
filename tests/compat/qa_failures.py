"""Fixed categories for the first failure of a pinned QA example. No messages or paths."""
import json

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


def categories(example, steps, exception, primary):
    spec = example.partition("[")[0]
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
        if (isinstance(first, dict) and first.get("id") == example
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
            if isinstance(frame, str) and frame.startswith(spec + ":"):
                location = "spec"
                step = steps.get(frame.split(":", 2)[1], "unknown")
                break
            if isinstance(frame, str) and frame.startswith("./qa/specs/spec_helper.rb:"):
                location = "hook"
                step = HOOK_STEPS.get(frame.split(":", 2)[1], "unknown")
                break
    return {"failure_step": step, "failure_frame": location, "failure_source": source,
            "failure_kind": FAILURE_KINDS.get(kind, "unknown") if isinstance(kind, str) else "unknown"}


# Lines of the selected FOSS CE 19.6.2 examples. Do not infer phases from free text.
BROWSER_STEPS = {
    "browser": {"7": "sign-in", "9": "menu", "10": "menu", "14": "sign-out", "16": "sign-out", "20": "sign-out"},
    "issue-create": {"7": "project", "19": "sign-in", "26": "create", "28": "list", "30": "list", "31": "list"},
    "issue-edit-close": {"7": "project", "15": "issue", "19": "sign-in", "39": "visit", "42": "close",
                         "44": "close", "47": "list", "50": "list", "52": "list", "54": "list",
                         "64": "visit", "67": "edit", "69": "edit"},
    "mr-create": {"6": "project", "11": "sign-in", "23": "create", "24": "project",
                  "30": "review", "31": "review", "32": "review"},
}


def browser_failures(examples, suite, observed):
    failed = {row["id"]: row.get("exception") for row in examples if row["status"] == "failed"}
    # An absent, duplicate or unrelated observer row must never override the original report.
    try:
        lines = observed.splitlines()
        records = {json.loads(line)["id"]: line for line in lines}
        if len(records) != len(lines) or records.keys() != failed.keys():
            records = {}
    except (ValueError, KeyError, TypeError, RecursionError):
        records = {}
    return {key: categories(key, BROWSER_STEPS[suite], error, records.get(key)) for key, error in failed.items()}
