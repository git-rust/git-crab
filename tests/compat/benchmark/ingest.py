"""Assemble paired events emitted by independent benchmark drivers."""
import argparse
import json
from pathlib import Path
import sys

import ledger


def read(path):
    ledger.require(path.is_file() and not path.is_symlink(), "invalid input")
    return ledger.decode(path.read_bytes())


def shard(run, driver, records):
    """Call on the producer side before moving the observations to a verifier."""
    ledger.require(driver in ledger.DRIVERS, "unknown driver")
    return {"version": 1, "driver": driver, "run_sha256": ledger.digest(ledger.encode(run)),
            "records": [{"event": event, "observation": data} for event, data in records]}


def collect(run, profile, shards):
    cases = {case["case_id"]: case for case in profile}
    signature = ledger.digest(ledger.encode(run))
    for batch in shards:
        ledger.fields(batch, ("version", "driver", "run_sha256", "records"))
        driver = batch["driver"]
        ledger.require(type(batch["version"]) is int and batch["version"] == 1
                       and driver in ledger.DRIVERS and batch["run_sha256"] == signature,
                       "unexpected driver or run")
        ledger.require(isinstance(batch["records"], list) and batch["records"], "empty shard")
        for record in batch["records"]:
            ledger.fields(record, ("event", "observation"))
            event = record["event"]
            ledger.fields(event, ledger.COLUMNS[:-1])
            case = cases.get(event["case_id"])
            ledger.require(case and case["driver"] == driver and event["leg"] in case["legs"],
                           "wrong client for case")
            if driver == "e8_converted":
                ledger.require(event["leg"] in ("converted_forward", "converted_reverse"),
                               "conversion is a separate leg")
            if driver == "e8_direct":
                ledger.require(event["leg"] in ("B", "C") and all(s["kind"] == "transfer" for s in case["steps"]),
                               "migration diagnostics cannot stand in for replay")
            yield event, record["observation"]


def pack(scope_path, run_path, profile_path, paths, output):
    profile = read(profile_path)
    run = read(run_path)
    scope = ledger.check_inventory(scope_path, profile)
    batches = (read(path) for path in paths)
    return ledger.seal(output, run, scope, profile, collect(run, profile, batches))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "run", "profile", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("shards", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        receipt = pack(args.scope, args.run, args.profile, args.shards, args.out)
        print(json.dumps(ledger.summary(args.out, receipt), sort_keys=True))
    except (ValueError, KeyError, TypeError, RecursionError, OSError):
        print("Cannot finalize inconsistent or incomplete evidence", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
