"""Run exact, paired contracts in a new private CE lab. No endpoint or credentials are accepted."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from ce_lab import VERSION, disposable, require, run

ROOT = Path(__file__).resolve().parents[1]
REBASE = "merge_request_versions::rebase::paired_rebase_replays_the_topic_or_reports_conflict_without_moving_refs"
UPSTREAM = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
DIFF = ("diff.ready", "diff.blobs")
CASES = {
    "summary": ("summary.empty", "summary.stars-topics", "summary.plain", "summary.markdown", "summary.fallback"),
    "dom": ("dom.empty", "dom.markdown-anonymous", "dom.markdown-reporter",
            "dom.plain-anonymous", "dom.plain-reporter", "dom.private", "dom.revoked"),
    "rebase": ("rebase.clean-denied", "rebase.clean", "rebase.conflict-denied", "rebase.conflict"),
    "diff": DIFF,
    "graphql": (*DIFF, "graphql.operations"),
}
RUST = {"rebase": REBASE, "diff": "graphql_browser::ready_diff_matches_changed_blob_only",
        "graphql": "graphql_browser::browser_queries_on_private_project"}
PROFILES = {"readme": ("summary", "dom"), "rebase": ("rebase",), "diff": ("diff",), "graphql": ("graphql",)}


def stage(name, side, expected):
    print(json.dumps({"stage": name, "side": side, "expected": expected}), flush=True)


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
    if name in ("diff", "graphql"):
        times = re.findall(r"^REST merge request diff ready in ([0-9]{1,5}) ms$", output, re.M)
        row["ready_ms"] = int(times[0]) if len(times) == 1 else None
        row["passed"] &= row["ready_ms"] is not None and row["ready_ms"] < 45_000
    if name == "graphql":
        counts = re.findall(r"^Checked ([0-9]{1,4}) page queries and ([0-9]{1,4}) GraphQL requests$", output, re.M)
        row["queries"], row["requests"] = map(int, counts[0]) if len(counts) == 1 else (None, None)
        row.update(expected_queries=66, expected_requests=136)
        row["passed"] &= row["queries"] == 66 and row["requests"] == 136
    if not row["passed"]:
        row["failed_at"] = expected[confirmed] if confirmed < len(expected) else "completion"
    return row


def server_test():
    artifacts = run("cargo", "test", "--offline", "--locked", "--test", "server", "--no-run",
                    "--message-format=json", timeout=600)
    executable, = [Path(row["executable"]) for row in map(json.loads, artifacts.splitlines())
                   if row.get("reason") == "compiler-artifact" and row["target"]["name"] == "server"
                   and row["target"]["kind"] == ["test"] and row.get("executable")]
    require(executable.is_file() and executable.resolve().is_relative_to(ROOT / "target/debug"))
    return executable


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


def check(name, side, env, executable):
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
    print(json.dumps(result), flush=True)
    return result["passed"]


def documents(root):
    return ["node", "tests/compat/graphql_catalog.cjs", "--upstream", root / "source",
            "--graphql-module", root / "node_modules/graphql"]


def graphql_control(root, revision):
    # Source and JS prerequisites were installed before CE started. Do not fetch missing blobs.
    env = {"PATH": os.environ["PATH"], "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_LAZY_FETCH": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "FORGE_TEST_GRAPHQL_RUN": str(uuid4()), "E8_FORGE_SHA": revision}
    require(run("git", "-C", root / "source", "rev-parse", "HEAD", env=env).strip() == UPSTREAM)
    bundle = root / "operations.json"
    require(not bundle.exists())
    run(*documents(root), "--browser-operations", "--paired", "--output", bundle, env=env)
    queries = json.loads(bundle.read_bytes())
    require(len(queries) == 67 and len({row["name"] for row in queries}) == 67
            and queries[-1]["name"] == "mergeRequestSetSubscription")
    return env | {"FORGE_TEST_GRAPHQL_OPERATIONS": str(bundle)}


def comparison(report, env, digest):
    require(report["upstream"] == UPSTREAM and report["candidate"] == env["E8_FORGE_SHA"]
            and report["run"] == env["FORGE_TEST_GRAPHQL_RUN"] and report["binary_sha256"] == digest
            and report["bundle_sha256"] == hashlib.sha256(Path(env["FORGE_TEST_GRAPHQL_OPERATIONS"]).read_bytes()).hexdigest())
    require(report["page_queries"] == 66 and report["mutations"] == 1
            and report["requests_executed"] == {"ce": 136, "forge": 136} and len(report["rows"]) == 136)
    rows = report["rows"]
    inventory = json.loads((ROOT / "tests/fixtures/ce-19.6.2/ce-graphql-19.6.2.json").read_bytes())
    expected = [("mergeRequestSetSubscription", role) for role in ("reporter", "reporter", "reporter", "revoked")]
    expected += [(op["name"], role) for op in inventory["browser"]["observed_operations"]
                 for role in ("owner", "revoked")]
    require([(r["name"], r["role"]) for r in rows] == expected)
    known = [row for row in rows if row["status"] == "known_ce_missing_field"]
    require(len(known) == 2 and {row["role"] for row in known} == {"owner", "revoked"}
            and all(row["name"] == "projectGenerateDescriptionPermissions" for row in known))
    matches = sum(row["status"] == "match" for row in rows)
    differences = sum(row["status"] == "different" for row in rows)
    require(matches + differences + len(known) == len(rows) and differences == report["differences"])
    return {"stage": "graphql.compare", "measured_per_side": len(rows), "expected_per_side": 136,
            "known_ce_missing_field": len(known), "matched": matches, "differences": differences,
            "bundle_sha256": report["bundle_sha256"]}


def compare(root, env, digest):
    output = root / "comparison.json"
    require(not output.exists())
    stage("graphql.compare", "both", 136)
    result = subprocess.run([*documents(root), "--compare-responses", "--ce-responses", root / "ce.json",
                             "--forge-responses", root / "forge.json", "--output", output],
                            capture_output=True, env=env, timeout=120)
    report = comparison(json.loads(output.read_bytes()), env, digest)
    print(json.dumps(report), flush=True)
    return result.returncode == 0 and not report["differences"]


def exercise(profile):
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(re.fullmatch(r"[a-f0-9]{40}", revision))
    require(revision == os.environ.get("GITHUB_SHA") and os.environ.get("GITHUB_REF") == "refs/heads/main")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch")
    executable = server_test() if profile != "readme" else None
    with open(ROOT / "target/debug/forge-server", "rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    results = []
    if profile == "graphql":
        stage("graphql.bundle", "both", 67)
        root = Path(os.environ["RUNNER_TEMP"]) / "paired-graphql"
        control = graphql_control(root, revision)
    with disposable(peer=True) as private:
        for name in PROFILES[profile]:
            for side in ("forge", "ce"):
                env = environment(private, side)
                if profile == "graphql":
                    env.update(control, FORGE_TEST_GRAPHQL_EVIDENCE=str(root / f"{side}.json"))
                results.append(check(name, side, env, executable))
    if profile == "graphql" and all(results):
        results.append(compare(root, control, digest))
    expected = len(PROFILES[profile]) * 2 + int(profile == "graphql")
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
