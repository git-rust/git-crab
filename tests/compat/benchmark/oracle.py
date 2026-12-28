"""Compare a single pinned case, leg and attempt from private JSON observations."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import math
import re
from urllib.parse import urlsplit


TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
LEGS = ("A", "B", "C", "converted_forward", "converted_reverse", "rollback")
FIELDS = {
    "expect": {"value"}, "bind": {"name", "domain"}, "ref": {"name"},
    "clock": {"name"}, "since": {"anchor", "slack_ms"}, "url": {"path"},
}
REQUIRED = {"transport", "fixture_ok", "status", "body", "headers", "effects"}


def binary(data):
    """Project bytes before sealing an observation. Never put bytes in the public diff."""
    return {"length": len(data), "sha256": hashlib.sha256(data).hexdigest()}


class Failure(Exception):
    def __init__(self, path, reason, status=None):
        self.path, self.reason, self.status = path, reason, status


def require(condition, path, reason, status=None):
    if not condition:
        raise Failure(path, reason, status)


def token(value):
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def natural(value):
    return type(value) is int and value >= 0


def valid_rule(path, rule):
    if not isinstance(path, str) or not re.fullmatch(r"(?:/[a-zA-Z0-9_.-]+)+", path):
        return False
    if not isinstance(rule, dict) or not isinstance(rule.get("op"), str):
        return False
    op = rule["op"]
    if op not in FIELDS or rule.keys() != FIELDS[op] | {"op"}:
        return False
    if not all(token(rule[name]) for name in ("name", "domain", "anchor") if name in rule):
        return False
    if op == "since":
        return natural(rule["slack_ms"])
    if op == "url":
        return isinstance(rule["path"], str) and rule["path"].startswith("/")
    return True


def plan(policy):
    require(isinstance(policy, dict) and policy.keys() == {"version", "case_id", "steps"}
            and type(policy["version"]) is int and policy["version"] == 1 and token(policy["case_id"])
            and isinstance(policy["steps"], list) and policy["steps"] and check_json(policy), "", "policy")
    steps = {}
    for step in policy["steps"]:
        require(isinstance(step, dict) and token(step.get("id")) and step["id"] not in steps
                and step.keys() <= {"id", "status", "effects", "fields", "denial", "poll"}
                and natural(step.get("status")) and 200 <= step["status"] < 500
                and natural(step.get("effects")) and isinstance(step.get("fields"), dict)
                and all(valid_rule(k, v) for k, v in step["fields"].items())
                and any(k == "/body" or k.startswith("/body/") for k in step["fields"]),
                "", "step_policy")
        denial = step["status"] >= 400
        require(step.get("denial", False) is denial and
                (not denial or step["fields"].get("/body", {}).get("op") == "expect"), "", "denial_policy")
        if "poll" in step:
            spec = step["poll"]
            require(isinstance(spec, dict) and spec.keys() == {"limit", "timeout_ms"}
                    and all(natural(n) and n > 0 for n in spec.values()), "", "poll_policy")
        steps[step["id"]] = step
    return steps


@dataclass(frozen=True)
class Elapsed:
    precision: int
    microseconds: int
    slack: int


def equal(left, right, path=""):
    """Fail on the first typed difference, including missing members and array positions."""
    require(type(left) is type(right), path, "type")
    if isinstance(left, dict):
        for key in sorted(left.keys() | right.keys()):
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            require(key in left, pointer, "extra")
            require(key in right, pointer, "missing")
            equal(left[key], right[key], pointer)
    elif isinstance(left, list):
        require(len(left) == len(right), path, "length")
        for index, (a, b) in enumerate(zip(left, right)):
            equal(a, b, f"{path}/{index}")
    elif isinstance(left, Elapsed):
        require(left.precision == right.precision, path, "precision")
        require(abs(left.microseconds - right.microseconds) <= left.slack, path, "elapsed")
    else:
        require(left == right, path, "value")


def timestamp(value, path):
    match = isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.(\d{1,6}))?(?:Z|[+-]\d\d:\d\d)", value)
    require(match, path, "timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")), len(match[1] or "")
    except ValueError:
        raise Failure(path, "timestamp") from None


def locate(obj, path):
    for part in path.split("/")[1:]:
        parent, key = obj, part
        if isinstance(parent, list):
            require(re.fullmatch(r"0|[1-9]\d*", part) and int(part) < len(parent), path, "missing")
            key = int(part)
        else:
            require(isinstance(parent, dict) and key in parent, path, "missing")
        obj = parent[key]
    return parent, key, obj


def check_json(value):
    if isinstance(value, dict):
        return all(isinstance(k, str) and check_json(v) for k, v in value.items())
    if isinstance(value, list):
        return all(check_json(v) for v in value)
    return value is None or type(value) in (str, int, bool) or (type(value) is float and math.isfinite(value))


class Projection:
    """Identity and clock bindings persist only within one side of one attempt."""
    def __init__(self, origin, role):
        self.origin = origin
        self.role = role
        self.aliases = {}
        self.clocks = {}
        self.effects = []

    def field(self, value, rule, path):
        op, name = rule["op"], rule.get("name")
        if op == "expect":
            equal(rule["value"], value, path)
        elif op in ("bind", "ref"):
            require((type(value) is int and value > 0) or (isinstance(value, str) and value), path, "identity")
            if op == "bind":
                identity = (rule["domain"], value)
                require(name not in self.aliases and identity not in self.aliases.values(), path, "duplicate_alias")
                self.aliases[name] = identity
            require(name in self.aliases and self.aliases[name][1] == value, path, "identity")
            return type(value).__name__
        elif op == "url":
            def expand(match):
                alias = match[1]
                require(alias in self.aliases, path, "identity")
                return str(self.aliases[alias][1])

            require(isinstance(self.origin, str), path, "origin", "lab_error")
            try:
                origin = urlsplit(self.origin)
                port = origin.port
            except ValueError:
                raise Failure(path, "origin", "lab_error") from None
            require(origin.scheme in ("http", "https") and origin.hostname and origin.username is None
                    and port != 0 and self.origin == origin.scheme + "://" + origin.netloc,
                    path, "origin", "lab_error")
            expected = re.sub(r"\{([a-zA-Z0-9_.-]+)\}", expand, rule["path"])
            require(value == self.origin + expected, path, "url")
            return rule["path"]
        elif op in ("clock", "since"):
            instant, precision = timestamp(value, path)
            if op == "clock":
                require(name not in self.clocks, path, "duplicate_clock")
                self.clocks[name] = instant
                return Elapsed(precision, 0, 0)
            require(rule["anchor"] in self.clocks, path, "unknown_clock")
            delta = instant - self.clocks[rule["anchor"]]
            require(delta.days >= 0, path, "time_order")
            return Elapsed(precision, (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds,
                           rule["slack_ms"] * 1000)
        return value

    def step(self, raw, spec):
        require(isinstance(raw, dict) and raw.get("transport") is True, "", "transport", "lab_error")
        require(raw.get("fixture_ok") is True, "", "fixture",
                "invalid_oracle" if self.role == "reference" else "lab_error")
        require(type(raw.get("status")) is int and raw["status"] == spec["status"], "/status", "status")
        require(REQUIRED <= raw.keys() and check_json(raw), "", "observation")
        obj = deepcopy(raw)
        headers = obj["headers"]
        require(isinstance(headers, dict) and len({k.lower() for k in headers}) == len(headers),
                "/headers", "headers")
        obj["headers"] = {k.lower(): v for k, v in headers.items()}
        events = raw["effects"]
        require(isinstance(events, list) and len(events) == spec["effects"], "/effects", "effect_count")
        equal(self.effects, events[:len(self.effects)], "/effects")
        self.effects = events
        if "poll" in spec:
            poll = obj.pop("poll", None)
            require(isinstance(poll, dict) and poll.keys() == {"elapsed_ms", "done"}
                    and poll["done"] is True, "/poll", "poll_incomplete")
            times = poll["elapsed_ms"]
            require(isinstance(times, list) and 0 < len(times) <= spec["poll"]["limit"]
                    and all(natural(t) for t in times) and times == sorted(times)
                    and times[-1] <= spec["poll"]["timeout_ms"], "/poll", "poll_bounds")
        else:
            require("poll" not in obj, "/poll", "unexpected_poll")
        # A ledger may sort object keys. Bind before resolving sibling references.
        for path, rule in sorted(spec["fields"].items(), key=lambda item: item[1]["op"] not in ("bind", "clock")):
            parent, key, value = locate(obj, path)
            parent[key] = self.field(value, rule, path)
        return obj


def outcome(case_id, leg, attempt, status, step=None, failure=None, fields=()):
    diff = []
    if failure:
        # Only the public policy can introduce field names in diagnostics.
        trusted = set(REQUIRED) | {"poll"}
        for path in fields:
            trusted.update(path.split("/"))
        path = "/".join(k if k in trusted or k == "" else "*" for k in failure.path.split("/"))
        diff.append({"step": step, "path": path, "reason": failure.reason})
    return {"case_id": case_id if token(case_id) else None, "leg": leg if leg in LEGS else None,
            "attempt": attempt if natural(attempt) else None, "status": status, "first_step": step, "diff": diff}


def compare(reference, candidate, policy, *, leg="A", attempt=1, origins=None, probes=None):
    """Validate the entire CE control before classifying a candidate discrepancy."""
    case_id = policy.get("case_id") if isinstance(policy, dict) else None
    status, step, fields = "invalid_oracle", None, ()
    try:
        steps = plan(policy)
        require(leg in LEGS and natural(attempt) and attempt > 0, "", "selector", "lab_error")
        require(leg != "C" or probes == {"read": ["transaction completed"], "write": ["transaction completed"]},
                "", "probes", "lab_error")
        require(origins is None or isinstance(origins, dict), "", "origins", "lab_error")
        control = {}
        for role, data in (("reference", reference), ("candidate", candidate)):
            status = "invalid_oracle" if role == "reference" else "difference"
            require(isinstance(data, dict) and data.keys() <= steps.keys(), "", "coverage", "lab_error")
            project = Projection((origins or {}).get(role), role)
            for step, spec in steps.items():
                fields = spec["fields"]
                require(step in data, "", "coverage", "lab_error")
                observed = project.step(data[step], spec)
                if role == "reference":
                    control[step] = observed
                else:
                    equal(control[step], observed)
            step, fields = None, ()
    except Failure as err:
        return outcome(case_id, leg, attempt, err.status or status, step, err, fields)
    return outcome(case_id, leg, attempt, "match")


def compare_events(observations, policy, *, leg, attempt, origins=None, probes=None):
    """Select one attempt from the (event, observation) pairs returned by ledger.verify."""
    case_id = policy.get("case_id") if isinstance(policy, dict) else None
    try:
        steps = plan(policy)
    except Failure as err:
        return outcome(case_id, leg, attempt, "invalid_oracle", failure=err)
    sides = {"reference": {}, "candidate": {}}
    run = None
    for event, body in observations:
        if (event["case_id"], event["leg"], event["attempt"]) != (case_id, leg, attempt):
            continue
        target = sides.get(event["side"])
        if (target is None or event["step"] in target or not token(event["run_id"])
                or not natural(event["attempt"]) or event["step"] not in steps
                or (run is not None and run != event["run_id"]) or event["state"] != "observed"):
            status = "invalid_oracle" if event["state"] == "invalid_oracle" else "lab_error"
            step = event["step"] if event["step"] in steps else None
            return outcome(case_id, leg, attempt, status, step, Failure("", "ledger_event"))
        run = event["run_id"]
        target[event["step"]] = body
    return compare(sides["reference"], sides["candidate"], policy, leg=leg, attempt=attempt,
                   origins=origins, probes=probes)
