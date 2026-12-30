"""Offline comparison of disposable DB swap observations. No network access."""
from datetime import date
import json
from pathlib import Path
import re


TARGETS = {
    "ce": "GitLab CE",
    "rust": "GitCrab",
    "B": "GitCrab on CE data",
    "C": "CE on GitCrab data",
}
PAIRS = {"seed": ("ce", "rust"), "replay": ("B", "C")}
REST_CASES = frozenset(json.loads(Path(__file__).with_name("rest-cases.json").read_text()))
PRIVATE = re.compile(
    r"(^|_)(emails?|password|passwd|secret|tokens?|credentials?|cookie|authorization|"
    r"key|fingerprint|fingerprint_sha256|username|avatar_url|author_name|committer_name|"
    r"first_name|last_name|full_name|phone|address|bio|linkedin|twitter|"
    r"discord|skype|github|website_url|organization|work_information|local_time|"
    r"ips?|extern_uid|external_uid|saml_provider_id)$"
)
VOLATILE = re.compile(r"(^|_)(i?ids?|shas?|oids?|at|last_activity_on)$")
CREDENTIAL = re.compile(
    r"(?i)\b(?:glpat-|glrt-|glcbt-|fg_)[\w-]+|"
    r"\b(?:authorization\s*[:=]\s*)?(?:bearer|basic)\s+\S+|"
    r"(?<=://)[^/\s@]+@|"
    r"(?:token|password|secret|cookie|authorization)\s*[=:]\s*\S+|"
    r"[\w.+%-]+@[\w.-]+"
)
HASH = re.compile(r"\b[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\b")
URL_ID = re.compile(r"(/(?:projects|users|groups|issues|work_items|merge_requests|milestones|"
                    r"snippets|pipelines|jobs|notes|uploads)/)\d+(?=[/?#.]|$)")


def _clean(text):
    return CREDENTIAL.sub("<redacted>", text)


