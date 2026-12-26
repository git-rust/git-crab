"""One exact crash replay in a fresh CE reference lab. No existing CE endpoint is accepted."""

import argparse
import hashlib
import json
import re
import sys
import time

from ce_lab import VERSION, disposable, require, run

BASE = "migration_rehearsal::rollback::replay_confirmed_writes_after_a_crash"
CASES = {"baseline": BASE, "expanded": BASE + "_two_projects"}


def evidence(output):
    summary = re.findall(r"^test result: .*", output, re.M)
    require(len(summary) == 1 and summary[0].startswith(
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    records = re.findall(r"rollback report (\{[^\n]*\})", output)
    require(len(records) == 1)
    report = json.loads(records[0])
    require((report["ce"], report["ce_revision"]) == VERSION)
    require(report["lost_logical_writes"] == 0)
    clocks = {key: report[key] for key in ["before_write_ms", "freeze_to_verified_ce_ms"]}
    require(all(type(value) is int and value >= 0 for value in clocks.values()))
    return dict(clocks, passed=1, skipped=0, lost=0,
                evidence_sha256=hashlib.sha256(records[0].encode()).hexdigest())


def exercise(scenario):
    start = time.monotonic()
    with disposable(peer=scenario == "expanded") as env:
        output = run("cargo", "test", "--locked", "--test", "server", "--", "--ignored",
                     "--exact", CASES[scenario], "--nocapture", env=env, timeout=1200)
        result = evidence(output)
    result["elapsed_ms"] = int(1000 * (time.monotonic() - start))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=CASES)
    try:
        exercise(parser.parse_args().scenario)
    except Exception:
        # Never pass fixture output, endpoint details or credentials to CI logs.
        sys.exit("Isolated CE rollback failed. Missing evidence or cleanup blocks release.")
