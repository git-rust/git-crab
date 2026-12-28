"""Diagnose the early MR count contract without changing an archived schema result."""
import argparse
from pathlib import Path
import posixpath
import subprocess
import tempfile

import direct_c
import direct_c_objects
import ledger
import schema

SPEC = "public_api/v4/merge_request.json"
SCHEMA_SHA = "133c9c7e6a66d37657155838a87930465ff553173e898a1d6122c4d917503366"
VALIDATOR_SHA = "baabb373247682d71678749c4050ec9354159f6a1fa64f0532d1ffb884586304"
ONE_ERROR = SPEC + " rejected response (1 errors)"
REJECTION = "value at `/changes_count` is not a string"


def examples():
    # Keep every field but the count constant. No archive data goes to Ruby.
    obj = dict(id=1, iid=1, project_id=1, title="Example", description=None, state="opened",
               created_at="2024-01-01T00:00:00Z", updated_at="2024-01-01T00:00:00Z",
               target_branch="main", source_branch="topic", upvotes=0, downvotes=0, assignee=None,
               author=dict(id=1, name="Example", username="fixture", state="active", avatar_url=None,
                           web_url="https://example.invalid/fixture", bot=False),
               source_project_id=1, target_project_id=1, labels=[], work_in_progress=False,
               milestone=None, merge_when_pipeline_succeeds=False, merge_status="preparing",
               sha="1"*40, merge_commit_sha=None, user_notes_count=0, should_remove_source_branch=None,
               force_remove_source_branch=None, squash=False, web_url="https://example.invalid/mr",
               prepared_at=None, diff_refs=None)
    variants = {"absent": obj, "null": dict(obj, changes_count=None),
                "string": dict(obj, changes_count="1"), "integer": dict(obj, changes_count=1)}
    return [dict(route=key, schema=SPEC, http=200, body=row) for key, row in variants.items()]


