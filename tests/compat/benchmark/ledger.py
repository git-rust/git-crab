"""Versioned private evidence for paired benchmark drivers. No verdict is trusted here."""
import argparse
from collections import Counter
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[3]
CE = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
IMAGE_SHA256 = "926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba"
LEGS = ("A", "B", "C", "converted_forward", "converted_reverse", "rollback")
SIDES = ("reference", "candidate")
OUTCOMES = ("observed", "blocked", "skipped", "missing", "invalid_oracle", "lab_error", "flaky")
DRIVERS = ("db_swap", "e8_direct", "e8_converted", "browser", "qa", "contract", "capacity", "git")
KINDS = ("read", "write", "readback", "effect", "transfer", "measurement")
RUN_HASHES = ("plan_sha256", "scope_sha256", "profile_sha256", "binary_sha256",
              "image_sha256", "machine_sha256", "config_sha256", "fixture_sha256")
COLUMNS = ("run_id", "case_id", "leg", "attempt", "step", "side", "state", "artifact_sha256")
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def require(condition, error):
    if not condition:
        raise ValueError(error)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode(raw):
    value = json.loads(raw, object_pairs_hook=unique)
    encode(value)  # Reject non-finite numbers, including an overflowing exponent.
    return value


def fields(obj, keys):
    require(isinstance(obj, dict) and obj.keys() == set(keys), "unexpected record shape")


def token(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value), "invalid alias")


def hexadecimal(value, size=64):
    require(isinstance(value, str) and len(value) == size and re.fullmatch("[0-9a-f]+", value),
            "invalid digest or revision")


def validate_run(run, scope, profile):
    fields(run, (*RUN_HASHES, "version", "run_id", "ce_sha", "gitcrab_sha", "driver_sha",
                 "source_dirty", "runtime", "clock", "fixture_seed"))
    require(type(run["version"]) is int and run["version"] == 1, "unsupported ledger version")
    require(run["source_dirty"] is False, "dirty or unidentified build")
    require(run["image_sha256"] == IMAGE_SHA256, "unexpected CE image")
    for field in ("gitcrab_sha", "driver_sha"):
        hexadecimal(run[field], 40)
    for field in RUN_HASHES:
        hexadecimal(run[field])
    for field in ("run_id", "runtime", "clock", "fixture_seed"):
        token(run[field])
    require(isinstance(scope, dict) and type(scope.get("format_version")) is int
            and scope["format_version"] == 1 and scope.get("ce_version") == "19.6.2"
            and scope.get("ce_sha") == run["ce_sha"] == CE
            and scope.get("gitcrab_sha") == run["gitcrab_sha"]
            and scope.get("plan_sha256") == run["plan_sha256"]
            and type(scope.get("approved")) is bool and isinstance(scope.get("blockers"), dict)
            and scope["approved"] == (not scope["blockers"])
            and type(scope.get("behavioral_passes")) is int and scope["behavioral_passes"] == 0, "inconsistent scope")
    require(run["scope_sha256"] == digest(encode(scope))
            and run["profile_sha256"] == digest(encode(profile)), "scope or profile changed")


def check_inventory(directory, profile):
    """Check the external F01 inventory before using its scope for a full claim."""
    scope = decode(read_file(directory, "scope.lock.json"))
    path = directory / "inventory.jsonl"
    require(path.is_file() and not path.is_symlink(), "invalid inventory")
    # Validate the profile before looking up its keys in the pinned inventory.
    for _ in plan_steps(profile):
        pass
    planned = {case["case_id"]: case for case in profile}
    selected = set()
    counts = Counter()
    seen = set()
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for line in stream:
            checksum.update(line)
            row = decode(line)
            key = row["kind"], row["id"]
            require(key not in seen, "duplicate inventory key")
            seen.add(key)
            counts[key[0]] += 1
            if row["exclusion"] is not None or row.get("disposition") in ("support", "linked"):
                continue
            if scope["approved"]:
                require(row.get("disposition") == "required" and row["scenario_ids"]
                        and row["required_legs"], "unmapped approved scope")
            for name in row["scenario_ids"]:
                if scope["approved"]:
                    require(name in planned, "incomplete full profile")
                if name in planned:
                    require(set(row["required_legs"]) <= set(planned[name]["legs"]),
                            "profile omits mandatory leg")
                    selected.add(name)
    require(seen and dict(counts) == scope["counts"] and checksum.hexdigest() == scope["plan_sha256"],
            "inventory does not match scope")
    if scope["approved"]:
        require(selected == set(planned), "unbound case in full profile")
    return scope


