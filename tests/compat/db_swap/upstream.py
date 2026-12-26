"""Optional upstream JSON Schema checks on decoded, in-memory responses."""
import os
from pathlib import Path
import subprocess

from lab import PIN

SCHEMAS = {"git.api.main": "branch", "git.api.topic": "branch", "git.api.tag": "tag",
           "issues.read": "issue", "issues.repeat": "issue",
           "mr.read": "merge_request", "mr.repeat": "merge_request",
           "issues.note.list": "notes", "mr.note.list": "notes",
           **{f"issues.page.{page}": "issues" for page in range(1, 5)}}


def root():
    if not os.getenv("SWAP_CE_SOURCE"):
        return None
    checkout = Path(os.environ["SWAP_CE_SOURCE"]).resolve()
    schemas = checkout/"spec/fixtures/api/schemas"
    git = ["git", "-C", checkout]
    if (subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip() != PIN
            or subprocess.check_output([*git, "status", "--porcelain", "--", schemas])
            or not all((schemas/"public_api/v4"/(f+".json")).is_file() for f in SCHEMAS.values())):
        raise ValueError("Expected complete unchanged pinned GitLab FOSS REST schemas")
    return schemas


def check(session, schemas):
    if not schemas:
        return
    import ce_tools

    cases = [{"route": name, "schema": "public_api/v4/"+SCHEMAS[name]+".json",
              "http": status, "body": value, "allow_empty": name.startswith("issues.page.")}
             for name, (status, value) in session.upstream.items()]
    checks = ce_tools.validate_schemas(schemas, cases)
    if {r["route"] for r in checks} != set(session.upstream):
        raise RuntimeError("Missing CE schema checks")
    for row in checks:
        # Validator messages may contain raw field values. The response
        # diff already carries the redacted field-level evidence.
        case = session.record["cases"][row["route"]]
        case["upstream_schema"] = row["schema"]
        if row["errors"]:
            case.setdefault("schema_errors", []).append(
                f'{row["schema"]} rejected response ({len(row["errors"])} errors)')
            case["ok"] = False
