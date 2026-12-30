"""Run exact, paired contracts in a new private CE lab. No endpoint or credentials are accepted."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from uuid import uuid4

from ce_lab import VERSION, disposable, require, run

ROOT = Path(__file__).resolve().parents[1]
REBASE = "merge_request_versions::rebase::paired_rebase_replays_the_topic_or_reports_conflict_without_moving_refs"
UPSTREAM = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
LFS = "ce.paired_lfs"
ROUTES = "ce.route_observations"
REGISTRY_SHA = "ea2df148f4020cf13a2ca06acf2e98932114d237af368902dedc29e72ddfdece"
ROUTE_CASES = (("PUT", "/projects/:/integrations/asana"), ("PUT", "/groups/:/integrations/asana"),
               ("GET", "/projects/:/jobs/artifacts/:/raw/*"), ("HEAD", "/projects/:/repository/files/:"))
ROUTE_PROBES = (("project", "unknown_slug"), ("group",), ("artifact",), ("file_head",))
ROUTE_STEPS = set("startup identity group_create project_create commit runner pipeline jobs claim upload finish "
                  "completion runner_cleanup cleanup compare report project unknown_slug group artifact file_head".split())
ROUTE_FIELDS = {"status", "response", "headers", "denied", "denial_redacted", "persisted"}
ROUTE_HEADERS = {"type", "etag", "file-name", "file-path", "size", "ref", "commit-id",
                 "last-commit-id", "blob-id", "content-sha256", "encoding", "execute-filemode"}
ARTIFACT_TYPES = {"application/octet-stream": "binary", "text/plain": "plain_text", "absent": "absent"}
DIFF = ("diff.ready", "diff.blobs")
QUERY_FAILURES = {"wrong_missing_field_response", "wrong_denial", "unexpected_graphql_errors", "missing_data",
                  "wrong_selection", "wrong_visibility", "pagination_contract"}
CASES = {
    "summary": ("summary.empty", "summary.stars-topics", "summary.plain", "summary.markdown", "summary.fallback"),
    "dom": ("dom.empty", "dom.markdown-anonymous", "dom.markdown-reporter",
            "dom.plain-anonymous", "dom.plain-reporter", "dom.private", "dom.revoked"),
    "rebase": ("rebase.clean-denied", "rebase.clean", "rebase.conflict-denied", "rebase.conflict",
               "rebase.ci-denied", "rebase.ci"),
    "diff": DIFF,
    "graphql": (*DIFF, "graphql.operations"),
}
RUST = {"rebase": REBASE, "diff": "graphql_browser::ready_diff_matches_changed_blob_only",
        "graphql": "graphql_browser::browser_queries_on_private_project"}
PROFILES = {"readme": ("summary", "dom"), "rebase": ("rebase",), "diff": ("diff",),
            "graphql": ("graphql",), LFS: (), ROUTES: ()}


def stage(name, side, expected):
    print(json.dumps({"stage": name, "side": side, "expected": expected}), flush=True)


def graphql_cases():
    inventory = json.loads((ROOT / "tests/fixtures/ce-19.6.2/ce-graphql-19.6.2.json").read_bytes())
    expected = [("mergeRequestSetSubscription", role) for role in ("reporter", "reporter", "reporter", "revoked")]
    expected += [(op["name"], role) for op in inventory["browser"]["observed_operations"]
                 for role in ("owner", "revoked")]
    require(len(expected) == 136)
    return expected


def graphql_progress(output, row):
    # Keep one side diagnosable if the other never writes its private JSON.
    # Names and roles come only from the pinned inventory, never the response.
    operations = graphql_cases()
    row.update(rejected=[], captures=[])
    index = 0
    for event in re.findall(r"^GQL_([^\r\n]*)$", output, re.M):
        if index < len(operations) and event == f"PROBE {index + 1}":
            operation, role = operations[index]
            index += 1
            row["last_started"] = {"index": index, "operation": operation, "role": role}
        elif event.startswith("REJECT "):
            prefix = f"REJECT {index} "
            reason = event.removeprefix(prefix)
            # The first four probes are mutation assertions. Only the remaining
            # read-only probes can record an error and continue the loop.
            if (index <= 4 or row["captures"] or reason not in QUERY_FAILURES
                    or (row["rejected"] and row["rejected"][-1]["index"] == index)):
                return "graphql.trace"
            row["rejected"].append({**row["last_started"], "reason": reason})
        elif index == len(operations) and not row["captures"] and event == "CAPTURE responses":
            row["captures"].append("responses")
        elif row["captures"] == ["responses"] and event == "CAPTURE schema":
            row["captures"].append("schema")
        else:
            return "graphql.trace"
    if index != len(operations) or row["queries"] != 66 or row["requests"] != 136:
        return "graphql.operations"
    if not row["captures"]:
        return "graphql.write"
    if len(row["captures"]) != 2:
        return "graphql.introspection"
    return "graphql.responses" if row["rejected"] else None


def evidence(name, side, output, code):
    expected = CASES[name]
    if name == "summary" and side == "forge":
        expected += ("summary.activity",)
    seen = re.findall(r"^CE_CASE ([^\r\n]+)$", output, re.M)
    valid = tuple(seen) == expected
    if name in RUST:
        summaries = re.findall(r"^test result: .*", output, re.M)
        valid = valid and len(summaries) == 1 and summaries[0].startswith(
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; ")
    confirmed = 0
    for actual, wanted in zip(seen, expected):
        if actual != wanted:
            break
        confirmed += 1
    # Never include arbitrary text from a command, assertion, HTTP response or environment.
    row = {"stage": name, "side": side, "expected": len(expected), "observed": len(seen),
           "confirmed": confirmed, "passed": code == 0 and valid}
    delete_failed = False
    if name in RUST:
        # Each rebase fixture owns one project for its outsider and owner.
        # Deletions stay separate from the REST checkpoint count.
        events = re.findall(r"^CE_(CASE|PROJECT_DELETE)(?: ([^\r\n]*))?$", output, re.M)
        deletes = [value if re.fullmatch(r"[1-5][0-9]{2}|timeout|transport", value) else "invalid"
                   for event, value in events if event == "PROJECT_DELETE"]
        row["project_deletes"] = deletes
        per_project = 2 if name == "rebase" else len(expected)
        project = ["CASE"] * per_project + ["PROJECT_DELETE"]
        order = [key for key, _ in events]
        deletes_ok = order == project * (len(expected) // per_project) and all(value == "202" for value in deletes)
        row["passed"] &= deletes_ok
        completed = confirmed // per_project
        prefix = project * completed
        delete_failed = (order[:len(prefix)] != prefix or deletes[:completed] != ["202"] * completed
                         or (confirmed == len(expected) and not deletes_ok))
    if name in ("diff", "graphql"):
        times = re.findall(r"^REST merge request diff ready in ([0-9]{1,5}) ms$", output, re.M)
        row["ready_ms"] = int(times[0]) if len(times) == 1 else None
        row["passed"] &= row["ready_ms"] is not None and row["ready_ms"] < 45_000
    graphql_failure = None
    if name == "graphql":
        counts = re.findall(r"^Checked ([0-9]{1,4}) page queries and ([0-9]{1,4}) GraphQL requests$", output, re.M)
        row["queries"], row["requests"] = map(int, counts[0]) if len(counts) == 1 else (None, None)
        row.update(expected_queries=66, expected_requests=136)
        graphql_failure = graphql_progress(output, row)
        row["passed"] &= graphql_failure is None
    if not row["passed"]:
        row["failed_at"] = expected[confirmed] if confirmed < len(expected) else "completion"
        if delete_failed:
            row["failed_at"] = "project_delete"
        elif row["failed_at"] == "rebase.conflict":
            steps = re.findall(r"^CE_CONFLICT (submit|queued|already-idle|idle|refs)$", output, re.M)
            if steps:
                row["conflict_step"] = steps[-1]
        elif graphql_failure and confirmed >= len(DIFF):
            row["failed_at"] = graphql_failure
    return row


def candidate(needs_test):
    binary = ROOT / "target/debug/forge-server"
    require(binary.is_file() and binary.resolve() == binary and os.access(binary, os.X_OK))
    if not needs_test:
        return binary, None
    artifacts = run("cargo", "test", "--offline", "--locked", "--package", "forge-server",
                    "--test", "server", "--no-run", "--message-format=json", timeout=600)
    artifact, = [row for row in map(json.loads, artifacts.splitlines())
                 if row.get("reason") == "compiler-artifact" and row["target"]["name"] == "server"
                 and row["target"]["kind"] == ["test"] and row.get("executable")]
    executable = Path(artifact["executable"])
    # Verify the exact Cargo artifact, including the unit hash shared by
    # the isolated build directory and its executable in newer toolchains.
    location = executable.relative_to(binary.parent).as_posix()
    require(re.fullmatch(r"deps/server-[a-f0-9]+|build/forge-server/([a-f0-9]{16})/out/server-\1", location))
    require(Path(artifact["manifest_path"]) == ROOT / "Cargo.toml"
            and Path(artifact["target"]["src_path"]) == ROOT / "tests/server.rs"
            and executable.resolve() == executable
            and executable.is_file() and os.access(executable, os.X_OK))
    return binary, executable


def binary_digest(binary):
    with binary.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def environment(private, side):
    # The candidate gets neither the relay address nor any CE fixture secrets.
    env = {key: value for key, value in private.items() if key in {
        "PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "NO_PROXY", "no_proxy", "PLAYWRIGHT_BROWSERS_PATH"}}
    if side == "ce":
        env.update({key: private[key] for key in ("QA_TOKEN", "QA_USERNAME", "QA_PEER_TOKEN",
                                                "QA_PEER_USERNAME", "QA_PEER_PASSWORD", "FORGE_TEST_CE_URL")})
    elif side != "forge":
        raise ValueError("unknown side")
    return env


def check(name, side, env, executable, *, repeat=False):
    if name in RUST:
        command = [executable, "--ignored", "--exact", RUST[name], "--nocapture"]
    else:
        command = [sys.executable, "-B", "tests/compat/project_summary.py"]
        if side == "ce":
            command += ["--base", env["FORGE_TEST_CE_URL"]]
        if name == "dom":
            command.append("--browser")
    stage(name, side, len(CASES[name]) + int(name == "summary" and side == "forge"))
    try:
        proc = subprocess.run(command, env=env, capture_output=True, timeout=600)
        output, code = proc.stdout, proc.returncode
    except subprocess.TimeoutExpired as failure:
        output, code = failure.stdout or b"", 124
    result = evidence(name, side, output.decode(errors="replace"), code)
    if name == "graphql" and side == "ce":
        result["attempt"] = "repeat" if repeat else "first"
    print(json.dumps(result), flush=True)
    return result["passed"]


def lfs_version():
    # The existing scenario invokes "git lfs". Check both the standalone client
    # and the Git subcommand without relying on system or per-user aliases.
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    direct = run("git-lfs", "version", env=env)
    client = run("git", "lfs", "version", env=env)
    match = re.match(r"^(git-lfs/[0-9]+\.[0-9]+\.[0-9]+)(?:\s|$)", client)
    require(match and client == direct)
    return match[1]


def lfs_evidence(output, code):
    try:
        report = json.loads(output)
    except ValueError:
        report = None
    row = {"stage": LFS, "expected": 2, "passed": False}
    if not isinstance(report, dict):
        return row
    sides = report.get("sides")
    if isinstance(sides, dict):
        row["observed"] = {side: sides[side] for side in ("ce", "forge")
                           if type(sides.get(side)) is int and 0 <= sides[side] < 1000}
    statuses = {"passed", "failed", "timeout", "missing", "count-mismatch", "missing-evidence", "different"}
    if isinstance(report.get("status"), str) and report["status"] in statuses:
        row["status"] = report["status"]
    row["passed"] = (code == 0 and report.get("name") == LFS and report.get("status") == "passed"
                     and type(report.get("exit")) is int and report["exit"] == 0
                     and report.get("executed") == report.get("expected") == 2
                     and row.get("observed") == sides == {"ce": 1, "forge": 1})
    return row


def paired_lfs(private, binary):
    stage(LFS, "both", 2)
    require(private["QA_TOKEN"] and private["QA_PEER_TOKEN"] and private["QA_TOKEN"] != private["QA_PEER_TOKEN"])
    with tempfile.TemporaryDirectory(dir=private["TMPDIR"]) as identities:
        require(not Path(identities).resolve().is_relative_to(ROOT))
        env = environment(private, "forge") | {"CE_URL": private["FORGE_TEST_CE_URL"], "FORGE_BIN": str(binary)}
        for role, prefix in (("OWNER", "QA_"), ("PEER", "QA_PEER_")):
            path = Path(identities) / role
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                json.dump({"username": private[prefix + "USERNAME"], "token": private[prefix + "TOKEN"]}, file)
            env["CE_LFS_" + role] = str(path)
        # One matrix invocation supplies the same seed to CE and GitCrab and
        # removes its private workspace after comparing their two reports.
        command = [sys.executable, "-B", "scripts/compat.py", "run", LFS, "--allow-external", "--timeout", "300"]
        try:
            proc = subprocess.run(command, env=env, capture_output=True, timeout=360)
            row = lfs_evidence(proc.stdout, proc.returncode)
        except subprocess.TimeoutExpired:
            row = lfs_evidence(b"", 124) | {"status": "timeout"}
    print(json.dumps(row), flush=True)
    return row["passed"]


def route_summary(summary, status):
    completed = summary.get("executed", 0)
    matched = summary.get("matched", 0)
    require(type(completed) is int and type(matched) is int and 0 <= matched <= completed <= 100)
    side, _, step = str(summary.get("last_step", "")).partition(".")
    last = f"{side}.{step}" if side in ("forge", "ce", "both") and step in ROUTE_STEPS else "unconfirmed"
    passed = (status == 0 and summary == {"name": ROUTES, "status": "passed", "exit": 0, "expected": 5,
                                          "executed": 5, "matched": 5, "last_step": "both.report"})
    return {"stage": ROUTES, "expected": 5, "observed": completed, "matched": matched, "last_step": last,
            "passed": passed}


def route_probes(cases):
    # Rebuild the public diagnostics from fixed identifiers. Never copy a status
    # body, response header value, arbitrary key or exception from the private run.
    output = []
    for case, names in zip(cases, ROUTE_PROBES, strict=True):
        require(tuple(row["name"] for row in case["probes"]) == names)
        for row in case["probes"]:
            item = {"name": row["name"]}
            for field in ("ce_failed", "forge_failed", "different"):
                require(isinstance(row[field], list) and set(row[field]) <= ROUTE_FIELDS)
                item[field] = sorted(set(row[field]))
            if "headers" in item["different"]:
                require(isinstance(row["different_headers"], list) and set(row["different_headers"]) <= ROUTE_HEADERS)
                item["different_headers"] = sorted(set(row["different_headers"]))
            if item["name"] == "artifact":
                item["artifact_media"] = {
                    side: ARTIFACT_TYPES.get(case[side]["headers"]["type"], "other")
                    for side in ("ce", "forge")
                }
            item["passed"] = not (item["ce_failed"] or item["forge_failed"] or item["different"])
            require(item["passed"] is row["passed"])
            output.append(item)
    return output


def route_evidence(payload, catalog, revision, digest):
    observations = json.loads(payload)
    observed_digest = hashlib.sha256(payload).hexdigest()
    require(observations["ce_revision"] == UPSTREAM and observations["forge_revision"] == revision
            and observations["forge_binary_sha256"] == digest)
    cases = observations["cases"]
    require(tuple((case["method"], case["template"]) for case in cases) == ROUTE_CASES)
    require(all(cases[0][side].get("unknown_slug") for side in ("ce", "forge")))
    require(catalog.get("paired") == {"scenario": ROUTES, "forge_binary_sha256": digest,
                                      "observations_sha256": observed_digest})
    ce, forge = catalog["ce"], catalog["forge"]
    require(ce["version"] == VERSION[0] and ce["edition"] == "CE" and ce["registry_sha256"] == REGISTRY_SHA
            and forge["revision"] == revision and forge["v4_source_dirty"] is False)
    totals, rows = catalog["totals"], catalog["routes"]
    require(totals["ce_routes"] == len(rows) == 1544)
    links = {(row["method"], row["template"]): row["evidence"] for row in rows if "evidence" in row}
    require(links == {signature: f"{ROUTES}.json#/cases/{i}" for i, signature in enumerate(ROUTE_CASES)})
    counts = dict.fromkeys(("verified", "divergent", "unsupported", "untested"), 0)
    for row in rows:
        status = row["behavior"]
        require(status in counts and (status == "untested" or "evidence" in row))
        counts[status] += 1
    matches = totals["matching_signatures"]
    require(counts == totals["behavior"] and type(matches) is int and 0 <= matches <= len(rows))
    probes = route_probes(cases)
    return {"stage": "routes.inventory", "registered": len(rows), "exact_signatures": matches,
            "observations_sha256": observed_digest,
            "behavior": counts, "expected_paired": len(ROUTE_CASES), "registry_sha256": REGISTRY_SHA,
            "probes": probes, "passed": counts["verified"] == len(ROUTE_CASES) and all(p["passed"] for p in probes)}


def paired_routes(private, binary, revision, digest):
    require(not run("git", "status", "--porcelain").strip())
    registry = ROOT / "tests/fixtures/ce-19.6.2/ce-19.6.2-registered-routes.json"
    require(hashlib.sha256(registry.read_bytes()).hexdigest() == REGISTRY_SHA)
    work = Path(private["TMPDIR"]).resolve() / "observations"
    require(not work.is_relative_to(ROOT) and not work.exists())
    env = environment(private, "forge") | {"FORGE_BIN": str(binary)}
    credentials = {"QA_TOKEN": private["QA_TOKEN"], "QA_USERNAME": private["QA_USERNAME"],
                   "CE_URL": private["FORGE_TEST_CE_URL"]}
    command = [sys.executable, "-B", "scripts/compat.py", "run", ROUTES, "--allow-external",
               "--timeout", "300", "--output", work]
    stage(ROUTES, "both", 5)
    proc = subprocess.run(command, env=env | credentials, capture_output=True, timeout=360)
    summary = json.loads(proc.stdout)
    require(json.loads((work / "summary.json").read_bytes()) == [summary])
    progress = route_summary(summary, proc.returncode)
    print(json.dumps(progress), flush=True)
    paired = work / (ROUTES + ".json")
    if not paired.is_file():
        return [False]
    # Preserve the measured differences even when the paired client exited nonzero.
    stage("routes.inventory", "both", len(ROUTE_CASES))
    inventory = work / "rest.json"
    require(not inventory.exists())
    run(sys.executable, "-B", "tests/compat/route_inventory.py", registry, "--forge", ROOT,
        "--paired", paired, "--catalog", inventory, env=env)
    row = route_evidence(paired.read_bytes(), json.loads(inventory.read_bytes()), revision, digest)
    require(not run("git", "status", "--porcelain").strip())
    print(json.dumps(row), flush=True)
    return [progress["passed"], row["passed"]]


def documents(root):
    return ["node", "tests/compat/graphql_catalog.cjs", "--upstream", root / "source",
            "--graphql-module", root / "node_modules/graphql"]


def graphql_control(root, revision):
    # Source and JS prerequisites were installed before CE started. Do not fetch missing blobs.
    env = {"PATH": os.environ["PATH"], "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_LAZY_FETCH": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "FORGE_TEST_GRAPHQL_RUN": str(uuid4()), "FORGE_TEST_GRAPHQL_SHA": revision}
    require(run("git", "-C", root / "source", "rev-parse", "HEAD", env=env).strip() == UPSTREAM)
    bundle = root / "operations.json"
    require(not bundle.exists())
    run(*documents(root), "--browser-operations", "--paired", "--output", bundle, env=env)
    queries = json.loads(bundle.read_bytes())
    names = [name for name, role in graphql_cases() if role == "owner"] + ["mergeRequestSetSubscription"]
    require(len(queries) == 67 and len(set(names)) == 67 and [row["name"] for row in queries] == names)
    return env | {"FORGE_TEST_GRAPHQL_OPERATIONS": str(bundle)}


def notes_page(pages):
    # The pinned query selects one discussion page of at most 15 nodes.
    # Cursor flags indicate presence only. Never copy a page or a cursor.
    if pages == []:
        return "absent"
    if pages == [None]:
        return "null"
    if type(pages) is not list or len(pages) != 1 or type(pages[0]) is not dict:
        return "unconfirmed"
    page = pages[0]
    flags = ("startCursor", "endCursor", "hasPreviousPage", "hasNextPage")
    if (set(page) != {"nodes", *flags} or type(page["nodes"]) is not int or not 0 <= page["nodes"] <= 15
            or any(type(page[key]) is not bool for key in flags)):
        return "unconfirmed"
    return {key: page[key] for key in ("nodes", *flags)}


def comparison(report, env, digest):
    revision = env["FORGE_TEST_GRAPHQL_SHA"] if "FORGE_TEST_GRAPHQL_SHA" in env else env["E8_FORGE_SHA"]
    require(report["upstream"] == UPSTREAM and report["candidate"] == revision
            and report["run"] == env["FORGE_TEST_GRAPHQL_RUN"] and report["binary_sha256"] == digest
            and report["bundle_sha256"] == hashlib.sha256(Path(env["FORGE_TEST_GRAPHQL_OPERATIONS"]).read_bytes()).hexdigest())
    require(report["page_queries"] == 66 and report["mutations"] == 1
            and report["requests_executed"] == {"ce": 136, "forge": 136} and len(report["rows"]) == 136)
    rows = report["rows"]
    expected = graphql_cases()
    require([(r["name"], r["role"]) for r in rows] == expected)
    failures = QUERY_FAILURES | {"response_contract", "mutation_contract"}
    outcomes = []
    for index, (row, (name, role)) in enumerate(zip(rows, expected, strict=True), 1):
        status = row["status"]
        baseline = "known_ce_missing_field" if name == "projectGenerateDescriptionPermissions" else "match"
        require(status in (baseline, "different"))
        item = {"index": index, "operation": name, "role": role, "status": status}
        for side in ("ce", "forge"):
            reason = row.get(side, {}).get("failure")
            if reason is not None:
                require(status == "different" and reason in failures)
                item[side] = reason
        if status == "different" and name == "workItemNotesByIid" and role == "owner":
            item["pages"] = {side: notes_page(row.get(side, {}).get("pagination")) for side in ("ce", "forge")}
        outcomes.append(item)
    known = [row for row in rows if row["status"] == "known_ce_missing_field"]
    matches = sum(row["status"] == "match" for row in rows)
    differences = sum(row["status"] == "different" for row in rows)
    require(matches + differences + len(known) == len(rows) and differences == report["differences"])
    return {"stage": "graphql.compare", "measured_per_side": len(rows), "expected_per_side": 136,
            "known_ce_missing_field": len(known), "matched": matches, "differences": differences,
            "bundle_sha256": report["bundle_sha256"], "outcomes": outcomes}


def compare(root, env, digest):
    output = root / "comparison.json"
    require(not output.exists())
    stage("graphql.compare", "both", 136)
    missing = [side for side in ("forge", "ce") if not (root / f"{side}.json").is_file()
               or not (root / f"{side}.json").stat().st_size]
    if missing:
        print(json.dumps({"stage": "graphql.compare", "missing": missing, "passed": False}), flush=True)
        return False
    result = subprocess.run([*documents(root), "--compare-responses", "--ce-responses", root / "ce.json",
                             "--forge-responses", root / "forge.json", "--output", output],
                            capture_output=True, env=env, timeout=120)
    if not output.is_file():
        print(json.dumps({"stage": "graphql.compare", "invalid_evidence": True, "passed": False}), flush=True)
        return False
    report = comparison(json.loads(output.read_bytes()), env, digest)
    for outcome in report.pop("outcomes"):
        print(json.dumps({"stage": "graphql.operation", **outcome}), flush=True)
    print(json.dumps(report), flush=True)
    return result.returncode == 0 and not report["differences"] and report["known_ce_missing_field"] == 2


def schema_evidence(report, root):
    require(report["upstream"] == UPSTREAM and report["requests_executed"] == 0
            and report["documents_validated"] == {"ce": 67, "forge": 67})
    for key, file in (("ce", "ce-schema.json"), ("forge", "forge-schema.json"), ("bundle", "operations.json")):
        require(report[key + "_sha256"] == hashlib.sha256((root / file).read_bytes()).hexdigest())
    roots = report["roots"]
    inventory = json.loads((ROOT / "tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json").read_bytes())
    pinned = inventory["graphql_roots"]
    require(sorted(name for name, row in roots["rows"].items() if row["ce"] is not None) == pinned)
    counts = {}
    for kind, size in (("Query", 176), ("Mutation", 733), ("Subscription", 44)):
        values = dict.fromkeys(("match", "changed", "missing", "additional"), 0)
        for name, row in roots["rows"].items():
            if name.startswith(kind + "."):
                state = row["status"]
                require(state in values and (row["ce"] is None) == (state == "additional")
                        and (row["forge"] is None) == (state == "missing"))
                values[state] += 1
        total = sum(values.values())
        require(size == total - values["additional"])
        actual = total - values["missing"]
        require(roots["totals"][kind.lower()] == {"ce": size, "forge": actual, "matched": values["match"]})
        counts[kind.lower()] = {"ce": size, "forge": actual, **values}
    require(sum(v["ce"] + v["additional"] for v in counts.values()) == len(roots["rows"]))
    names = [name for name, role in graphql_cases() if role == "owner"] + ["mergeRequestSetSubscription"]
    require([row["name"] for row in report["operations"]] == names)
    catalog = inventory["graphql_operations"]
    unselected = [name for name in catalog if name not in names]
    require(len(catalog) == 991 and len(unselected) == 924 and report.get("unselected_operations") == unselected)
    outcomes = []
    for name, row in zip(names, report["operations"], strict=True):
        known = row["ce"] == "known_ce_missing_field" and name == "projectGenerateDescriptionPermissions"
        require((known or row["ce"] in ("valid", "invalid")) and row["forge"] in ("valid", "invalid"))
        item = {"operation": name, "ce": row["ce"], "forge": row["forge"]}
        if "ce_reason" in row:
            require(name == "workspaceAutocompleteUsersSearch" and row["ce"] == "invalid" and row["forge"] == "valid"
                    and row["ce_reason"] == "autocomplete_identity_nullability")
            item["ce_reason"] = row["ce_reason"]
        outcomes.append(item)
    return {"stage": "graphql.schemas", "roots": counts, "documents_validated_per_side": len(outcomes),
            "catalog_operations": len(catalog), "unselected_operation_count": len(unselected),
            "introspection_requests_per_side": 1, "validation_requests": 0, "outcomes": outcomes,
            "root_signatures_equal": all(v["ce"] == v["forge"] == v["match"] for v in counts.values()),
            "documents_valid": all("invalid" not in (row["ce"], row["forge"]) for row in outcomes)}


def schemas(root, env):
    output = root / "schema-comparison.json"
    require(not output.exists())
    stage("graphql.schemas", "both", 67)
    result = subprocess.run([*documents(root), "--compare-live-schemas", "--ce-introspection", root / "ce-schema.json",
                             "--forge-introspection", root / "forge-schema.json", "--output", output],
                            capture_output=True, env=env, timeout=120)
    if not output.is_file():
        print(json.dumps({"stage": "graphql.schemas", "invalid_evidence": True, "passed": False}), flush=True)
        return False
    report = schema_evidence(json.loads(output.read_bytes()), root)
    for outcome in report.pop("outcomes"):
        print(json.dumps({"stage": "graphql.document", **outcome}), flush=True)
    print(json.dumps(report), flush=True)
    return result.returncode == 0 and report["documents_valid"]


def exercise(profile):
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(re.fullmatch(r"[a-f0-9]{40}", revision))
    require(revision == os.environ.get("GITHUB_SHA") and os.environ.get("GITHUB_REF") == "refs/heads/main")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
    require(Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT)
    binary, executable = candidate(profile in RUST)
    digest = binary_digest(binary)
    results = []
    if profile == LFS:
        stage("git-lfs", "both", 1)
        print(json.dumps({"client": lfs_version()}), flush=True)
    if profile == "graphql":
        stage("graphql.bundle", "both", 67)
        root = Path(os.environ["RUNNER_TEMP"]) / "paired-graphql"
        control = graphql_control(root, revision)
    with disposable(peer=profile != ROUTES, project_runner=profile == ROUTES) as private:
        if profile == ROUTES:
            results.extend(paired_routes(private, binary, revision, digest))
        if profile == LFS:
            results.append(paired_lfs(private, binary))
        for name in PROFILES[profile]:
            for side in ("forge", "ce"):
                env = environment(private, side)
                if side == "ce" and name == "summary":
                    # BasicProjectDetails exposes repository_storage to admins.
                    # Match the ordinary project creator on the GitCrab side.
                    env["QA_USERNAME"] = env.pop("QA_PEER_USERNAME")
                    env["QA_TOKEN"] = env.pop("QA_PEER_TOKEN")
                    del env["QA_PEER_PASSWORD"]
                if side == "forge":
                    env["FORGE_BIN"] = str(binary)
                if name in RUST:
                    env["FORGE_TEST_PAIRED_BINARY"] = str(binary)
                if profile == "graphql":
                    env.update(control, FORGE_TEST_GRAPHQL_EVIDENCE=str(root / f"{side}.json"),
                               FORGE_TEST_GRAPHQL_SCHEMA=str(root / f"{side}-schema.json"))
                results.append(check(name, side, env, executable))
                if name == "graphql" and side == "ce":
                    # Exercise a fresh project on the same running CE instance.
                    # Keep the first pair intact for the schema and response comparisons.
                    with tempfile.TemporaryDirectory(dir=root) as work:
                        warm = env | {"FORGE_TEST_GRAPHQL_RUN": str(uuid4()),
                                      "FORGE_TEST_GRAPHQL_EVIDENCE": str(Path(work) / "ce.json"),
                                      "FORGE_TEST_GRAPHQL_SCHEMA": str(Path(work) / "ce-schema.json")}
                        results.append(check(name, side, warm, executable, repeat=True))
    if profile == "graphql":
        # Unexpected GraphQL errors fail the Rust test after it writes a complete
        # report. Compare that evidence too, without overriding either failed side.
        results.append(compare(root, control, digest))
        results.append(schemas(root, control))
    expected = {ROUTES: 2, "graphql": 5, LFS: 1}.get(profile, len(PROFILES[profile]) * 2)
    current, _ = candidate(needs_test=False)
    require(current == binary and binary_digest(current) == digest
            and run("git", "rev-parse", "HEAD").strip() == revision)
    print(json.dumps({"profile": profile, "candidate": revision, "binary_sha256": digest,
                      "ce": VERSION[0], "revision": VERSION[1], "completed_stages": sum(results),
                      "expected_stages": expected, "skipped": expected - len(results)}))
    require(len(results) == expected and all(results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    try:
        exercise(parser.parse_args().profile)
    except Exception:
        sys.exit("Isolated CE profile failed. Missing evidence or unverified cleanup blocks completion.")