def normalize(value, base):
    """Keep JSON structure, types and array order. Scrub only synthetic responses."""
    def visit(item, field="", private=False):
        if isinstance(item, dict):
            user = "username" in item or "email" in item or field in {
                "user", "author", "owner", "assignee", "assignees", "reviewers", "merged_by"
            }
            result = {}
            for key, child in sorted(item.items()):
                name = key.lower().replace("-", "_")
                hide = private or PRIVATE.search(name) or (user and name in {
                    "name", "web_url", "path", "location", "job_title", "pronouns"
                })
                result[key] = visit(child, name, hide)
            return result
        if isinstance(item, list):
            return [visit(child, field, private) for child in item]
        if item is None:
            return None
        # A requested expiry is a calendar date, unlike generated timestamps.
        # Only retain the canonical date, never arbitrary response text.
        if not private and field == "expires_at" and isinstance(item, str):
            try:
                if date.fromisoformat(item).isoformat() == item:
                    return item
            except ValueError:
                return "<dynamic>"
        if private or VOLATILE.search(field):
            if isinstance(item, str):
                return "<redacted>" if private else "<dynamic>"
            return type(item)()
        if isinstance(item, str):
            if base and base.rstrip("/"):
                item = item.replace(base.rstrip("/"), "<origin>")
            item = re.sub(r"ssh://[^/\s]+/", "ssh://<origin>/", item)
            item = re.sub(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?", "<origin>", item)
            item = URL_ID.sub(r"\1<id>", item)
            return HASH.sub("<sha>", _clean(item))
        return item

    return visit(value)


MISSING = object()


def _typed(value):
    if value is MISSING:
        return {"type": "missing"}
    types = {dict: "object", list: "array", str: "string", bool: "boolean",
             int: "integer", float: "number", type(None): "null"}
    return {"type": types[type(value)], "value": value}


def _diff(left, right, path=""):
    """Emit the first differing node on each branch, using RFC 6901 paths."""
    if type(left) is type(right):
        if isinstance(left, dict):
            for key in sorted(left.keys() | right.keys()):
                segment = key.replace("~", "~0").replace("/", "~1")
                yield from _diff(left.get(key, MISSING), right.get(key, MISSING), f"{path}/{segment}")
            return
        if isinstance(left, list):
            for i in range(max(len(left), len(right))):
                yield from _diff(left[i] if i < len(left) else MISSING,
                                 right[i] if i < len(right) else MISSING, f"{path}/{i}")
            return
        if left == right:
            return
    kind = "value" if type(left) is type(right) else "type"
    if left is MISSING or right is MISSING:
        kind = "missing"
    yield {"path": path, "kind": kind, "left": _typed(left), "right": _typed(right)}


def is_response(case):
    return (case.get("kind") == "rest" and type(case.get("status")) is int
            and 100 <= case["status"] <= 599 and "body" in case and isinstance(case.get("headers"), dict))


def _observation(name, case):
    if case is None:
        return {"result": "missing"}, MISSING
    if case.get("kind") == "skip":
        return {"result": "skipped", "reason": _clean(case.get("reason", "unspecified"))}, MISSING
    schema_errors = [_clean(message) for message in case.get("schema_errors", [])]
    ok = case.get("ok") is True and not schema_errors
    payload = {key: case[key] for key in ("kind", "status", "body") if key in case}
    if name in REST_CASES or case.get("kind") == "rest":
        ok = ok and is_response(case)
    elif case.get("kind") not in {"git", "check"}:
        ok = False
    if isinstance(case.get("headers"), dict):
        payload["headers"] = {key.lower(): val for key, val in case["headers"].items()}
    # A second pass also covers headers and callers with unnormalized synthetic data.
    summary = {"result": "passed" if ok else "failed"}
    if "status" in case:
        summary["status"] = case["status"]
    if case.get("reason"):
        summary["reason"] = _clean(case["reason"])
    if schema_errors:
        summary["schema_errors"] = schema_errors
    return summary, normalize(payload, "")


def copy_error(label, witness):
    """Check the database origin and the cold Git copy before crediting replay."""
    if not isinstance(witness, dict) or not witness:
        return "Missing or malformed copy witness"
    if witness.get("git_contents_equal") is not True:
        return "Git copy not confirmed by git_contents_equal"
    for field in ("git_head_files", "tables", "projects", "issues", "merge_requests"):
        value = witness.get(field)
        if type(value) is not int or value <= 0:
            return f"Expected positive integer {field} in copy witness"

    from_ce = label == "B"
    id_type, has_ledger = ("bigint", False) if from_ce else ("uuid", True)
    if witness.get("project_id_type") != id_type:
        return f"Expected project_id_type {id_type} in copy witness"
    if witness.get("sqlx_table_before") is not has_ledger:
        return "Wrong or missing sqlx_table_before for copy origin"
    foreign = "source_postgres" if from_ce else "sqlx_table_after"
    if foreign in witness:
        return f"Unexpected {foreign} for copy origin"
    if from_ce and type(witness.get("sqlx_table_after")) is not bool:
        return "Expected boolean sqlx_table_after in copy witness"
    versions = ("postgres",) if from_ce else ("postgres", "source_postgres")
    for field in versions:
        version = witness.get(field)
        if not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]{4,5}", version):
            return f"Expected PostgreSQL version string in {field}"
    return None


def _pair(phase, runs, expected, differences):
    left, right = PAIRS[phase]
    a, b = runs.get(left, {}), runs.get(right, {})
    counts = dict(passed=0, failed=0, skipped=0, missing=0, blocked=0)
    cases = {}
    eligible = {label for label, run in ((left, a), (right, b))
                if run.get("started") is True
                and (phase != "replay" or not copy_error(label, run.get("witness")))}
    ready = len(eligible) == 2
    for name in sorted(set(expected) | a.get("cases", {}).keys() | b.get("cases", {}).keys()):
        record = {}
        values = []
        for label, run in ((left, a), (right, b)):
            if label in eligible:
                record[label], value = _observation(name, run.get("cases", {}).get(name))
                values.append(value)
            else:
                record[label] = {"result": "blocked"}
        outcomes = {record[label]["result"] for label in (left, right)}
        before = len(differences)
        if ready and "skipped" not in outcomes:
            for delta in _diff(*values):
                differences.append({"phase": phase, "case": name, **delta})
        record["differences"] = len(differences) - before
        if not ready:
            result = "blocked"
        elif "missing" in outcomes:
            result = "missing"
        elif "skipped" in outcomes:
            result = "skipped"
        elif "failed" in outcomes or record["differences"]:
            result = "failed"
        else:
            result = "passed"
        counts[result] += 1
        cases[name] = {**record, "result": result}
    return {"left": left, "right": right, "ready": ready, "counts": counts, "cases": cases,
            "passed": ready and bool(cases) and counts["passed"] == len(cases)}