def refs(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "$ref":
                yield child
            else:
                yield from refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from refs(child)


def calibrate(source, validator):
    ledger.require(ledger.digest(ledger.read_file(validator.parent, validator.name)) == VALIDATOR_SHA,
                   "unexpected validator")
    with tempfile.TemporaryDirectory() as temp:
        # Read the schema and its references from the CE commit, regardless of checkout edits.
        queue = {SPEC}
        root = Path(temp)
        while queue:
            path = queue.pop()
            ledger.require(path.endswith(".json") and not path.startswith(("/", "..")) and ":" not in path,
                           "expected local schema")
            if (root / path).exists():
                continue
            raw = schema.git(source, "show", f"{direct_c.lab.PIN}:spec/fixtures/api/schemas/{path}")
            if path == SPEC:
                ledger.require(ledger.digest(raw) == SCHEMA_SHA, "unexpected MR schema")
            (root / path).parent.mkdir(exist_ok=True, parents=True)
            (root / path).write_bytes(raw)
            for ref in refs(ledger.decode(raw)):
                queue.add(posixpath.normpath(posixpath.join(posixpath.dirname(path), ref)))
        rows = examples()
        result = subprocess.run(["ruby", validator, root], input=ledger.encode(rows), capture_output=True,
                                timeout=25, check=True)
        expected = [dict(route=r["route"], schema=SPEC, http=200,
                         errors=[] if r["route"] in ("string", "absent") else [REJECTION]) for r in rows]
        ledger.require(ledger.decode(result.stdout) == expected, "different schema control")
    return {entry["route"]: "rejected" if entry["errors"] else "accepted" for entry in expected}


def reading(record):
    if not (isinstance(record, dict) and record.get("upstream_schema") == SPEC
            and direct_c.compare.is_response(record) and record["status"] == 200
            and direct_c.valid_ms(record.get("ms")) and isinstance(record["body"], dict)):
        return "incomplete"
    row = record["body"]
    if not (direct_c_objects.masked(row, "id", "iid", "project_id") and row.get("state") == "opened"
            and row.get("title") == "Review guide" and row.get("source_branch") == "topic"
            and row.get("target_branch") == "main"):
        return "unknown_fixture"
    if not {"changes_count", "diff_refs", "prepared_at", "detailed_merge_status"} <= row.keys():
        return "missing_fields"
    state = row["detailed_merge_status"]
    count = row["changes_count"]
    if state == "preparing" and count is None and row["diff_refs"] is None and row["prepared_at"] is None:
        if record.get("ok") is False and record.get("schema_errors") == [ONE_ERROR]:
            return "preparing_null_rejected"
        return "unconfirmed_rejection"
    links = row["diff_refs"]
    if (not isinstance(state, str) or state in ("", "preparing") or row["prepared_at"] != "<dynamic>"
            or not isinstance(links, dict) or set(links) != {"base_sha", "start_sha", "head_sha"}
            or any(v not in ("<sha>", "<dynamic>") for v in links.values())):
        return "unsettled"
    if isinstance(count, str) and record.get("ok") is True and record.get("schema_errors", []) == []:
        return "one_file" if count == "1" else "unexpected_count"
    if type(count) is int and record.get("ok") is False and record.get("schema_errors") == [ONE_ERROR]:
        return "rejected_integer"
    return "incomplete"


def inspect(run, label):
    ledger.require(isinstance(run, dict) and isinstance(run.get("cases", {}), dict), "invalid run")
    cases = run.get("cases", {})
    controls = ("mr.inherited", "mr.persisted", "mr.branches", "mr.close.state", "mr.reopen.state")
    grounded = (run.get("target", label) == label and run.get("phase") == "seed" and run.get("started") is True
                and run.get("errors") == [] and direct_c_objects.assess(cases, "git", False)["state"] == "observed"
                and all(direct_c.selector(key, cases.get(key)) == "observed" for key in controls))
    return dict(controls_present=grounded, read=reading(cases.get("mr.read")), repeat=reading(cases.get("mr.repeat")))


def extract(raw, receipt, candidate):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(receipt)
    ledger.require(ledger.digest(raw) == receipt, "artifact mismatch")
    data = ledger.decode(raw)
    ledger.require(isinstance(data, dict) and data.get("ce") == direct_c.lab.PIN
                   and data.get("version") == "19.6.2" and data.get("gitcrab") == candidate
                   and data.get("source_dirty") is False and data.get("image") == direct_c.lab.IMAGE
                   and data.get("schemas") == "CE 19.6.2 + projections"
                   and data.get("expected") == direct_c.EXPECTED and isinstance(data.get("runs"), dict),
                   "wrong pin or selector plan")
    ledger.hexadecimal(data.get("binary_sha256"))
    reference, port = (inspect(data["runs"].get(label, {}), label) for label in ("ce", "rust"))
    settled = reference["controls_present"] and reference["repeat"] == "one_file"
    pending = settled and reference["read"] == "preparing_null_rejected"
    comparison = "inconclusive"
    if settled and port["controls_present"]:
        if port["repeat"] == "one_file":
            comparison = "same_settled_count"
        elif port["repeat"] in ("rejected_integer", "unexpected_count"):
            comparison = "different_settled_count"
    return dict(version=1, input_sha256=receipt, gitcrab=candidate, ce=data["ce"],
                binary_sha256=data["binary_sha256"], schema_sha256=SCHEMA_SHA, validator_sha256=VALIDATOR_SHA,
                reference=reference, candidate=port, reference_preparation_conflict=pending,
                comparison=comparison, behavioral_passes=0, original_status_unchanged=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--ce-source", required=True, type=Path)
    parser.add_argument("--validator", type=Path, default=ledger.ROOT / "tools/ce/api/schemas.rb")
    args = parser.parse_args()
    try:
        report = extract(ledger.read_file(args.results.parent, args.results.name), args.sha256, args.candidate)
        report["schema_control"] = calibrate(args.ce_source, args.validator)
    except (ValueError, KeyError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
        parser.error("invalid input or missing pinned schema control")
    print(ledger.encode(report).decode().strip())
    return int(not report["reference_preparation_conflict"] or report["comparison"] != "same_settled_count"
               or report["candidate"]["read"] not in ("one_file", "preparing_null_rejected"))


if __name__ == "__main__":
    raise SystemExit(main())