def plan_steps(profile):
    """Expand the mandatory steps independently of the records that arrived."""
    require(isinstance(profile, list) and profile, "empty workload profile")
    cases = set()
    for case in profile:
        fields(case, ("case_id", "role", "data_state", "config", "domain", "driver", "client",
                      "legs", "steps"))
        for name in ("case_id", "role", "data_state", "config", "domain", "client"):
            token(case[name])
        key = case["case_id"]
        require(key not in cases, "duplicate case")
        cases.add(key)
        require(case["driver"] in DRIVERS, "unknown driver")
        legs = case["legs"]
        require(isinstance(legs, list) and legs and all(leg in LEGS for leg in legs)
                and len(set(legs)) == len(legs), "invalid or duplicate leg")
        require(isinstance(case["steps"], list) and case["steps"], "empty steps")
        for leg in legs:
            seen = set()
            for step in case["steps"]:
                fields(step, ("id", "kind"))
                token(step["id"])
                require(step["id"] not in seen and step["kind"] in KINDS, "invalid or duplicate step")
                seen.add(step["id"])
                yield key, leg, step["id"]


def validate_events(run, profile, events):
    expected = set(plan_steps(profile))
    require(isinstance(events, list), "invalid observations")
    attempts = {}
    records = set()
    for row in events:
        fields(row, COLUMNS)
        for key in ("case_id", "step", "leg", "side"):
            token(row[key])
        target = (row["case_id"], row["leg"])
        point = (*target, row["step"])
        require(row["run_id"] == run["run_id"] and point in expected
                and row["side"] in SIDES and row["state"] in OUTCOMES, "orphan or invalid observation")
        attempt = row["attempt"]
        require(type(attempt) is int and attempt >= 1, "invalid attempt")
        attempts.setdefault(target, set()).add(attempt)
        hexadecimal(row["artifact_sha256"])
        item = (*point, row["side"], attempt)
        require(item not in records, "duplicate observation")
        records.add(item)
    for case, leg, step in expected:
        numbers = attempts.get((case, leg), set())
        require(numbers and max(numbers) == len(numbers), "missing leg or attempt")
        for attempt in numbers:
            for side in SIDES:
                require((case, leg, step, side, attempt) in records, "missing observation")


def as_csv(events):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(events)
    return stream.getvalue().encode()


def from_csv(raw):
    reader = csv.DictReader(io.StringIO(raw.decode(), newline=""))
    require(reader.fieldnames == list(COLUMNS), "unexpected index header")
    rows = list(reader)
    for row in rows:
        fields(row, COLUMNS)
        require(isinstance(row["attempt"], str) and row["attempt"].isdigit(), "invalid attempt")
        row["attempt"] = int(row["attempt"])
    return rows


def validate_payloads(profile, observations):
    """Validate transfer and timing evidence without interpreting application behavior."""
    steps = {(case["case_id"], step["id"]): step["kind"]
             for case in profile for step in case["steps"]}
    for event, data in observations:
        require(isinstance(data, dict) and data, "missing observation body")
        if event["state"] != "observed":
            continue
        kind = steps[event["case_id"], event["step"]]
        if kind == "transfer":
            fields(data, ("origin", "checkpoint_sha256", "copy_sha256", "stage", "confirmed"))
            require(data["origin"] in ("ce", "gitcrab") and type(data["confirmed"]) is bool,
                    "invalid transfer")
            token(data["stage"])
            hexadecimal(data["checkpoint_sha256"])
            hexadecimal(data["copy_sha256"])
            if event["leg"] in ("B", "converted_forward"):
                require(data["origin"] == "ce", "expected CE origin")
            if event["leg"] in ("C", "converted_reverse"):
                require(data["origin"] == "gitcrab", "expected GitCrab origin")
        elif kind == "measurement":
            fields(data, ("operation", "start_ns", "duration_ns", "completed", "warmup"))
            token(data["operation"])
            require(type(data["start_ns"]) is int and data["start_ns"] >= 0
                    and type(data["duration_ns"]) is int and data["duration_ns"] > 0
                    and type(data["completed"]) is bool and type(data["warmup"]) is bool,
                    "invalid timing measurement")


