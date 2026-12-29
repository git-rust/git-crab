#!/usr/bin/env python3
"""Extract bounded Phase C evidence from one sealed DB Swap results.json, offline."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import sys

import ledger

SWAP = Path(__file__).resolve().parents[1] / "db_swap"
sys.path.insert(0, str(SWAP))
import compare  # noqa: E402
import lab  # noqa: E402

EXPECTED = ledger.decode((SWAP / "cases.json").read_bytes())
TRANSPORT = {
    "git.http.initial_refs", "git.http.push_main", "git.http.push_topic", "git.http.push_tag",
    "git.http.reader_clone", "git.http.reader_push_denied", "git.http.verify_denied",
    "git.http.push_replay", "git.http.fetch_replay", "git.ssh.clone", "git.ssh.push", "git.ssh.read_back",
}
HTTP = {
    201: {"groups.create", "projects.create", "projects.grant", "git.ssh.register", "labels.create",
          "issues.create", "issues.note.add", "issues.next", "mr.create", "mr.note.add"},
    204: {"auth.revoke", "git.ssh.revoke"},
    400: {"issues.invalid"},
    401: {"auth.guest", "auth.invalid", "auth.revoked.denied"},
    403: {"projects.denied"},
    404: {"groups.outsider", "projects.outsider", "projects.anonymous", "issues.outsider",
          "issues.missing", "issues.anonymous", "mr.anonymous"},
}
STATUS = {name: code for code, names in HTTP.items() for name in names}
LISTS = {"groups.members", "projects.members", "users.owner", "users.reader", "users.missing",
         "issues.note.list", "mr.note.list", "issues.note.inherited", "mr.note.inherited",
         *(f"issues.page.{page}" for page in range(1, 5))}
# Only these diagnostic names can enter the report. Never echo log text or SQL parameters.
CATEGORIES = {
    "PG::UndefinedColumn", "PG::UndefinedTable", "PG::UndefinedFunction", "PG::NotNullViolation",
    "PG::UniqueViolation", "PG::ForeignKeyViolation", "PG::InvalidTextRepresentation",
    "PG::DatatypeMismatch", "PG::IndeterminateDatatype", "PG::CannotCoerce", "PG::UndefinedObject",
    "PG::InFailedSqlTransaction", "PG::SerializationFailure", "ActiveRecord::StatementInvalid",
    "ActiveRecord::RecordNotFound", "ActiveRecord::RecordInvalid", "ActiveRecord::SerializationFailure",
    "ActiveRecord::RecordNotUnique", "ActiveRecord::ConnectionNotEstablished",
    "ActiveRecord::InvalidForeignKey", "ActiveRecord::SubclassNotFound", "ActiveRecord::SchemaCache",
    "ActiveRecord::SerializationTypeMismatch", "ActiveRecord::ConnectionTimeoutError",
    "ActiveRecord::PreparedStatementCacheExpired", "ActiveRecord::UnknownAttributeError",
    "ActiveModel::UnknownAttributeError", "JSON::ParserError", "SerializationError", "DecodeError",
}
SIGNALS = {
    "deserialization": {"deserialization error", "ColumnDecode", "error decoding column", "serde_json"},
    "invalid_type_input": {f"invalid input syntax for type {name}"
                           for name in ("uuid", "integer", "bigint", "json", "jsonb", "timestamp", "boolean")},
}
OBJECTS = {
    'relation "application_settings" does not exist': "application_settings",
    "column projects.path does not exist": "projects.path",
    'column "path" of relation "projects" does not exist': "projects.path",
    "unknown attribute 'author_id' for SwapIssue": "issues.author_id",
    'column "author_id" of relation "issues" does not exist': "issues.author_id",
    "column issues.author_id does not exist": "issues.author_id",
}
UNPROVEN = ["independent_receiver_identity", "matching_object_storage", "prior_deletions",
            "committed_database_transaction", "post_restart_api", "post_restart_git",
            "post_restart_browser", "pending_effects", "worker_controller_log_separation"]


def diagnostics(lines):
    if not isinstance(lines, list) or not all(isinstance(item, str) for item in lines):
        return {"malformed": True}
    signals = sorted(name for name, markers in SIGNALS.items() if markers.intersection(lines))
    result = dict(classes=sorted(CATEGORIES.intersection(lines)),
                  objects=sorted({OBJECTS[line] for line in lines if line in OBJECTS}),
                  sqlstates=sorted({match[1] for line in lines
                                    if (match := re.fullmatch(r"SQLSTATE[ :=]+([A-Z0-9]{5})", line))}))
    if signals:
        result["signals"] = signals
    return result


def probe(value, name):
    if value is None:
        return dict(state="missing")
    if value == ["transaction completed"]:
        return dict(state="read_completed" if name == "read" else "update_rolled_back")
    return dict(state="failed", diagnostics=diagnostics(value))


def valid_ms(value):
    return type(value) in (float, int) and 0 <= value < 1e12 and math.isfinite(value)


def selector(name, case):
    if case is None:
        return "missing"
    if not isinstance(case, dict):
        return "invalid"
    if case.get("kind") == "skip":
        return "skipped"
    if case.get("ok") is not True or case.get("schema_errors", []) != []:
        return "failed"
    if name in compare.REST_CASES:
        if (not compare.is_response(case) or case["status"] != STATUS.get(name, 200)
                or not valid_ms(case.get("ms"))):
            return "invalid"
        body = case["body"]
        if case["status"] == 204:
            if body is not None:
                return "invalid"
        elif name in LISTS:
            if not isinstance(body, list) or not all(isinstance(row, dict) for row in body):
                return "invalid"
        elif not isinstance(body, dict) or not body:
            return "invalid"
    elif name in TRANSPORT:
        if case.get("kind") != "git" or not valid_ms(case.get("ms")):
            return "invalid"
    elif case.get("kind") != "check":
        return "invalid"
    return "observed"


def sampled(run):
    metrics = run.get("metrics")
    raw = run.get("latency_ms")
    return (isinstance(metrics, dict) and isinstance(raw, list) and raw != []
            and type(metrics.get("samples")) is int and metrics["samples"] == len(raw) and len(raw) % 4 == 0
            and type(metrics.get("failures")) is int and metrics["failures"] == 0
            and all(valid_ms(value) for value in raw))


def trace(run, phase):
    cases = run.get("cases", {})
    states = {name: selector(name, cases.get(name)) for name in EXPECTED[phase]}
    if states["perf.success"] == "observed" and not sampled(run):
        states["perf.success"] = "invalid"
    return states


def readback(cases, statuses):
    """Check stable fields after mutations. IDs in the source artifact have already been masked."""
    outcomes = {}
    for family, title in (("issues", "Verify guide"), ("mr", "Review guide")):
        required = ("read", "inherited", "close", "close.state", "reopen", "reopen.state", "repeat", "persisted")
        complete = all(statuses[family+"."+name] == "observed" for name in required)
        states = {"read": "opened", "close": "closed", "reopen": "opened", "repeat": "opened"}
        outcomes[family+"_transition"] = complete and all(
            cases[family+"."+name]["body"].get("state") == state
            and cases[family+"."+name]["body"].get("title") == title for name, state in states.items())
        required = ("note.inherited", "note.preserved", "note.add", "note.new", "note.list", "note.visible")
        complete = all(statuses[family+"."+name] == "observed" for name in required)
        outcomes[family+"_notes"] = complete and (
            any(row.get("body") == "Confirmed before exchange" for row in cases[family+".note.inherited"]["body"])
            and cases[family+".note.add"]["body"].get("body") == "Confirmed after exchange"
            and any(row.get("body") == "Confirmed after exchange" for row in cases[family+".note.list"]["body"]))
    required = ("issues.next", "issues.sequence", "issues.page.3", "issues.page.3.iid",
                "issues.page.4", "issues.page.4.empty")
    complete = all(statuses[name] == "observed" for name in required)
    outcomes["new_issue"] = complete and (
        cases["issues.next"]["body"].get("title") == "Retest permissions"
        and len(cases["issues.page.3"]["body"]) == 1
        and cases["issues.page.3"]["body"][0].get("title") == "Retest permissions"
        and cases["issues.page.4"]["body"] == [])
    return outcomes


def extract(raw, receipt, candidate):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(receipt)
    ledger.require(ledger.digest(raw) == receipt, "artifact mismatch")
    data = ledger.decode(raw)
    ledger.require(isinstance(data, dict) and data.get("ce") == lab.PIN and data.get("version") == "19.6.2"
                   and data.get("gitcrab") == candidate and data.get("source_dirty") is False,
                   "revision or clean-source mismatch")
    ledger.hexadecimal(data.get("binary_sha256"))
    ledger.require(data.get("expected") == EXPECTED, "different selector plan")
    runs = data.get("runs")
    ledger.require(isinstance(runs, dict), "expected raw DB Swap runs")
    seed, receiver = runs.get("rust", {}), runs.get("C", {})
    ledger.require(isinstance(seed, dict) and isinstance(receiver, dict), "invalid run")
    seed_cases, cases = seed.get("cases", {}), receiver.get("cases", {})
    ledger.require(isinstance(seed_cases, dict) and isinstance(cases, dict), "invalid cases")
    # Older captures omitted both target names. bench.evidence now emits a
    # pair, so an explicit mismatch or a half-labelled transfer is ambiguous.
    legacy = "target" not in seed and "target" not in receiver
    seed_identity = seed.get("phase") == "seed" and (legacy or seed.get("target") == "rust")
    receiver_identity = receiver.get("phase") == "replay" and (legacy or receiver.get("target") == "C")
    seed_status = (trace(seed, "seed") if seed_identity and seed.get("started") is True
                   else dict.fromkeys(EXPECTED["seed"], "blocked"))
    seed_ok = all(state == "observed" for name, state in seed_status.items() if name != "perf.success")
    seed_complete = (seed_ok and seed.get("errors") == [] and set(seed_cases) == set(seed_status)
                     and seed_status["perf.success"] == "observed")
    copy_ok = compare.copy_error("C", receiver.get("witness")) is None
    probes = receiver.get("probes", {})
    if not isinstance(probes, dict):
        probes = {}
    read, write = (probe(probes.get(name), name) for name in ("read", "write"))
    code = receiver.get("http")
    if type(code) is not int or (code != 0 and not 100 <= code <= 599):
        code = None
    ready = receiver.get("started") is True and code == 200 and receiver.get("phase") == "replay"
    errors = receiver.get("errors")
    # bench.run_c performs both rollback probes before restart_ce. The producer's
    # deduplicated Rails signatures have no reliable ordering within a stage.
    stages = {
        "seed_identity": seed_identity, "rust_seed_workload": seed_ok, "copy": copy_ok,
        "receiver_identity": receiver_identity,
        "read_probe": read["state"] == "read_completed",
        "write_probe": write["state"] == "update_rolled_back",
        "probe_pair": compare.active_record_confirmed(receiver),
        "rails_ready": ready,
    }
    # The producer may still attempt every client request after probe failure.
    # Preserve the records separately from the selectors eligible for readback.
    recorded = trace(receiver, "replay")
    statuses = recorded.copy() if all(stages.values()) else dict.fromkeys(EXPECTED["replay"], "blocked")
    fields = readback(cases, statuses)
    stages.update(receiver_errors_clear=errors == [],
                  replay=set(cases) == set(statuses) and all(v == "observed" for v in statuses.values()),
                  application_readback=all(fields.values()), complete_seed=seed_complete,
                  pinned_image=data.get("image") == lab.IMAGE)
    first = next((name for name, ok in stages.items() if not ok), None)
    complete = first is None
    return dict(version=1, input_sha256=receipt, ce=lab.PIN, gitcrab=candidate, binary_sha256=data["binary_sha256"],
                explicit_targets="target" in seed and "target" in receiver,
                pinned_image=stages["pinned_image"], stages=stages, first_failed_requirement=first,
                read_probe=read, write_probe=write, diagnostics=diagnostics(errors),
                seed_selectors=seed_status, seed_counts=dict(Counter(seed_status.values())),
                http=code, recorded_selectors=recorded, selectors=statuses, counts=dict(Counter(statuses.values())),
                application_readback=fields, supported_evidence_complete=complete,
                phase_c_verified=False, behavioral_passes=0, component_votes=0, unproven=UNPROVEN)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("results", type=Path)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--candidate", required=True)
    opts = cli.parse_args()
    try:
        ledger.require(opts.results.is_file() and not opts.results.is_symlink(), "invalid input")
        report = extract(opts.results.read_bytes(), opts.sha256, opts.candidate)
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        cli.error("invalid or incompatible DB Swap evidence")
    print(json.dumps(report, sort_keys=True, indent=2))
    raise SystemExit(0 if report["supported_evidence_complete"] else 1)
