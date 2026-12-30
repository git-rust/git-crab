"""Reconcile sanitized GitLab QA shard records with the pinned CE inventory."""
from collections import Counter
import hashlib
from html import escape
import json
import math
from pathlib import Path
from xml.etree import ElementTree as ET

if __package__:
    from .runner import REASONS as RSPEC_REASONS
else:
    from runner import REASONS as RSPEC_REASONS


FIXTURE = Path(__file__).resolve().parents[2] / "tests/fixtures/ce-19.6.2/ce-qa-19.6.2.json"
TARGETS = ("gitlab", "gitcrab")
STATES = ("passed", "failed", "pending", "skipped", "setup_error", "blocked", "not_run", "timeout")
STAGES = {"plan", "setup", "dependencies", "browser", "runner", "scenario", "rspec", "example", "teardown", "collect"}
REASONS = {
    **RSPEC_REASONS,
    "setup_error": RSPEC_REASONS["failed"] | {
        "setup_failed", "runner_failed", "invalid_result", "unavailable_service", "cleanup_failed",
        "bundle_unavailable", "invalid_arguments", "authentication_failed",
    },
    "blocked": {"unavailable_service", "unsupported_profile"},
    "not_run": {"missing_result"},
    "timeout": {"timeout"},
}
FIELDS = ("id", "title", "path", "category", "profile", "services", "scenario", "reason")


def validate_record(record: dict, case: dict) -> None:
    if type(record) is not dict or record.keys() != {"id", "status", "started", "duration", "stage", "reason"}:
        raise ValueError("invalid result fields")
    status, stage, reason = record["status"], record["stage"], record["reason"]
    started, seconds = record["started"], record["duration"]
    if (record["id"] != case["id"] or status not in STATES or type(started) is not bool
            or type(seconds) not in (int, float) or not 0 <= seconds <= 86400
            or not isinstance(reason, str) or not isinstance(stage, str)
            or (case["reason"] and status not in ("blocked", "not_run", "setup_error"))
            or (status in ("passed", "failed") and not started)
            or (status in ("blocked", "not_run") and started)):
        raise ValueError("invalid result")
    if status == "passed":
        if reason or stage not in ("", "rspec", "example"):
            raise ValueError("unverified pass")
    elif stage not in STAGES or not reason or not (
            reason in REASONS[status] or (status == "blocked" and reason == case["reason"])):
        raise ValueError("invalid failure code")


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def collect(inputs, cases, selected, targets, seed, browser, retry_failed, problems):
    seen = {}
    for path in sorted(inputs.rglob("result-*.json")):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
                raise ValueError
            shard = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
            if (not isinstance(shard, dict) or shard.keys() != {"target", "seed", "browser", "attempt", "records"}
                    or shard["target"] not in targets or type(shard["seed"]) is not int or shard["seed"] != seed
                    or shard["browser"] != browser or type(shard["attempt"]) is not int
                    or shard["attempt"] not in ((1, 2) if retry_failed else (1,))
                    or not isinstance(shard["records"], list) or not shard["records"]):
                raise ValueError
        except (ValueError, RecursionError, OSError):
            problems["invalid_shard"] += 1
            continue
        for record in shard["records"]:
            key = record.get("id") if isinstance(record, dict) else None
            if not isinstance(key, str) or key not in selected:
                problems["unexpected_record"] += 1
                continue
            slot = shard["target"], key, shard["attempt"]
            if slot in seen:
                seen[slot] = None
                problems["duplicate_record"] += 1
                continue
            try:
                validate_record(record, cases[key])
                seen[slot] = record
            except ValueError:
                seen[slot] = None
                problems["invalid_record"] += 1
    return seen


