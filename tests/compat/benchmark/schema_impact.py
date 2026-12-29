"""D02. Capture and independently verify the impact of controlled PostgreSQL differences."""
import argparse
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile

import ledger
import schema
import snapshot

FILES = ("schema.py", "schema_inventory.sql", "snapshot.py", "ledger.py", "schema_impact.py",
         "schema_impact.sql", "schema_impact.json")
TITLE = ("column", "public", "issues", "title")
RANK = ("column", "public", "issues", "rank")
ENUM = ("enum", "public", "", "priority")
READBACK = """
 SELECT json_build_object(
   'projects', (SELECT json_agg(id ORDER BY id) FROM projects),
   'issues', (SELECT json_agg(json_build_array(id,project_id,iid,rank) ORDER BY id) FROM issues),
   'sequence', (SELECT json_build_array(last_value,is_called) FROM projects_id_seq))
"""
CHANGES = b"""
 ALTER TABLE issues DROP COLUMN title;
 ALTER TABLE issues ALTER COLUMN rank SET DEFAULT 'high';
 ALTER TYPE priority ADD VALUE 'critical';
 INSERT INTO issues(id,project_id,iid) VALUES (3,1,1),(4,33,2);
 SELECT setval('projects_id_seq',0,true);
 UPDATE _sqlx_migrations SET checksum=decode(repeat('00',48),'hex') WHERE version=1;
"""


def exact(value, expected):
    ledger.require(ledger.encode(value) == ledger.encode(expected), "inconsistent control")


def bind(driver):
    ledger.hexadecimal(driver, 40)
    ledger.require(schema.git(schema.ROOT, "cat-file", "-t", driver).strip() == b"commit", "not a commit")
    inputs = {}
    for name in FILES:
        path = (schema.HERE / name).relative_to(schema.ROOT)
        blob = schema.git(schema.ROOT, "cat-file", "blob", f"{driver}:{path}")
        ledger.require(blob == ledger.read_file(schema.HERE, name), "driver drift")
        inputs[name] = blob
    manifest = ledger.decode(inputs["schema_impact.json"])
    fixture = inputs["schema_impact.sql"]
    ledger.fields(manifest, ("version", "fixture_sha384", "rules"))
    exact(manifest["version"], 1)
    exact(manifest["fixture_sha384"], hashlib.sha384(fixture).hexdigest())
    files = {name: ledger.digest(data) for name, data in inputs.items()}
    return dict(driver=driver, files=files), manifest, fixture


def observe(env):
    ro = dict(env, PGOPTIONS="-c default_transaction_read_only=on")
    read_only = snapshot.sql(ro, "SHOW transaction_read_only").strip() == b"on"
    ledger.require(read_only, "writable observation")
    objects = schema.inventory(ro)
    catalog = [[*key, {field: objects[key][field]}] for key, field in
               ((RANK, "default"), (ENUM, "labels"), (TITLE, "type")) if key in objects]
    probes = {"title": schema.PROBES["shared.issue_iid"], "critical": "SELECT 'critical'::priority"}
    checks = {name: schema.run_sql(ro, f"BEGIN READ ONLY; PREPARE probe AS {text}; ROLLBACK;".encode(),
                                  allow_failure=True) for name, text in probes.items()}
    return dict(catalog=catalog, checks=checks, postgres=objects["database", "", "", ""]["version"],
                rows=ledger.decode(snapshot.sql(ro, READBACK)), scope=schema.scope(ro, "id"),
                sqlx=schema.sqlx_history(ro), read_only=read_only)


def catalog(sample, changed):
    entries = sample["catalog"]
    objects = {tuple(row[:4]): row[4] for row in entries}
    ledger.require(len(objects) == len(entries) and all(len(row) == 5 for row in entries), "ambiguous catalog")
    priority = "high" if changed else "normal"
    expected = {RANK: {"default": f"'{priority}'::priority"},
                ENUM: {"labels": ["normal", "high"] + (["critical"] if changed else [])}}
    if not changed:
        expected[TITLE] = {"type": "text"}
    exact(sorted([*key, row] for key, row in objects.items()), sorted([*key, row] for key, row in expected.items()))
    exact(sample["checks"], dict(title="42703" if changed else "prepared", critical="prepared" if changed else "22P02"))
    return objects


def scope(sample, changed):
    """Rebuild the aggregate integrity probe from independently observed IDs and sequence state."""
    rows = sample["rows"]
    issues = [[1, 1, 1, "normal"], [2, 2, 1, "normal"]]
    if changed:
        issues.extend([[3, 1, 1, "high"], [4, 33, 2, "high"]])
    exact(rows, dict(projects=[1, 2], issues=issues, sequence=[0 if changed else 2, True]))
    projects = Counter(rows["projects"])
    pairs = Counter((project, iid) for _, project, iid, _ in rows["issues"])
    reused = Counter(iid for _, iid in pairs)
    orphans = sum(n for (project, _), n in pairs.items() if project not in projects)
    duplicates = sum(n > 1 for n in pairs.values())
    last, called = rows["sequence"]
    next_id = last + int(called)
    risks = []
    if duplicates:
        risks.append("issues.project_id+iid duplicate in project")
    if orphans:
        risks.append("issues.project_id missing parent")
    if next_id in projects:
        risks.append("projects.id sequence behind allocation")
    observed = dict(projects=projects.total(), null_ids=projects[None],
                    duplicate_ids=sum(n > 1 for key, n in projects.items() if key is not None),
                    issues=len(issues), orphans=orphans, duplicate_iids=duplicates,
                    iids_in_multiple_projects=sum(n > 1 for n in reused.values()),
                    sequence="public.projects_id_seq", maximum=max(projects), next=next_id,
                    occupied=next_id in projects, risks=risks)
    exact(sample["scope"], observed)
    return dict(sequence=dict(last_value=last, is_called=called, next=next_id, occupied=next_id in projects),
                orphan=[dict(id=i, project_id=p) for i, p, _, _ in rows["issues"] if p not in projects],
                duplicate=[dict(project_id=p, iid=iid, rows=n) for (p, iid), n in pairs.items() if n > 1],
                reuse=dict(iid=1, projects=sorted(p for p, iid in pairs if iid == 1), valid=duplicates == 0))


