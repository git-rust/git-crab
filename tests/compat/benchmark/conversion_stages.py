"""Separate direct DB Swap observations from E8 migration and conversion diagnostics."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

import capacity_profile
import conversion
import ledger
import swap_report

E8 = capacity_profile.capacity
STORES = ("git", "access", "issues", "projects", "lfs", "uploads", "registry", "packages",
          "ci", "queues", "credentials", "relations")
READS = ("delivery", "projects", "issues", "wiki", "snippets", "boards", "merge_request", "release",
         "membership", "protected_ref", "environment", "ci_schedules", "lfs", "ci_settings",
         "notifications", "integration")


def direct_rows(swap, source, binary):
    result = {}
    reports = swap_report.directions(*swap, source, binary)
    for leg, gate in (("B", "rust_started"), ("C", "rails_ready")):
        report = reports[leg]
        result["direct_" + leg.lower()] = dict(started=report["stages"][gate],
                                               first_failure=report["first_failed_requirement"],
                                               supported_subset=report["supported_evidence_complete"],
                                               selectors=report["counts"])
    return result


def migration(copy, origin):
    ledger.hexadecimal(copy["source_sha256"])
    ledger.require(copy["restore"] == "passed" and type(copy["projects"]) is int and copy["projects"] == 4
                   and copy["origins"] == [origin] and type(copy["passed"]) is bool, "wrong migration origin")
    if copy["passed"]:
        ledger.require(not any(copy.get(k) for k in ("error", "sqlstate"))
                       and copy.get("startup") not in ("blocked before SQLx migration", "blocked before Rails boot")
                       and copy.get("compatible", True) is True, "contradictory migration")
        return "reported_success"
    return "refused" if copy.get("error") or copy.get("sqlstate") else "not_confirmed"


def converter(item, origin):
    row = item["converted"]
    ledger.require(type(row["passed"]) is bool, "missing conversion verdict")
    if not row["passed"]:
        return dict(status="not_confirmed")
    direct = item["direct"]
    ledger.require(not direct["passed"] and type(row["version"]) is int and row["version"] == 1
                   and row["source_sha256"] == direct["source_sha256"] and row["origin"] == origin,
                   "ambiguous or unrelated conversion")
    proof = item["proof"]
    ledger.require(proof["observed"] == proof["expected"] == origin, "wrong restored origin")
    missing = [k for k in STORES if row["checks"].get(k) is not True]
    missing_reads = [k for k in READS if proof["reads"].get(k) is not True]
    complete = (not missing and not missing_reads and row["single_checkpoint"] is True and row["complete"] is True
                and all(proof[k] is True for k in ("manifest_equal", "client_verified", "restarted", "original_isolated")))
    return dict(status="records_present" if complete else "incomplete", missing_stores=missing,
                missing_reads=missing_reads)


def same_target(source, proof, target):
    """Bind the target reads from resume.sh to round B after IDs have been remapped."""
    def positive(value):
        return type(value) is int and 0 < value < 2**63

    for name, fields in (("projects", {"git", "registry", "ci", "ui"}),
                         ("namespace_ids", {"owner", "pending_group"})):
        ids = proof.get(name)
        if (not isinstance(ids, dict) or ids.keys() != fields
                or not all(map(positive, ids.values())) or len(set(ids.values())) != len(fields)
                or ledger.encode(target.get(name)) != ledger.encode(ids)):
            return False

    # e8_restored_ids records only the fields returned by the target GET.
    # The local issue numbers and deletion reservation come from round A.
    before, after = proof.get("marker"), target.get("marker")
    if (not isinstance(before, dict) or before.keys() != {"id", "iid", "project_id"}
            or not all(map(positive, before.values())) or before["project_id"] != proof["projects"]["ui"]
            or not isinstance(after, dict) or not isinstance(source.get("marker"), dict)):
        return False
    if ledger.encode({key: after.get(key) for key in before}) != ledger.encode(before):
        return False
    inherited = (source.get("work_item"), source["marker"].get("iid"), source["marker"].get("deleted"))
    resumed = (target.get("work_item"), after["iid"], after.get("deleted"))
    return (all(map(positive, inherited)) and len(set(inherited)) == 3
            and ledger.encode(resumed) == ledger.encode(inherited))


def replay(raw, stages):
    exchange = raw["exchange"]
    second = raw["rounds"]["B"]
    resume = exchange.get("resume")
    if resume is not None:
        env = raw["environment"]
        ledger.require(resume["attempt"] == exchange["checkpoint"]["attempt"]
                       and resume["forge_revision"] == env["forge"]["revision"]
                       and resume["forge_sha256"] == env["forge"]["sha256"]
                       and resume["driver_revision"] == env["driver_revision"], "unrelated resume")
    if second is None:
        ledger.require(exchange.get("round_b") != "completed", "missing completed round")
        return "not_run"
    ledger.require(resume is not None, "missing resume")
    if (raw["error"] != "" or exchange["round_b"] != "completed"
            or any(stages[key]["status"] != "records_present" for key in ("converted_forward", "converted_reverse"))):
        return "blocked"
    first = raw["rounds"]["A"]["state"]
    targets = second["state"]
    directions = (("ce", "forge"), ("forge", "ce"))
    if any(first[src]["origin"] != targets[dst]["origin"] for src, dst in directions):
        return "wrong_origin"
    for src, dst in directions:
        if not same_target(first[src], exchange[f"{src}_to_{dst}"]["proof"], targets[dst]):
            return "unconfirmed_target"
    return "origins_observed"


def read_e8(source, binary, e8):
    ledger.hexadecimal(source, 40)
    ledger.hexadecimal(binary)
    ledger.require(ledger.digest(e8[0]) == e8[1], "wrong E8 receipt")
    raw = ledger.decode(e8[0])
    env, exchange = raw["environment"], raw["exchange"]
    ledger.require(env["forge"]["revision"] == source and env["forge"]["sha256"] == binary
                   and env["ce"]["image"] == E8.IMAGE and env["ce"]["revision"] == ledger.CE
                   and env["ce"]["version"] == "19.6.2" and re.fullmatch("e7[0-9a-f]{8}", raw["run_id"]),
                   "different release or candidate")
    ledger.hexadecimal(env["driver_revision"], 40)
    ledger.hexadecimal(exchange["checkpoint"]["attempt"], 32)
    copies, migrations = {}, {}
    for direction in ("ce_to_forge", "forge_to_ce"):
        side = direction.split("_")[0]
        record = raw["rounds"]["A"]["state"][side]
        origin = raw["run_id"] + "-" + side
        item = exchange[direction]
        ledger.require(record["origin"] == origin and type(record["events"]) is int and record["events"] == 44,
                       "different source fixture")
        migrations[direction] = migration(item["direct"], origin)
        copies[direction] = item["direct"]["source_sha256"]
    ledger.require(len(set(copies.values())) == 2, "shared SQL dump")
    return raw, copies, migrations


def review(source, binary, swap, e8):
    raw, copies, migrations = read_e8(source, binary, e8)
    stages = direct_rows(swap, source, binary)
    stages["migration_only"] = migrations
    for direction, name in (("ce_to_forge", "converted_forward"), ("forge_to_ce", "converted_reverse")):
        origin = raw["run_id"] + "-" + direction.split("_")[0]
        stages[name] = converter(raw["exchange"][direction], origin)
    stages["converted_round_b"] = dict(status=replay(raw, stages))
    ledger.fields(stages, conversion.PHASES)
    return dict(version=1, ce=ledger.CE, source=source, binary=binary, swap_receipt=swap[1], e8_receipt=e8[1],
                driver=raw["environment"]["driver_revision"], copies=copies, stages=stages, conversion_verified=False,
                behavioral_passes=0, release=False)


def read(pair):
    path = Path(pair[0])
    return ledger.read_file(path.parent, path.name), pair[1]


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("source", "binary"):
        cli.add_argument("--" + name, required=True)
    for name in ("swap", "e8"):
        cli.add_argument("--" + name, nargs=2, metavar=("FILE", "SHA256"), required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        result = review(args.source, args.binary, read(args.swap), read(args.e8))
        ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT.resolve()), "private output")
        with args.out.open("xb") as stream:
            stream.write(ledger.encode(result))
        observed = result["stages"]["converted_round_b"]["status"] == "origins_observed"
        print(json.dumps(dict(converted_origins_observed=observed, release=False)))
        return 0 if observed else 1
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        print(json.dumps(dict(invalid=True, release=False)))
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
