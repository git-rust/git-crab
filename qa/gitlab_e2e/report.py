"""Reconcile sanitized GitLab QA shard records with the pinned CE inventory."""
from collections import Counter
import hashlib
from html import escape
import json
import math
from pathlib import Path
import re
from xml.etree import ElementTree as ET

if __package__:
    from .refresh_catalog import PIN
    from .runner import REASONS as RSPEC_REASONS
else:
    from refresh_catalog import PIN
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


def valid_run(run):
    if (type(run) is not dict or run.get("reference") != PIN
            or not all(isinstance(value, str) for value in run.values())):
        return False
    if run.keys() == {"reference", "local_id"}:
        return bool(re.fullmatch("[0-9a-f]{32}", run["local_id"]))
    return (run.keys() == {"reference", "run_id", "run_attempt", "github_sha"}
            and all(re.fullmatch("[1-9][0-9]{0,19}", run[k]) for k in ("run_id", "run_attempt"))
            and bool(re.fullmatch("[0-9a-f]{40}", run["github_sha"])))


def validate_record(record: dict, case: dict, target: str | None = None) -> None:
    if type(record) is not dict or record.keys() != {"id", "status", "started", "duration", "stage", "reason"}:
        raise ValueError("invalid result fields")
    status, stage, reason = record["status"], record["stage"], record["reason"]
    started, seconds = record["started"], record["duration"]
    storage_blocked = (target == "gitcrab" and case["profile"] == "repository_storage"
                       and case["reason"] in ("", "missing_secondary_storage"))
    if (record["id"] != case["id"] or status not in STATES or type(started) is not bool
            or type(seconds) not in (int, float) or not 0 <= seconds <= 86400
            or not isinstance(reason, str) or not isinstance(stage, str)
            or (reason == "browser_session" and (status, stage) != ("setup_error", "browser"))
            or (case["reason"] and status not in ("blocked", "not_run", "setup_error"))
            or (status in ("passed", "failed") and not started)
            or (status == "failed" and stage not in ("rspec", "example"))
            or (status in ("blocked", "not_run") and started)):
        raise ValueError("invalid result")
    if storage_blocked or reason == "missing_secondary_storage":
        if not storage_blocked or (status, stage, reason) != ("blocked", "plan", "missing_secondary_storage"):
            raise ValueError("invalid secondary storage blocker")
    elif status == "passed":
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


def collect(inputs, cases, shard_by_id, targets, seed, browser, retry_failed, problems, expected_run):
    seen = {}
    partitions = Counter()
    for path in sorted(inputs.rglob("result-*.json")):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
                raise ValueError
            shard = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
            if (not isinstance(shard, dict)
                    or shard.keys() - {"problems"} != {"target", "seed", "browser", "shard", "attempt", "records", "run"}
                    or type(shard["shard"]) is not int or shard["shard"] < 1
                    or not valid_run(shard["run"])
                    or shard["target"] not in targets or type(shard["seed"]) is not int or shard["seed"] != seed
                    or shard["browser"] != browser or type(shard["attempt"]) is not int
                    or shard["attempt"] not in ((1, 2) if retry_failed else (1,))
                    or not isinstance(shard["records"], list) or not shard["records"]):
                raise ValueError
            if "problems" in shard:
                codes = shard["problems"]
                if (not isinstance(codes, list) or not codes
                        or any(code not in ("cleanup_failed", "teardown_timeout", "rspec_outside_examples") for code in codes)
                        or len(codes) != len(set(codes))):
                    raise ValueError
        except (ValueError, RecursionError, OSError):
            problems["invalid_shard"] += 1
            continue
        if expected_run is None:
            expected_run = shard["run"]
        elif shard["run"] != expected_run:
            problems["run_mismatch"] += 1
            continue
        partition = shard["target"], shard["shard"], shard["attempt"]
        partitions[partition] += 1
        if partitions[partition] > 1:
            problems["duplicate_shard"] += 1
        problems.update(shard.get("problems", []))
        for record in shard["records"]:
            key = record.get("id") if isinstance(record, dict) else None
            if not isinstance(key, str) or key not in shard_by_id:
                problems["unexpected_record"] += 1
                continue
            slot = shard["target"], key, shard["attempt"]
            duplicate = slot in seen
            misplaced = shard["shard"] != shard_by_id[key]
            if duplicate:
                problems["duplicate_record"] += 1
            if misplaced:
                problems["shard_mismatch"] += 1
            if duplicate or misplaced:
                seen[slot] = None
                continue
            try:
                validate_record(record, cases[key], target=shard["target"])
                seen[slot] = dict(record, shard=shard["shard"])
            except ValueError:
                seen[slot] = None
                problems["invalid_record"] += 1
    for slot in seen:
        target, key, attempt = slot
        if partitions[target, shard_by_id[key], attempt] > 1:
            seen[slot] = None
    return seen, expected_run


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