def inspect(sample, changed, checksum):
    ledger.fields(sample, ("catalog", "checks", "postgres", "rows", "scope", "sqlx", "read_only"))
    ledger.require(sample["read_only"] is True and re.fullmatch(r"[1-9][0-9]{5}", sample["postgres"]),
                   "invalid PostgreSQL observation")
    integrity = scope(sample, changed)
    exact(sample["sqlx"], [[1, True, "0"*96 if changed else checksum]])
    failures = schema.check_history({1: {"sha384": checksum}}, sample["sqlx"])
    exact(failures, [dict(version=1, problem="checksum", scenario="SQLx bootstrap")] if changed else [])
    objects = catalog(sample, changed)
    values = dict(missing_title=dict(type=objects.get(TITLE, {}).get("type"), probe=sample["checks"]["title"]),
                  extra_priority=dict(labels=objects[ENUM]["labels"], critical_cast=sample["checks"]["critical"]),
                  changed_rank=dict(default=objects[RANK]["default"], stored=sample["rows"]["issues"][-1][3]),
                  reset_sequence=integrity["sequence"], orphan=integrity["orphan"],
                  duplicate=integrity["duplicate"], checksum=sample["sqlx"][0][2])
    return objects, values, integrity["reuse"]


def report(inputs, baseline, changed):
    binding, manifest, _ = inputs
    exact(baseline["postgres"], changed["postgres"])
    original, before, valid_reuse = inspect(baseline, False, manifest["fixture_sha384"])
    altered, after, _ = inspect(changed, True, manifest["fixture_sha384"])
    delta = schema.compare(original, altered)["changes"]
    exact(delta, [dict(zip(schema.KEY, key), fields=fields, status=status) for key, fields, status in (
        (RANK, ["default"], "changed"), (TITLE, [], "ce_only"), (ENUM, ["labels"], "changed"))])
    ledger.fields(manifest["rules"], before)
    findings = []
    for key, value in before.items():
        rule = manifest["rules"][key]
        ledger.fields(rule, ("control", "path", "impact", "first_scenario"))
        ledger.require(all(isinstance(v, str) and v for v in rule.values()), "incomplete rule")
        findings.append(dict(rule, before=value, after=after[key]))
    return dict(kind="schema_impact", version=1, binding=binding, synthetic=True, behavioral_passes=0,
                baseline=baseline, changed=changed, findings=findings, cross_project_reuse=valid_reuse)


def capture(args, inputs):
    path = args.out.absolute()
    ledger.require(path.resolve() == path and not path.is_relative_to(schema.ROOT)
                   and not path.exists() and path.parent.is_dir(), "unsafe destination")
    _, manifest, fixture = inputs
    with tempfile.TemporaryDirectory(prefix="d02-") as work, snapshot.cluster(Path(work)) as env:
        schema.run_sql(env, fixture)
        checksum = manifest["fixture_sha384"]
        snapshot.sql(env, f"INSERT INTO _sqlx_migrations VALUES(1,true,decode('{checksum}','hex'))")
        baseline = observe(env)
        schema.run_sql(env, CHANGES)
        changed = observe(env)
    ledger.require(bind(args.driver) == inputs, "driver changed during run")
    data = report(inputs, baseline, changed)
    raw = ledger.encode(data)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(raw)
    return data, ledger.digest(raw)


def verify(args, inputs):
    ledger.hexadecimal(args.receipt)
    raw = ledger.read_file(args.report.parent, args.report.name)
    ledger.require(ledger.digest(raw) == args.receipt, "changed report")
    saved = ledger.decode(raw)
    expected = report(inputs, saved["baseline"], saved["changed"])
    exact(saved, expected)
    return expected, args.receipt


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("capture", "verify"):
        parser = modes.add_parser(mode, allow_abbrev=False)
        parser.add_argument("--driver", required=True)
        if mode == "capture":
            parser.add_argument("--out", type=Path, required=True)
        else:
            parser.add_argument("--report", type=Path, required=True)
            parser.add_argument("--receipt", required=True)
    args = cli.parse_args(argv)
    try:
        action = capture if args.mode == "capture" else verify
        data, receipt = action(args, bind(args.driver))
    except (snapshot.CheckpointError, subprocess.SubprocessError, OSError, TypeError, KeyError, ValueError,
            RuntimeError, IndexError, AttributeError):
        print('{"kind":"schema_impact","error":"inconclusive_evidence"}')
        return 2
    summary = {k: data[k] for k in ("kind", "synthetic", "behavioral_passes", "cross_project_reuse", "findings")}
    print(ledger.encode(dict(summary, receipt=receipt, driver=args.driver)).decode().rstrip())
    return 0


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
