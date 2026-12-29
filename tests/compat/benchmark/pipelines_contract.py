"""CE W07 contracts. Fixture jobs are inert and no executor is registered."""

from datetime import datetime, timezone
import re
from urllib.parse import urlencode

import ledger

S = "spec/requests/api/"
CFG = "spec/lib/gitlab/ci/config/entry/"
RULES = {
    "lint-create": ("lib/api/lint.rb", 97, "authorize! :create_pipeline"),
    "lint-read": ("lib/api/lint.rb", 54, "authorize_read_code!"),
    "include-jobs": (S + "lint_spec.rb", 285, "returns jobs key"),
    "invalid-ref": (S + "lint_spec.rb", 667, "sha, content_ref are mutually exclusive"),
    "retry": (CFG + "retry_spec.rb", 129, "when retry value is a numeric"),
    "services": (CFG + "services_spec.rb", 13, "postgresql:9.5"),
    "trigger": (S + "ci/triggers_spec.rb", 53, "have_gitlab_http_status(:created)"),
    "last-used": ("app/models/ci/trigger.rb", 71, "pipelines.order(id: :desc).pick(:created_at)"),
    "create": (S + "ci/pipelines_spec.rb", 951, "have_gitlab_http_status(:created)"),
    "jobs": (S + "ci/pipelines_spec.rb", 541, "excludes jobs from other pipelines"),
    "cancel": (S + "ci/pipelines_spec.rb", 1819, "eq('canceled')"),
    "denied": (S + "ci/pipelines_spec.rb", 1858, "have_gitlab_http_status(:forbidden)"),
}
SCHEDULE = "/projects/:id/pipeline_schedules"
ONE = SCHEDULE + "/:pipeline_schedule_id"
ROUTES = {
    "schedule_create": "POST " + SCHEDULE,
    "schedules": "GET " + SCHEDULE,
    "schedule": "GET " + ONE,
    "schedule_history": "GET " + ONE + "/pipelines",
    "schedule_edit": "PUT " + ONE,
    "schedule_take": "POST " + ONE + "/take_ownership",
    "lint": "POST /projects/:id/ci/lint",
    "stored": "GET /projects/:id/ci/lint",
    "api": "POST /projects/:id/pipeline",
    "list": "GET /projects/:id/pipelines",
    "detail": "GET /projects/:id/pipelines/:pipeline_id",
    "jobs": "GET /projects/:id/pipelines/:pipeline_id/jobs",
    "bridges": "GET /projects/:id/pipelines/:pipeline_id/bridges",
    "variables": "GET /projects/:id/pipelines/:pipeline_id/variables",
    "cancel": "POST /projects/:id/pipelines/:pipeline_id/cancel",
    "delete": "DELETE /projects/:id/pipelines/:pipeline_id",
    "create": "POST /projects/:id/triggers",
    "fire": "POST /projects/:id/(ref/:ref/)trigger/pipeline",
    "trigger": "GET /projects/:id/triggers/:trigger_id",
    "triggers": "GET /projects/:id/triggers",
}
ROOT = """include:
  - local: 'ci/check.yml'
stages: [verify, package]
package:
  stage: package
  needs: [check]
  script: ':'
"""
INCLUDE = """check:
  stage: verify
  script: ':'
"""
PROBE = "probe:\n  script: ':'\n"
MERGED = dict(
    check=dict(stage="verify", script=":"),
    package=dict(stage="package", needs=["check"], script=":"),
    stages=["verify", "package"],
)
JOBS = {"check": "verify", "package": "package"}


def positive(value):
    return type(value) is int and value > 0


def target(route, *ids, query=None):
    raw = ROUTES[route].split()[1].replace("(ref/:ref/)", "")
    ledger.require(
        len(ids) == raw.count(":") and all(positive(v) for v in ids), "unbound W07 target"
    )
    values = iter(ids)
    path = re.sub(r":\w+", lambda _: str(next(values)), raw)
    return "/api/v4" + path + ("?" + urlencode(query) if query else "")


def matches(data, fields):
    return isinstance(data, dict) and all(
        k in data and ledger.encode(data[k]) == ledger.encode(v) for k, v in fields.items()
    )


def merged(text):
    # Only the manual lab needs PyYAML. Never construct Python objects from a response.
    import yaml

    if not isinstance(text, str) or len(text) > 4096:
        return False
    try:
        # The local fixture has no aliases or duplicate keys.
        key_count = 0
        for tok in yaml.scan(text, Loader=yaml.SafeLoader):
            if isinstance(tok, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken)):
                return False
            if isinstance(tok, yaml.tokens.KeyToken):
                key_count += 1
        expected = len(MERGED) + sum(len(MERGED[name]) for name in JOBS)
        return key_count == expected and yaml.safe_load(text) == MERGED
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return False


def graph(rows):
    if not isinstance(rows, list) or len(rows) != 2:
        return False
    return all(
        sum(matches(row, dict(name=name, stage=stage, allow_failure=False)) for row in rows) == 1
        for name, stage in JOBS.items()
    )


def lint_graph(rows, dry):
    if not graph(rows):
        return False
    for row in rows:
        if not matches(row, dict(script=[":"], when="on_success")):
            return False
        need = (
            None if row["name"] == "check" else [dict(name="check", artifacts=True, optional=False)]
        )
        if dry:
            if row.keys() & {"needs", "only", "except"}:
                return False
        elif not matches(row, dict(needs=need)):
            return False
    return True


def jobs(rows, number, canceled):
    if not graph(rows) or not all(positive(row.get("id")) for row in rows):
        return False
    for row in rows:
        state = "canceled" if canceled else ("pending" if row["name"] == "check" else "created")
        if not matches(row, dict(status=state, runner=None, ref="main")) or not matches(
            row.get("pipeline"), dict(id=number)
        ):
            return False
    return rows[0]["id"] > rows[1]["id"]


def pipeline(row, project, sha, source, state, number):
    return (
        positive(number)
        and matches(
            row,
            dict(id=number, project_id=project, sha=sha, ref="main", source=source, status=state),
        )
        and positive(row.get("iid"))
    )


def stamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(
                microsecond=parsed.microsecond // 1000 * 1000
            )
    except (ValueError, OverflowError):
        return None
    return None


def latest(remaining):
    return remaining[max(remaining)] if remaining else None


def agrees(row, expected):
    return (
        matches(row, dict(last_used=None))
        if expected is None
        else isinstance(row, dict) and stamp(row.get("last_used")) == expected
    )