def bind(run, event, observation):
    """Bind each private observation to the run, including client and fixture via profile."""
    fields(event, COLUMNS[:-1])
    return encode({"run_sha256": digest(encode(run)), "event": event, "observation": observation})


def seal(directory, run, scope, profile, observations):
    """Write once. The trusted caller retains the returned receipt outside the bundle."""
    validate_run(run, scope, profile)
    root = Path(directory)
    require(not root.resolve().is_relative_to(ROOT), "store evidence outside the checkout")
    root.mkdir(mode=0o700, exist_ok=False)
    store = root / "artifacts"
    store.mkdir(mode=0o700)
    events = []
    observations = list(observations)
    for event, observation in observations:
        require(isinstance(observation, dict) and observation, "empty primary observation")
        raw = bind(run, event, observation)
        key = digest(raw)
        events.append(dict(event, artifact_sha256=key))
        (store / key).write_bytes(raw)
    validate_events(run, profile, events)
    validate_payloads(profile, observations)
    files = {"run.json": encode(run), "scope.json": encode(scope), "profile.json": encode(profile),
             "events.json": encode(events), "events.csv": as_csv(events)}
    for name, raw in files.items():
        (root / name).write_bytes(raw)
    receipt = encode({name: digest(raw) for name, raw in files.items()})
    # Interrupted runs have no usable receipt. Do not retry in an old directory.
    (root / "receipt.json").write_bytes(receipt)
    return digest(receipt)


def read_file(root, name):
    path = root / name
    require(not path.is_symlink() and path.is_file(), "missing or indirect evidence")
    return path.read_bytes()


def verify(directory, receipt):
    """Rebuild the observation stream without accepting any saved success flags."""
    hexadecimal(receipt)
    root = Path(directory)
    require(not root.is_symlink() and not (root / "artifacts").is_symlink(), "indirect evidence")
    raw = read_file(root, "receipt.json")
    require(digest(raw) == receipt, "unexpected receipt")
    index = decode(raw)
    fields(index, ("run.json", "scope.json", "profile.json", "events.json", "events.csv"))
    files = {}
    for name, expected in index.items():
        raw = read_file(root, name)
        require(digest(raw) == expected, "changed ledger file")
        files[name] = from_csv(raw) if name.endswith(".csv") else decode(raw)
    run, scope, profile = (files[name + ".json"] for name in ("run", "scope", "profile"))
    validate_run(run, scope, profile)
    events = files["events.json"]
    validate_events(run, profile, events)
    require(encode(events) == encode(files["events.csv"]), "CSV disagrees with JSON")
    observations = []
    for row in events:
        event = row.copy()
        key = event.pop("artifact_sha256")
        raw = read_file(root / "artifacts", key)
        require(digest(raw) == key, "changed observation")
        obj = decode(raw)
        fields(obj, ("event", "run_sha256", "observation"))
        require(isinstance(obj["observation"], dict) and obj["observation"], "empty primary observation")
        require(bind(run, event, obj["observation"]) == raw, "observation has another origin")
        observations.append((event, obj["observation"]))
    validate_payloads(profile, observations)
    return run, scope, profile, observations


def summary(directory, receipt):
    run, scope, profile, observations = verify(directory, receipt)
    # No raw strings from the fixture, run name, requests or error diagnostics.
    return {"version": 1, "ce_sha": CE, "gitcrab_sha": run["gitcrab_sha"], "receipt": receipt,
            "scope_approved": scope["approved"], "cases": len(profile),
            "observations": {state: sum(event["state"] == state for event, _ in observations)
                             for state in OUTCOMES}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--receipt", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(summary(args.directory, args.receipt), sort_keys=True))
    except (ValueError, OSError, TypeError, RecursionError):
        print("Invalid or incomplete evidence bundle", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