def attempts(seen, target, key, selected, targets, retry_failed, problems):
    def missing(reason):
        return dict(id=key, status="not_run", started=False, duration=0,
                    stage="plan" if reason in ("not_selected", "not_targeted") else "collect", reason=reason)

    if key not in selected or target not in targets:
        return [missing("not_selected" if key not in selected else "not_targeted")]

    def read(number):
        slot = target, key, number
        if slot not in seen:
            problems["missing_first" if number == 1 else "missing_retry"] += 1
            return missing("missing_result")
        return seen[slot] or missing("invalid_result")

    first = read(1)
    if retry_failed and first["status"] == "failed":
        return [first, read(2)]
    if (target, key, 2) in seen:
        problems["unexpected_retry"] += 1
    return [first]


def comparison(row, targets):
    states = [row[t][0]["status"] for t in targets]
    if not row["selected"]:
        return "not_selected"
    if any(status in ("setup_error", "blocked", "not_run", "timeout") for status in states):
        return "infrastructure"
    if any(status in ("skipped", "pending") for status in states):
        return "incomplete"
    if len(targets) < 2:
        return "single_target"
    if states[0] == states[1]:
        return "both_" + states[0]
    return targets[states.index("failed")] + "_failed"


def counts(records):
    statuses = Counter(r["status"] for r in records)
    reasons = Counter(r["reason"] for r in records if r["reason"])
    return dict(started=sum(r["started"] for r in records), seconds=math.fsum(r["duration"] for r in records),
                statuses={s: statuses[s] for s in STATES}, reasons=dict(reasons.most_common()))


def summary(data):
    lines = ["# GitLab CE 19.6.2 E2E", "",
             f"Selected {data['selected']} of {len(data['cases'])} examples. Seed {data['seed']}, browser {data['browser']}.",
             "", "|Target|Attempt|Started|Seconds|" + "|".join(STATES) + "|", "|---" * (4 + len(STATES)) + "|"]
    reasons = []
    for target, attempts in data["totals"].items():
        for label, stats in attempts.items():
            cells = [target, label, stats["started"], f"{stats['seconds']:.3f}", *stats["statuses"].values()]
            lines.append("|" + "|".join(map(str, cells)) + "|")
            for reason, count in stats["reasons"].items():
                reasons.append(f"- {target} {label} · {escape(reason)} · {count}")
    lines.extend(["", "## First attempt", ""])
    lines.extend(f"- {kind} · {count}" for kind, count in data["comparisons"].items())
    lines.extend(["", f"Flaky examples · {data['flaky']}. A retry never replaces a first result."])
    for heading, items in (("Affected examples by reason", reasons), ("Collection errors", [
            f"- {problem} · {count}" for problem, count in data["problems"].items()])):
        if items:
            lines.extend(["", "## " + heading, "", *items])
    return "\n".join(lines) + "\n"


def describe(row):
    cells = [row["id"], row["title"], row["path"], row["category"], row["profile"], row["scenario"],
             ", ".join(row["services"]), row["reason"]]
    for target in TARGETS:
        cells.append(" / ".join(
            f"{i}. {r['status']} started={r['started']} {r['duration']}s {r['stage']} {r['reason']}".rstrip()
            for i, r in enumerate(row[target], 1)))
    return [*cells, row["comparison"], ", ".join(row["flaky"])]


def write_reports(output, data):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    overview = summary(data)
    (output / "summary.md").write_text(overview, encoding="utf-8")
    columns = ["RSpec ID", "Title", "Spec", "Category", "Profile", "Scenario", "Services", "Prerequisite",
               "GitLab", "GitCrab", "First result", "Flaky"]
    markdown = [overview, "|".join(columns), "|".join("---" for _ in columns)]
    html = ['<!doctype html><meta charset="utf-8"><title>GitLab CE 19.6.2 E2E</title>',
            '<style>body{font:14px system-ui}table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:6px;'
            'overflow-wrap:anywhere;vertical-align:top}th{position:sticky;top:0;background:#eee}</style>',
            f"<pre>{escape(overview)}</pre><table><tr>" + "".join(f"<th>{c}</th>" for c in columns) + "</tr>"]
    for row in data["cases"]:
        cells = [escape(text) for text in describe(row)]
        markdown.append("|".join(c.replace("|", "&#124;").replace("\n", " ") for c in cells))
        html.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    (output / "report.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")
    (output / "report.html").write_text("\n".join(html) + "</table>\n", encoding="utf-8")
    junit(data).write(output / "junit.xml", encoding="utf-8", xml_declaration=True)