def _preparation(run):
    cases = run.get("cases", {})
    early = cases.get("mr.read", {}).get("body")
    late = cases.get("mr.repeat", {}).get("body")
    if not isinstance(early, dict) or not isinstance(late, dict):
        return []
    # Only flag preparation fields. The requests use different actors and
    # a write in between, so a change in user-specific state is expected.
    if early.get("detailed_merge_status") != "preparing":
        return []
    fields = ("changes_count", "prepared_at", "diff_refs", "merge_status", "detailed_merge_status")
    return [k for k in fields if early.get(k) != late.get(k)]


def active_record_confirmed(run):
    return run.get("probes") == {"read": ["transaction completed"], "write": ["transaction completed"]}


def _run(run, phase):
    started = run.get("started")
    startup = "started" if started is True else "startup failed" if started is False else "blocked"
    counts = dict(passed=0, failed=0, skipped=0)
    if started is True:
        for name, case in run.get("cases", {}).items():
            counts[_observation(name, case)[0]["result"]] += 1
    errors = [_clean(error) for error in run.get("errors", [])]
    metrics = run.get("metrics", {}) if started is True else {}
    if run.get("phase", phase) != phase:
        errors.append(f"Expected {phase} evidence")
    if metrics and (metrics.get("samples", 0) <= 0 or metrics.get("failures", 0)):
        errors.append("Incomplete or failed performance samples")
    witness = run.get("witness")
    # Copy checks and isolated database probes can precede application startup.
    # They never count as completed workload assertions.
    return {"startup": startup, "counts": counts, "metrics": metrics, "errors": errors,
            "witness": normalize(witness, "") if isinstance(witness, dict) else {},
            "mr_preparation": _preparation(run),
            "upstream_checks": sum("upstream_schema" in c for c in run.get("cases", {}).values()),
            "probes": {op: [_clean(message) for message in messages]
                       for op, messages in (run.get("probes") or {}).items()}}


def _fixes(runs, pairs, differences):
    for name, run in runs.items():
        target = TARGETS[name]
        if run["startup"] == "startup failed":
            yield f"Resolve the startup error for {target} and retry on a fresh copy."
        elif run["startup"] == "blocked":
            yield f"Collect startup and workload evidence for {target}."
        elif run["errors"]:
            yield f"Resolve the recorded errors on {target}."
        if run["counts"]["failed"]:
            yield f"Review failed scenario assertions on {target}."
    for phase, pair in pairs.items():
        if pair["counts"]["missing"] or pair["counts"]["skipped"]:
            yield f"Complete skipped and missing cases in {phase}."
        if pair["ready"] and not pair["cases"]:
            yield f"Run the {phase} workload on both targets."
    seen = set()
    for delta in differences:
        key = (delta["phase"], delta["case"])
        if key not in seen and delta["path"]:
            seen.add(key)
            yield f"Reconcile {key[0]} / {key[1]} starting at {delta['path']}."


def _cell(value):
    if isinstance(value, float):
        value = f"{value:.2f}"
    return str(value).replace("|", r"\|").replace("\n", " ").replace("<", "&lt;")


def _literal(text):
    # JSON values may themselves contain pipes, markup or backticks.
    fence = "`" * (1 + max(map(len, re.findall(r"`+", text)), default=0))
    return fence + " " + text.replace("|", r"\|") + " " + fence


def _formatted(kind, value):
    if kind in ("missing", "null"):
        return kind
    if kind in ("array", "object") and len(value) > 120:
        value = value[:120] + "…"
    return f"{kind} {_literal(value)}"


def _appendix(differences):
    if not differences:
        return
    yield "\n## Appendix of response differences\n"
    yield ("Rows group cases with identical JSON Pointers and typed values. "
           "An empty pointer (`\"\"`) refers to the entire case. "
           "Only long objects and arrays are shortened. See `diff.json` for their full values.")
    for phase, (left, right) in PAIRS.items():
        rows = {}
        for delta in differences:
            if delta["phase"] != phase:
                continue
            values = tuple((side["type"], json.dumps(side.get("value"), ensure_ascii=False,
                                                     sort_keys=True, separators=(",", ":")))
                           for side in (delta["left"], delta["right"]))
            rows.setdefault((delta["path"], *values), []).append(delta["case"])
        if not rows:
            continue
        yield f"\n### {phase.capitalize()} differences\n"
        yield f"| Cases | JSON Pointer | {left} | {right} |"
        yield "|---|---|---|---|"
        for (path, a, b), names in sorted(rows.items()):
            pointer = _literal(path or '""')
            yield f"| {_cell(', '.join(names))} | {pointer} | {_formatted(*a)} | {_formatted(*b)} |"


