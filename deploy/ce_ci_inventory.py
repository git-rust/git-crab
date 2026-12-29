"""Reconcile both tags on a disposable CE project before importing the completed checkpoint."""
import json

from ce_lab import require, run
from ce_review_control import matches_id, same_payload

PENDING = "inventory-only"
# The export deliberately omits a trigger whose strategy GitCrab cannot preserve.
BRIDGE = f"""
inventory:
  rules:
    - if: '$CI_COMMIT_TAG == "{PENDING}"'
      when: manual
      allow_failure: true
  trigger:
    include:
      - local: inventory-child.yml
    strategy: depend
"""


def reconcile(completed, rows, pipeline, build, bridge):
    """Match the SQL identities with the independent REST observations on both tags."""
    require(len(rows) == 2 and all(type(n) is int and n > 0 for n in (pipeline, build, bridge)))
    first, pending = rows
    job, = completed["jobs"]
    exported = {k: v for k, v in job.items() if k != "unarchived_trace"}
    require(same_payload(first, completed | dict(jobs=[exported])))
    require(matches_id(pending["project_id"], completed["project_id"]) and pending["sha"] == completed["sha"]
            and pending["tag"] is True and pending["ref"] == PENDING
            and matches_id(pending["id"], pipeline) and pipeline != first["id"]
            and pending["status"] == "pending" and pending["finished_at"] is None)
    jobs = {j["type"]: j for j in pending["jobs"]}
    require(len(pending["jobs"]) == 2 and jobs.keys() == {"Ci::Build", "Ci::Bridge"}
            and len({job["id"], build, bridge}) == 3)
    for kind, number, status in (("Ci::Build", build, "pending"), ("Ci::Bridge", bridge, "manual")):
        row = jobs[kind]
        require(matches_id(row["id"], number) and row["status"] == status and row["artifacts"] == []
                and "trigger" not in row)


def capture(directory, api, cid, completed, capture_variables):
    from ci_deployments import wait_for
    from ce_import import ROOT, stage

    project = completed["project_id"]
    scope = f"/projects/{project}"
    api(scope + "/repository/tags", "POST", {"tag_name": PENDING, "ref": completed["sha"]}, 201)
    second, = wait_for(lambda: api(scope + "/pipelines?ref=" + PENDING), "second tag")
    path = scope + f"/pipelines/{second['id']}"
    wait_for(lambda: api(path)["status"] == "pending", "unclaimed pipeline")

    def job(route, status):
        jobs = api(path + route)
        if jobs:
            row, = jobs
            if row["status"] == status:
                return row
        return None

    build = wait_for(lambda: job("/jobs?include_retried=true", "pending"), "unclaimed build")
    bridge = wait_for(lambda: job("/trigger_jobs", "manual"), "manual bridge")
    require(bridge["downstream_pipeline"] is None)
    stage("ce.pending-tag", 1)

    def query(script):
        return run("docker", "exec", "-i", cid, "gitlab-psql", "-XqAt", "-d", "gitlabhq_production",
                   "-v", f"project_id={project}", data=(ROOT / "scripts" / script).read_bytes())

    # No worker polls this runner. Reject any source drift around the independent reads.
    snapshot = query("export-project-ci-history.sql")
    rows = [json.loads(line) for line in snapshot.splitlines() if line.strip()]
    reconcile(completed, rows, second["id"], build["id"], bridge["id"])
    full = directory / "full"
    full.mkdir(mode=0o700)
    capture_variables(full, api, *rows)
    inventory = query("export-ci-inventory.sql")
    require(query("export-project-ci-history.sql") == snapshot)
    (full / "inventory.json").write_text(inventory)
    (full / "ci.ndjson").write_text("".join(json.dumps(row) + "\n" for row in (completed, rows[1])))
    stage("ce.project-inventory", 2)


def preview(directory, history, cli, state, counts):
    """Reject live work, omitted variables and partial exports for distinct reasons."""
    before = state()
    full = directory / "full"
    expected = counts | dict(pipelines=2, jobs=3, bridges=1, variable_snapshots=2)
    rejected = dict(invalid_pipeline_record=1, nonterminal_pipeline=1, unsupported_job_state=2,
                    missing_or_unexpected_bridge_definition=1)
    filtered = dict(pipeline_inventory_mismatch=1, build_inventory_mismatch=1, bridge_inventory_mismatch=1)
    for source, variables, totals, reasons in (
            (full, full, expected, rejected),
            (full, directory, expected | dict(variable_snapshots=1), rejected | dict(missing_variable_snapshot=1)),
            (directory, directory, counts, filtered)):
        args = history.copy()
        for option, value in (("--source", source / "ci.ndjson"), ("--variables-snapshot", variables / "variables.json"),
                              ("--project-inventory", full / "inventory.json")):
            args[args.index(option) + 1] = value
        result = cli(*args, "--preflight", check=False)
        report = json.loads(result.stdout)
        require(result.returncode != 0 and report["passed"] is False
                and same_payload(report["counts"], totals) and same_payload(report["blockers"], reasons)
                and state() == before)
    return dict(pipelines=2, builds=2, bridges=1, jobs=3, rejected_jobs=2, variable_snapshots=2,
                artifacts=counts["artifacts"], preflights=3, blockers=rejected)