def junit(data):
    root = ET.Element("testsuites")
    for target in data["targets"]:
        for i, (label, stats) in enumerate(data["totals"][target].items()):
            suite = ET.SubElement(root, "testsuite", name=f"{target}.{label}", time=str(stats["seconds"]))
            for case in data["cases"]:
                if not case["selected"] or i >= len(case[target]):
                    continue
                r = case[target][i]
                test = ET.SubElement(suite, "testcase", classname=suite.get("name"), file=case["path"],
                                     name=case["id"] + " " + case["title"], time=str(r["duration"]))
                status = r["status"]
                if status != "passed":
                    kind = "failure" if status == "failed" else "skipped" if status in ("pending", "skipped", "blocked") else "error"
                    ET.SubElement(test, kind, type=status, message=r["stage"] + " " + r["reason"])
            suite.set("tests", str(len(suite)))
            for attr, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
                suite.set(attr, str(len(suite.findall("testcase/" + tag))))
    return ET.ElementTree(root)


def report(catalog: list[dict], selected: list[str], targets: list[str], inputs: Path, output: Path, *,
           seed: int, browser: str, retry_failed: bool = False) -> int:
    """Return 0 for complete success, 1 for real failures, 2 for incomplete or invalid evidence."""
    reference = json.loads(FIXTURE.read_bytes())
    if any(not isinstance(row, dict) or not row.keys() >= set(FIELDS)
           or not all(isinstance(row[k], str) for k in FIELDS if k != "services")
           or type(row["services"]) is not list or not all(isinstance(s, str) for s in row["services"])
           for row in catalog):
        return 2
    cases = {row["id"]: {field: row[field] for field in FIELDS} for row in catalog}
    digest = hashlib.sha256(("\n".join(sorted(cases)) + "\n").encode()).hexdigest()
    if (len(cases) != len(catalog) or len(cases) != reference["counts"]["declared"]
            or digest != reference["declaration_ids_sha256"] or type(seed) is not int
            or browser not in ("chrome", "firefox") or type(retry_failed) is not bool):
        return 2
    problems = Counter()
    chosen = set(selected) & cases.keys()
    if not chosen or len(chosen) != len(selected):
        problems["invalid_selection"] += 1
    if not targets or len(set(targets)) != len(targets) or not set(targets) <= set(TARGETS):
        problems["invalid_targets"] += 1
        targets = []
    seen = collect(inputs, cases, chosen, targets, seed, browser, retry_failed, problems)
    rows = []
    for key, row in cases.items():
        row["selected"] = key in chosen
        for target in TARGETS:
            row[target] = attempts(seen, target, key, chosen, targets, retry_failed, problems)
        row["comparison"] = comparison(row, targets)
        row["flaky"] = [t for t in targets if len(row[t]) == 2 and row[t][1]["status"] == "passed"]
        rows.append(row)
    totals = {}
    for target in targets:
        totals[target] = {}
        for i, label in enumerate(("first", "retry")):
            records = [r[target][i] for r in rows if r["selected"] and i < len(r[target])]
            if i == 0 or records:
                totals[target][label] = counts(records)
    selected_rows = [r for r in rows if r["selected"]]
    comparisons = Counter(r["comparison"] for r in selected_rows)
    statuses = {record["status"] for r in selected_rows for target in targets for record in r[target]}
    code = 2 if problems or statuses - {"passed", "failed"} else int("failed" in statuses)
    data = dict(seed=seed, browser=browser, targets=targets, selected=len(chosen), cases=rows, totals=totals,
                comparisons=comparisons, flaky=sum(bool(r["flaky"]) for r in rows), problems=problems, exit=code)
    write_reports(output, data)
    return code
