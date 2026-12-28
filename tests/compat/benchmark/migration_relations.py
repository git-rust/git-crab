"""D06. Recover missing portable IDs offline, replay cleanly and verify each relation."""
import argparse
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import subprocess
import tempfile

import ledger
import migration
import schema
import snapshot

KINDS = ("issues", "merge_requests", "labels", "milestones", "project_members")
PROJECTS = (42, 43)
COUNTEREXAMPLES = ("wrong_author", "wrong_link", "missing_digest")
TIME = migration.TIME
CREATED_MS = int(datetime.fromisoformat(TIME).timestamp()) * 1000


def fixture(project):
    """Three separate representations of one synthetic CE inventory."""
    base = project * 100
    owner, other = (1, 20) if project == 42 else (20, 1)
    label = dict(project_id=project, title="triage", type="ProjectLabel", created_at=TIME)
    milestone = dict(project_id=project, iid=1, title="release", created_at=TIME)
    member = dict(user_id=other, source_type="Project", access_level=30, created_at=TIME)
    source = dict(labels=[label], milestones=[milestone], project_members=[member],
                  issues=[], merge_requests=[])
    # IDs intentionally overlap across relation types. Both projects use issue IID 1.
    expected = dict(labels=[dict(label, id=base)], milestones=[dict(milestone, id=base)],
                    project_members=[dict(member, source_id=project, id=base, forge_import_restricted=True)],
                    issues=[], merge_requests=[])
    common = dict(project=project, created_ms=CREATED_MS)
    identities = [dict(kind="project", project=project),
                  dict(common, kind="labels", id=base, title="triage"),
                  dict(common, kind="milestones", id=base, iid=1),
                  dict(common, kind="project_members", id=base, user=other,
                       level=30, expires=None, restricted=True)]
    for kind, iid, actor, number in (("issues", 1, other, 1), ("issues", 2, None, 2),
                                      ("merge_requests", 1, other, 3)):
        issue = kind == "issues"
        parent_type = "Issue" if issue else "MergeRequest"
        field = "project_id" if issue else "target_project_id"
        parent = base + iid
        note = dict(project_id=project, noteable_type=parent_type, created_at=TIME, note="fixture",
                    discussion_id="discussion", author_id=actor)
        row = dict(iid=iid, created_at=TIME, author_id=owner, notes=[note], milestone=milestone,
                   label_links=[dict(label=label)])
        row[field] = project
        source[kind].append(row)
        restored_note = dict(note, id=base + 10 + number)
        if actor is None:
            restored_note["internal"] = True
        expected[kind].append(dict(row, id=parent, notes=[restored_note], milestone=dict(milestone, id=base),
                                   label_links=[dict(label=dict(label, id=base))]))
        identities.extend([dict(common, kind=kind, id=parent, iid=iid),
                           dict(common, kind="notes", id=restored_note["id"], parent=parent,
                                parent_type=parent_type, actor=actor, thread="discussion",
                                restricted=actor is None)])
    return source, identities, expected


def fingerprints(project, files):
    ledger.fields(files, KINDS)
    result = {}

    def record(kind, row):
        number = row["id"]
        ledger.require(type(number) is int and number > 0 and (kind, number) not in result,
                       "duplicate or invalid object")
        result[kind, number] = ledger.digest(ledger.encode(dict(project=project, kind=kind, row=row)))

    for kind in KINDS:
        for row in files[kind]:
            record(kind, row)
            for note in row.get("notes", []):
                record("notes", dict(note, parent=row["id"], relation=kind))
    return result


def compare(project, expected, actual):
    """Only trusted source IDs and digests can enter the external receipt."""
    ledger.require(bool(expected), "empty source")
    rows = []
    for key, digest in sorted(expected.items()):
        ledger.hexadecimal(digest)
        if key not in actual:
            status = "missing"
        elif actual[key] is None:
            status = "missing_digest"
        else:
            status = "restored" if digest == actual[key] else "changed"
        rows.append(dict(project=project, relation=key[0], source_id=key[1],
                         expected_sha256=digest, disposition=status))
    extra = len(actual.keys() - expected.keys())
    return dict(records=rows, unexpected=extra,
                exact=extra == 0 and all(r["disposition"] == "restored" for r in rows))


def readback(project, pins, rows, fault=None):
    """Mutate only a disposable in-memory readback, never either exported copy."""
    ledger.require(fault in (None, *COUNTEREXAMPLES), "unknown fault")
    if fault == "wrong_author":
        rows["issues"][0]["author_id"] = 20
    elif fault == "wrong_link":
        a, b = rows["issues"]
        a["notes"], b["notes"] = b["notes"], a["notes"]
    actual = fingerprints(project, rows)
    if fault == "missing_digest":
        actual["issues", rows["issues"][0]["id"]] = None
    return compare(project, pins, actual)