HTML_START = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>GitLab CE 19.6.2 E2E</title>
<style>
body{font:15px/1.5 system-ui;color:#17233c;background:#f4f6fa;max-width:76rem;margin:auto;padding:1rem}
h1,h2,p{margin:.4rem 0}h2{font-size:1.15rem}code{color:#465875}
section,article,nav{background:white;border:1px solid #d6deeb;border-radius:.6rem;padding:1rem;margin-bottom:.6rem;
overflow-wrap:anywhere}
section{border-top:4px solid #4258ba}section>div{overflow:auto}
table{width:100%;border-collapse:collapse;font-size:.88rem;text-align:right}
th,td{padding:.35rem;white-space:nowrap;border-bottom:1px solid #dde4ef}th:first-child{text-align:left}
nav:not([hidden]){display:flex;align-items:end;gap:.6rem;flex-wrap:wrap}
@media(min-width:900px){nav{position:sticky;top:0}}
label:first-child{flex:1;min-width:12rem}input,select,button{display:block;font:inherit;background:white;
color:inherit;border:1px solid #8390a9;border-radius:.35rem;padding:.4rem;max-width:100%}
input{width:100%}button{cursor:pointer}#gaps{background:#3249a3;color:white}output{align-self:center}
article[data-comparison=gitcrab_failed]{border-left:4px solid #b12d2d}
article[data-comparison=both_passed]{border-left:4px solid #20835f}
article>div{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,21rem),1fr));gap:.5rem}
article p{background:#f4f6fa;padding:.5rem}
</style>
<body><section><h1>GitLab CE 19.6.2 E2E</h1>"""

HTML_END = """<script type="module">
const byId = id => document.getElementById(id);
const search = byId("search"), profile = byId("profile"), comparison = byId("comparison");
const rows = Array.from(document.querySelectorAll("article"), row =>
  [row, row.querySelector("header").textContent.toLowerCase()]);
function filter() {
  const query = search.value.trim().toLowerCase();
  let visible = 0;
  for (const [row, text] of rows) {
    row.hidden = !text.includes(query) || (profile.value && row.dataset.profile !== profile.value)
      || (comparison.value && row.dataset.comparison !== comparison.value);
    if (!row.hidden) visible++;
  }
  byId("count").textContent = visible + " of " + rows.length + " examples";
}
byId("filters").addEventListener("input", filter);
byId("gaps").onclick = () => { comparison.value = "gitcrab_failed"; filter(); };
byId("clear").onclick = () => { search.value = profile.value = comparison.value = ""; filter(); };
byId("filters").hidden = false;
filter();
</script></body></html>"""


def render_html(data):
    rows = data["cases"]
    verdict = ("Passed", "Failed", "Incomplete or invalid")[data["exit"]]
    parts = [HTML_START, f'<p><strong>{verdict}</strong> · {data["selected"]:d} of {len(rows)} examples selected'
             f' · Seed {data["seed"]:d} · {escape(data["browser"])} · {data["flaky"]:d} flaky</p>',
             '<div><table><tr><th>Attempt</th><th>Started</th><th>Seconds</th>',
             *(f"<th>{state}</th>" for state in STATES), "</tr>"]
    reasons = []
    for target, attempts in data["totals"].items():
        for label, stats in attempts.items():
            attempt = f"{escape(target)} · {escape(label)}"
            parts.append(f'<tr><th>{attempt}</th><td>{stats["started"]:d}</td>'
                         f'<td>{stats["seconds"]:.3f}</td>' +
                         "".join(f'<td>{stats["statuses"][s]:d}</td>' for s in STATES) + "</tr>")
            reasons.extend(f"<li>{attempt} · {escape(reason)} · {n:d}</li>"
                           for reason, n in sorted(stats["reasons"].items()))
    parts.append("</table></div>")
    if not any(t["first"]["started"] for t in data["totals"].values()):
        parts.append("<p><strong>No examples started.</strong></p>")
    parts.append("<p>First attempts determine the comparison. Retries never replace a failure.</p>")
    for label, counts in (("First results", data["comparisons"]), ("Collection errors", data["problems"])):
        if counts:
            parts.append(f"<p><b>{label}</b> · " + " · ".join(f"{escape(k)} {n:d}" for k, n in counts.items()) + "</p>")
    if reasons:
        parts.extend(["<details><summary>Reasons by target and attempt</summary><ul>", *reasons, "</ul></details>"])
    gaps = Counter(row["gitcrab"][0]["reason"] for row in rows if row["comparison"] == "gitcrab_failed")
    if gaps:
        parts.append("<h2>GitCrab failures where GitLab passed</h2><ol>" +
                     "".join(f"<li>{escape(reason)} · {n}</li>" for reason, n in gaps.most_common()) + "</ol>")

    def options(values):
        return "".join(f'<option value="{escape(v)}">{escape(v)}</option>' for v in sorted(values))

    profiles = options({row["profile"] for row in rows})
    comparisons = options({row["comparison"] for row in rows} | {"gitcrab_failed"})
    parts.append(f"""</section><nav id="filters" hidden aria-label="Filter examples">
<label>RSpec ID or title<input type="search" id="search"></label>
<label>Profile<select id="profile"><option value="">All profiles</option>{profiles}</select></label>
<label>First result<select id="comparison"><option value="">All results</option>{comparisons}</select></label>
<button id="gaps">GitLab passed, GitCrab failed</button><button id="clear">Clear</button>
<output id="count" aria-live="polite"></output></nav>""")
    for row in rows:
        key, title, path, category, profile, scenario, services, reason, ce, gc, first, flaky = map(escape, describe(row))
        retry = " · Flaky on " + flaky if flaky else ""
        parts.append(f"""<article data-profile="{profile}" data-comparison="{first}">
<header><h2>{title}</h2><code>{key}</code></header>
<b>{first}</b> · {category} · {profile} · {scenario}{retry}
<div><p><b>GitLab</b><br>{ce}</p><p><b>GitCrab</b><br>{gc}</p></div>
<small>Spec {path} · Services {services or '—'} · Prerequisite {reason or '—'}</small></article>""")
    return "\n".join([*parts, HTML_END]) + "\n"


def write_reports(output, data):
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    overview = summary(data)
    (output / "summary.md").write_text(overview, encoding="utf-8")
    columns = ["RSpec ID", "Title", "Spec", "Category", "Profile", "Scenario", "Services", "Prerequisite",
               "GitLab", "GitCrab", "First result", "Flaky"]
    markdown = [overview, "|".join(columns), "|".join("---" for _ in columns)]
    for row in data["cases"]:
        cells = [escape(text) for text in describe(row)]
        markdown.append("|".join(c.replace("|", "&#124;").replace("\n", " ") for c in cells))
    (output / "report.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")
    (output / "report.html").write_text(render_html(data), encoding="utf-8")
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
    problems = data["problems"]
    if problems:
        collection = ET.SubElement(root, "testsuite", name="collection", tests="0", time="0",
                                   failures="0", skipped="0", errors=str(sum(problems.values())))
        ET.SubElement(collection, "system-err").text = "\n".join(f"{key} {count}" for key, count in sorted(problems.items()))
    for attr in ("tests", "errors", "failures", "skipped"):
        root.set(attr, str(sum(int(suite.get(attr)) for suite in root)))
    root.set("time", str(math.fsum(float(suite.get("time")) for suite in root)))
    return ET.ElementTree(root)


def report(catalog: list[dict], selected: list[str], targets: list[str], inputs: Path, output: Path, *,
           seed: int, browser: str, shard_by_id: dict[str, int],
           retry_failed: bool = False, expected_run: dict | None = None) -> int:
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
            or browser not in ("chrome", "firefox") or type(retry_failed) is not bool
            or (expected_run is not None and not valid_run(expected_run))):
        return 2
    problems = Counter()
    chosen = set(selected) & cases.keys()
    if (type(shard_by_id) is not dict or shard_by_id.keys() != chosen
            or any(type(number) is not int or number < 1 for number in shard_by_id.values())):
        return 2
    if not chosen or len(chosen) != len(selected):
        problems["invalid_selection"] += 1
    if not targets or len(set(targets)) != len(targets) or not set(targets) <= set(TARGETS):
        problems["invalid_targets"] += 1
        targets = []
    seen, run = collect(inputs, cases, shard_by_id, targets, seed, browser, retry_failed, problems, expected_run)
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
    data = dict(run=run, seed=seed, browser=browser, targets=targets, selected=len(chosen), cases=rows, totals=totals,
                comparisons=comparisons, flaky=sum(bool(r["flaky"]) for r in rows), problems=problems, exit=code)
    write_reports(output, data)
    return code