def _diagnostics(runs):
    if any(run["upstream_checks"] for run in runs.values()):
        yield "\nUpstream JSON Schema checks performed per target — " + ", ".join(
            f"{k} {v['upstream_checks']}" for k, v in runs.items()) + "."
    for label, run in runs.items():
        if run["mr_preparation"]:
            yield f"\n**{label} MR preparation.** The first read reported `preparing`. " \
                  "The following fields changed by the later read after note creation and reopening. " \
                  + ", ".join(f"`{k}`" for k in run["mr_preparation"]) + \
                  ". Treat the early schema result and these timing-sensitive differences as provisional."
    copies = {label: run["witness"] for label, run in runs.items() if run["witness"]}
    if copies:
        yield "\n## Database copies\n"
        yield "| Field | " + " | ".join(copies) + " |"
        yield "|---|" + "---|" * len(copies)
        for field in sorted(set().union(*copies.values())):
            values = " | ".join(_cell(copy.get(field, "—")) for copy in copies.values())
            yield f"| {_cell(field)} | {values} |"
    if any(run["probes"] for run in runs.values()):
        yield "\n## ActiveRecord probes\n"
        yield ("These diagnostic transactions run separately from the application. "
               "Successful writes roll back. The results do not count toward replay coverage.")
        yield "\n| Target | Operation | Diagnostic result |"
        yield "|---|---|---|"
        for label, run in runs.items():
            for operation, messages in sorted(run["probes"].items()):
                message = ", ".join(messages) or "No result recorded"
                yield f"| {label} | {_cell(operation)} | {_cell(message)} |"