def read(folder):
    ledger.require({p.name for p in folder.iterdir()} == {kind + ".ndjson" for kind in KINDS},
                   "missing relation or partial output")
    return {kind: [ledger.decode(row) for row in ledger.read_file(folder, kind+".ndjson").splitlines()]
            for kind in KINDS}


def refusal_checks(invoke, work, source, identities):
    """The first issue can be resolved before the second fails."""
    note = next(r for r in identities if r["kind"] == "notes" and r["actor"] is None)
    conflict = deepcopy(source["issues"])
    conflict[-1]["id"] = 99999
    cases = [
        ("unmatched", [r for r in identities if r != note], source["issues"],
         b"no source identity matches"),
        ("ambiguous", identities + [note | {"id": 99999}], source["issues"],
         b"ambiguous source identity"),
        ("wrong_project", [r | {"project": 99999} for r in identities], source["issues"],
         b"identity manifest belongs to another project"),
        ("conflict", identities, conflict, b"existing record ID conflicts"),
    ]
    completed = []
    for name, entries, rows, error in cases:
        trial = work / name
        trial.mkdir()
        migration.rows(trial / "issues.ndjson", rows)
        migration.rows(trial / "identities.ndjson", entries)
        output = trial / "prepared"
        output.mkdir()
        invoke(trial, "issues", output, error)
        snapshot.require(not any(output.iterdir()), "partial output after refusal")
        completed.append(name)
    return completed


def project_run(env, binary, project, fault):
    source, identities, expected = fixture(project)
    pins = fingerprints(project, expected)
    home = Path(env["HOME"]) / str(project)
    home.mkdir()
    migration.rows(home / "identities.ndjson", identities)
    for kind, rows in source.items():
        migration.rows(home / (kind+".ndjson"), rows)
    frozen = {path: ledger.digest(path.read_bytes()) for path in home.iterdir()}

    def invoke(folder, kind, output, refusal=None):
        name = kind + ".ndjson"
        migration.cli(env, binary, "prepare-export-relation", "--source", folder / name,
                      "--identities", folder / "identities.ndjson", "--source-project", str(project),
                      "--output", output / name, refusal=refusal)

    refused = refusal_checks(invoke, home, source, identities)
    original, clean = home / "original", home / "clean"
    original.mkdir()
    clean.mkdir()
    for kind in KINDS:
        # Discard stdout. A fresh process must refuse to replace a published file.
        invoke(home, kind, original)
        path = original / (kind + ".ndjson")
        before = path.stat()
        invoke(home, kind, original, b"File exists")
        after = path.stat()
        snapshot.require(before.st_ino == after.st_ino and before.st_mtime_ns == after.st_mtime_ns,
                         "existing output rewritten")
        invoke(home, kind, clean)
        snapshot.require(path.read_bytes() == (clean / path.name).read_bytes(), "changed retry")
    receipts = readback(project, pins, read(original))
    snapshot.require(readback(project, pins, read(clean)) == receipts, "changed readback")
    if fault and receipts["exact"]:
        receipts = readback(project, pins, read(clean), fault)
    snapshot.require(all(ledger.digest(path.read_bytes()) == digest for path, digest in frozen.items()),
                     "source changed")
    return dict(project=project, **receipts, rejected=refused, refused_overwrites=len(KINDS),
                clean_retries=len(KINDS))


def run(binary, digest, candidate, fault=None):
    ledger.hexadecimal(candidate, 40)
    ledger.hexadecimal(digest)
    migration.verify_binary(binary, digest)
    sources = {path: ledger.digest(schema.git(schema.ROOT, "cat-file", "blob", candidate+":"+path))
               for path in ("src/import_identities.rs", "scripts/export-project-identities.sql")}
    with tempfile.TemporaryDirectory(prefix="d06-id-") as home:
        env = migration.offline(home)
        results = [project_run(env, binary, p, fault if p == 42 else None) for p in PROJECTS]
    migration.verify_binary(binary, digest)
    return dict(kind="portable_relation_recovery", synthetic=True, ce_target=ledger.CE,
                driver=schema.git(schema.ROOT, "rev-parse", "HEAD").decode().strip(),
                implementation_sha256=ledger.digest(Path(__file__).read_bytes()), candidate=candidate,
                candidate_files=sources, binary_sha256=digest, results=results, behavioral_passes=0,
                counterexample=fault, exact=all(p["exact"] for p in results),
                live_export="not_run", database_import="not_run", paired=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--counterexample", choices=COUNTEREXAMPLES)
    args = parser.parse_args()
    try:
        result = run(args.binary.resolve(strict=True), args.binary_sha256, args.candidate,
                     args.counterexample)
    except snapshot.CheckpointError as error:
        print(ledger.encode(dict(kind="portable_relation_recovery", error=str(error))).decode().rstrip())
        return 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print('{"kind":"portable_relation_recovery","error":"invalid_input_or_lab_failure"}')
        return 2
    print(ledger.encode(result).decode().rstrip())
    return int(not result["exact"])


if __name__ == "__main__":
    raise SystemExit(main())