def _markdown(result):
    totals = result["totals"]
    blocked = [phase for phase, pair in result["pairs"].items() if not pair["ready"]]
    if blocked:
        verdict = " and ".join(blocked).capitalize() + " blocked"
    elif result["passed"]:
        verdict = "Recorded cases passed"
    elif totals["failed"]:
        verdict = "Compatibility checks failed"
    else:
        verdict = "Compatibility unverified"
    yield "# Direct database swap"
    yield f"\n**{verdict}.** GitCrab `{result['gitcrab']}` and GitLab CE {result['version']} `{result['ce']}`."
    evaluated = totals["passed"] + totals["failed"]
    if evaluated:
        yield f"\nPaired contracts evaluated **{evaluated}** · Failures **{totals['failed']}**"
    else:
        yield "\nNo paired contracts were evaluated."
    yield (f"\nStartup failures **{totals['startup_failed']}** · "
           f"Targets without startup evidence **{totals['startup_blocked']}**")
    if "binary_sha256" in result:
        yield f"\nGitCrab executable SHA-256 `{result['binary_sha256']}`, source changes `{result['source_dirty']}`."
        yield f"\nReference image `{result['image']}`. JSON checks use {result['schemas']}."
        yield "\nA compares two fresh installations. B starts GitCrab on the frozen CE copy. " \
              "C starts the CE web stack on a separate GitCrab copy. D summarizes these observations."
    yield "\n## Workload checks by target\n"
    yield "| Target | Startup | Executed | Passed | Failed | Skipped | Errors |"
    yield "|---|---|---:|---:|---:|---:|---:|"
    for label, run in result["runs"].items():
        counts = run["counts"]
        observed = "— | — | — | —"
        if run["startup"] == "started":
            executed = counts["passed"] + counts["failed"]
            observed = f"{executed} | {counts['passed']} | {counts['failed']} | {counts['skipped']}"
        yield f"| {label} · {TARGETS[label]} | {run['startup']} | {observed} | {len(run['errors'])} |"
    yield from _diagnostics(result["runs"])
    yield "\n## Paired contracts\n"
    yield ("Each case counts once. A failed assertion or a response difference fails a paired case. "
           "Skipped, missing and blocked cases prevent a pass. If a target cannot start, "
           "only its peer's individual results are available.")
    yield "\n| Phase | Pairing | Passed | Failed | Skipped | Missing | Blocked cases |"
    yield "|---|---|---:|---:|---:|---:|---:|"
    for phase, pair in result["pairs"].items():
        counts = pair["counts"]
        if not pair["ready"]:
            blocked = counts["blocked"] or "—"
            yield f"| {phase} | blocked | — | — | — | — | {blocked} |"
        else:
            state = "evaluated" if pair["cases"] else "no cases"
            yield (f"| {phase} | {state} | {counts['passed']} | {counts['failed']} | "
                   f"{counts['skipped']} | {counts['missing']} | {counts['blocked']} |")
    yield (f"\n`diff.json` contains {len(result['differences'])} differing paths. "
           "IDs, timestamps, local origins, hashes and sensitive fields are normalized.")
    for phase, pair in result["pairs"].items():
        left, right = pair["left"], pair["right"]
        yield f"\n### {phase.capitalize()}\n"
        if not pair["ready"]:
            unavailable = [label for label in (left, right) if result["runs"][label]["startup"] != "started"]
            if unavailable:
                yield f"Comparison blocked by unavailable targets ({', '.join(unavailable)}).\n"
            else:
                yield "Comparison blocked by unverified copies. See Errors.\n"
        if not pair["cases"]:
            yield "No paired cases recorded."
            continue
        yield f"| Case | {left} | {right} | Result | Differences |"
        yield "|---|---|---|---|---:|"
        for name, case in pair["cases"].items():
            columns = []
            for side in (left, right):
                outcome = case[side]
                summary = " ".join(_cell(outcome[key]) for key in ("result", "status", "reason")
                                   if key in outcome)
                if outcome.get("schema_errors"):
                    summary += " · Schema errors " + ", ".join(map(_cell, outcome["schema_errors"]))
                columns.append(summary)
            delta = case["differences"] if case["result"] not in ("blocked", "skipped") else "—"
            yield f"| {_cell(name)} | {columns[0]} | {columns[1]} | {case['result']} | {delta} |"
    yield "\n## Measurements\n"
    yield "Compare only successful runs with equal workloads and measurement scopes."
    yield "\n| Metric | ce | rust | B | C |"
    yield "|---|---|---|---|---|"
    metrics = [run["metrics"] for run in result["runs"].values()]
    for key in sorted(set().union(*metrics)):
        values = " | ".join(_cell(metric.get(key, "—")) for metric in metrics)
        yield f"| {_cell(key)} | {values} |"
    yield "\n## Errors\n"
    errors = [f"- {label} — {_cell(error)}" for label, run in result["runs"].items()
              for error in run["errors"]]
    yield from errors or ["No additional error messages recorded."]
    yield "\n## Next fixes\n"
    yield from [f"- {_cell(fix)}" for fix in result["next_fixes"]] or ["No observed differences."]
    yield from _appendix(result["differences"])


def report(data, outdir):
    """Write the human and machine reports and return the latter as a dictionary."""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    differences = []
    raw = data["runs"]
    runs = {label: _run(raw.get(label, {}), phase) for phase, labels in PAIRS.items() for label in labels}
    for label in PAIRS["replay"]:
        if runs[label]["startup"] == "started" and (reason := copy_error(label, raw[label].get("witness"))):
            runs[label]["errors"].append(reason)
    if runs["C"]["startup"] == "started" and not active_record_confirmed(raw["C"]):
        runs["C"]["errors"].append("ActiveRecord read and write probes must both complete")
    pairs = {phase: _pair(phase, raw, data.get("expected", {}).get(phase, []), differences)
             for phase in PAIRS}
    totals = {key: sum(pair["counts"][key] for pair in pairs.values())
              for key in ("passed", "failed", "skipped", "missing", "blocked")}
    totals["startup_failed"] = sum(run["startup"] == "startup failed" for run in runs.values())
    totals["startup_blocked"] = sum(run["startup"] == "blocked" for run in runs.values())
    result = {key: data[key] for key in ("gitcrab", "ce", "version")}
    result.update({k: data[k] for k in ("image", "binary_sha256", "source_dirty", "schemas") if k in data})
    result.update(runs=runs, pairs=pairs, totals=totals, differences=differences,
                  passed=all(pair["passed"] for pair in pairs.values())
                  and not any(run["errors"] for run in runs.values()),
                  next_fixes=list(_fixes(runs, pairs, differences)))
    (outdir / "diff.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    (outdir / "compat_report.md").write_text("\n".join(_markdown(result)) + "\n", encoding="utf-8")
    return result
