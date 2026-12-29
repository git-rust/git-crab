#!/usr/bin/env python3
"""D07. Rehearse a fenced rollback with an independent, synthetic client ledger."""
import argparse
from collections import Counter
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

import ledger
import migration
import snapshot

IDS = (3, 4, 5)
OPERATIONS = tuple(f"write-{i}" for i in IDS)
PHASES = ("direct_b", "direct_c", "migration_only", "converted_forward", "converted_reverse", "converted_round_b")
COPY_OUT = """COPY (
  SELECT 'project' AS kind, to_jsonb(p) AS body FROM projects p WHERE id <> 1
  UNION ALL SELECT 'outbox', to_jsonb(o) FROM outbox o WHERE id NOT IN (12,13)
) TO STDOUT WITH (FORMAT binary)"""


class Mismatch(snapshot.CheckpointError):
    def __init__(self, leg, discrepancies):
        super().__init__("recovery mismatch")
        self.leg = leg
        self.discrepancies = discrepancies


def multiplicity_errors(expected, observed):
    counts = Counter(entry["operation"] for entry in observed)
    errors = []
    for key in expected:
        if not counts[key]:
            errors.append(dict(operation=key, kind="lost"))
    for key, count in counts.items():
        if key not in expected:
            errors.append(dict(operation=key, kind="unauthorized"))
        if count > 1:
            errors.append(dict(operation=key, kind="duplicate", count=count))
    return errors


def pair_effects(projects, events, leg):
    """Count each store independently to avoid multiplying duplicates in a join."""
    errors = [dict(error, store=store) for store, rows in (("projects", projects), ("outbox", events))
              for error in multiplicity_errors(OPERATIONS, rows)]
    if errors:
        raise Mismatch(leg, errors)
    receipts = {event["operation"]: event for event in events}
    return [{**project, **receipts[project["operation"]]} for project in projects]


def compare(accepted, observed, leg):
    """Match logical IDs before hashing, so duplicates cannot cancel missing effects."""
    expected = {entry["operation"]: entry for entry in accepted}
    snapshot.require(len(expected) == len(accepted) and tuple(expected) == OPERATIONS,
                     "incomplete acknowledgement ledger")
    errors = multiplicity_errors(expected, observed)
    for entry in observed:
        original = expected.get(entry["operation"])
        if original and ledger.encode(original) != ledger.encode(entry):
            errors.append(dict(operation=entry["operation"], kind="changed"))
    if errors:
        raise Mismatch(leg, errors)
    return [ledger.digest(ledger.encode(entry)) for entry in sorted(observed, key=lambda x: x["operation"])]


@contextmanager
def receiver(checkpoint, receipt, systems):
    """Restore the same D01 base each time. The parked origin stays stopped."""
    record = checkpoint.verify(receipt)
    snapshot.require(not (checkpoint.home/"parked/pg/postmaster.pid").exists(), "origin online")
    with tempfile.TemporaryDirectory(dir=checkpoint.home, prefix="trial-") as raw:
        with snapshot.cluster(Path(raw)) as env:
            identifier = snapshot.system_id(env)
            snapshot.require(identifier not in systems, "database reused")
            systems.add(identifier)
            snapshot.sql(env, "CREATE ROLE app_writer LOGIN")
            snapshot.invoke(env, "pg_restore", "--single-transaction", "--exit-on-error", "--no-owner",
                            "-d", "postgres", checkpoint.archive/snapshot.LAYERS[0])
            bundle = checkpoint.archive/snapshot.LAYERS[1]
            snapshot.git(env, "bundle", "verify", bundle)
            refs = snapshot.git(env, "bundle", "unbundle", bundle).decode().splitlines()
            snapshot.require({line.split()[1] for line in refs} == snapshot.REFS, "unexpected base refs")
            for line in refs:
                oid, ref = line.split()
                snapshot.git(env, "update-ref", ref, oid)
            snapshot.require(snapshot.witness(env, checkpoint.marker) == record["witness"], "wrong base")
            snapshot.require(snapshot.sql(env, "SELECT marker FROM projects WHERE id=1", writer=True).strip()
                             == checkpoint.marker.encode(), "reader unavailable")
            yield env
    checkpoint.verify(receipt)


def append(stream, status, entry):
    stream.write(ledger.encode(dict(status=status, value=entry)))
    stream.flush()
    os.fsync(stream.fileno())


def submit(env, stream, number):
    """Send an overwrite and its SQL receipt. Discard the last response deliberately."""
    snapshot.require(type(number) is int and number in IDS, "invalid scenario")
    op = f"write-{number}"
    payload = bytes([number])*4096
    parent = snapshot.git(env, "rev-parse", "HEAD").strip().decode()
    marker = snapshot.git(env, "rev-parse", "HEAD:marker").strip()
    blob = snapshot.git(env, "hash-object", "-w", "--stdin", data=payload).strip()
    tree = snapshot.git(env, "mktree", data=b"100644 blob "+marker+b"\tmarker\n100644 blob "+blob+b"\tasset.bin\n")
    head = snapshot.git(env, "commit-tree", tree.strip(), "-p", parent, "-m", op).strip().decode()
    snapshot.require(re.fullmatch("[0-9a-f]{40,64}", head), "unexpected fixture object")
    entry = dict(operation=op, project=number, receipt=11+number, pending=True, head=head,
                 parent=parent, payload_sha256=ledger.digest(payload))
    append(stream, "intent", entry)
    snapshot.git(env, "update-ref", "refs/heads/main", head, parent)
    if number == IDS[0]:
        snapshot.git(env, "update-ref", "-d", "refs/heads/topic")
    sql = f"""BEGIN;
      INSERT INTO projects(marker,head) VALUES ('{op}','{head}') RETURNING id;
      INSERT INTO outbox VALUES ({11+number},'{op}',true);
      COMMIT"""
    if number == IDS[-1]:
        # A fresh connection must settle this operation from durable state.
        subprocess.run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "app_writer", "-c", sql],
                       env=env, cwd=env["HOME"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=False)
        append(stream, "response_discarded", entry)
    else:
        snapshot.require(snapshot.sql(env, sql, writer=True).strip() == str(number).encode(), "unexpected response")
        append(stream, "acknowledged", entry)


def accepted(path):
    return accepted_events([ledger.decode(row) for row in path.read_bytes().splitlines()])


def accepted_events(events):
    snapshot.require(len(events) == 2*len(IDS)+1, "incomplete ledger")
    result = []
    for index, n in enumerate(IDS):
        intent, response = events[2*index:2*index+2]
        status = "response_discarded" if n == IDS[-1] else "acknowledged"
        snapshot.require(intent["status"] == "intent" and response["status"] == status
                         and ledger.encode(intent["value"]) == ledger.encode(response["value"]),
                         "ledger response mismatch")
        result.append(intent["value"])
    snapshot.require(events[-1]["status"] == "confirmed_by_read"
                     and ledger.encode(events[-1]["value"]) == ledger.encode(result[-1]),
                     "unsettled write")
    return result


def readback(env, marker, base, tag, leg):
    """Reconstruct operation bytes from the database, Git tree and parent chain."""
    snapshot.git(env, "fsck", "--full", "--strict")
    # Exclude only the checkpoint rows. A replay may have an explicitly assigned low ID.
    projects = migration.records(env, """SELECT marker AS operation, id AS project, head
        FROM projects WHERE id<>1 ORDER BY id""")
    events = migration.records(env, """SELECT operation, id AS receipt, pending
        FROM outbox WHERE id NOT IN (12,13) ORDER BY id""")
    rows = pair_effects(projects, events, leg)
    # Reading last_value alone cannot distinguish setval(5, false) from a consumed ID.
    if snapshot.sql(env, """SELECT last_value=5 AND is_called AND seqincrement=1 AND seqmax>5
        AND seqcache=1 AND NOT seqcycle AND seqrelid=pg_get_serial_sequence('projects','id')::regclass
        FROM projects_id_seq CROSS JOIN pg_sequence WHERE seqrelid='projects_id_seq'::regclass""").strip() != b"t":
        raise Mismatch(leg, [dict(store="projects_id_seq", operation="next_project_id", kind="changed")])
    for row in rows:
        oid = row["head"]
        if oid is not None:
            snapshot.require(re.fullmatch("[0-9a-f]{40,64}", oid), "invalid object ID")
            row["parent"] = snapshot.git(env, "rev-parse", oid+"^").strip().decode()
            row["payload_sha256"] = ledger.digest(snapshot.git(env, "cat-file", "blob", oid+":asset.bin"))
    # Catch changes which preserve all of the per-operation rows.
    refs = {ref: oid for oid, ref in [line.split() for line in
            snapshot.git(env, "show-ref").decode().splitlines()]}
    snapshot.require(set(refs) == {"refs/heads/main", "refs/tags/v1"} and refs["refs/tags/v1"] == tag
                     and snapshot.git(env, "symbolic-ref", "HEAD").strip() == b"refs/heads/main"
                     and snapshot.git(env, "show", "HEAD:marker") == marker.encode(), "unexpected refs or marker")
    ancestry = snapshot.git(env, "rev-list", "--reverse", base+"..HEAD").decode().splitlines()
    snapshot.require(len(ancestry) == len(IDS) and ancestry[-1] == refs["refs/heads/main"], "unexpected history")
    snapshot.require(snapshot.sql(env, """SELECT
        (SELECT count(*) FROM accounts)=1 AND (SELECT count(*) FROM issues)=1 AND
        has_table_privilege('app_writer', 'projects', 'UPDATE') AND
        NOT has_table_privilege('app_writer', 'accounts', 'UPDATE') AND
        EXISTS(SELECT FROM issues WHERE id=11 AND author_id=10 AND project_id=1) AND
        NOT EXISTS (SELECT FROM projects WHERE id=2) AND
        EXISTS(SELECT FROM outbox WHERE id=12 AND operation='deleted:2' AND pending) AND
        EXISTS(SELECT FROM outbox WHERE id=13 AND operation='checkpoint:1' AND NOT pending) AND
        (SELECT count(*) FROM outbox WHERE id<=13)=2""").strip() == b"t", "baseline drift")
    snapshot.require(snapshot.sql(env, "SELECT marker,head FROM projects WHERE id=1").strip().decode()
                     == marker+"|"+base, "base identity changed")
    return rows, ancestry


def reconcile(expected, rows, ancestry, leg):
    hashes = compare(expected, rows, leg)
    snapshot.require([row["head"] for row in expected] == ancestry, "unreachable or reordered history")
    return hashes


def export_delta(env, home, base):
    bundle = home/"delta.bundle"
    snapshot.git(env, "bundle", "create", bundle, "refs/heads/main", "^"+base)
    bundle.chmod(0o400)
    data = snapshot.sql(env, COPY_OUT)
    refs = snapshot.git(env, "for-each-ref", "--format=%(refname)").decode().splitlines()
    return dict(bundle=snapshot.layer(bundle), database=ledger.digest(data),
                deleted_refs=sorted(snapshot.REFS.difference(refs))), data


def apply_delta(env, home, base, delta, data):
    bundle = home/"delta.bundle"
    snapshot.require(snapshot.layer(bundle) == delta["bundle"] and ledger.digest(data) == delta["database"]
                     and delta["deleted_refs"] == ["refs/heads/topic"], "unverified delta")
    snapshot.git(env, "bundle", "verify", bundle)
    remote = snapshot.git(env, "bundle", "unbundle", bundle).decode().splitlines()
    snapshot.require(len(remote) == 1 and remote[0].split()[1] == "refs/heads/main", "unexpected delta ref")
    head = remote[0].split()[0]
    snapshot.git(env, "update-ref", "refs/heads/main", head, base)
    for ref in delta["deleted_refs"]:
        snapshot.git(env, "update-ref", "-d", ref)
    # Reconstruct both tables together, using only the exported database bytes.
    # The target sequence allocates IDs independently and the readback verifies them.
    snapshot.invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "app_writer",
                    "-c", "BEGIN; CREATE TEMP TABLE delta(kind text, body jsonb)",
                    "-c", "COPY delta FROM STDIN WITH (FORMAT binary)",
                    "-c", """INSERT INTO projects(marker,head)
                              SELECT body->>'marker', body->>'head' FROM delta WHERE kind='project'
                              ORDER BY (body->>'id')::int;
                             INSERT INTO outbox(id,operation,pending)
                              SELECT (body->>'id')::int, body->>'operation', (body->>'pending')::boolean
                              FROM delta WHERE kind='outbox';
                             COMMIT""", data=data)


def exercise(timeline=None):
    if timeline is None:
        timeline = {}

    def mark(name):
        timeline[name] = time.monotonic_ns()
        return timeline[name]

    mark("started")
    with tempfile.TemporaryDirectory(prefix="d07-") as raw:
        home = Path(raw)
        snapshot.require(shutil.disk_usage(home).free >= 630*1024**2, "insufficient scratch")
        checkpoint = snapshot.Checkpoint(home, "candidate")
        receipt = checkpoint.freeze()
        original = checkpoint.verify(receipt)
        base = original["witness"]["sql"]["relation"][1]
        systems = {original["system"]}
        client = home/"client.ndjson"
        mark("checkpoint")
        with receiver(checkpoint, receipt, systems) as env:
            tag = snapshot.git(env, "rev-parse", "refs/tags/v1").strip().decode()
            mark("receiver")
            with client.open("xb") as stream:
                for number in IDS:
                    submit(env, stream, number)
                    mark(f"write-{number}")
                start = mark("interrupted")
                snapshot.fence(env)
                frozen = mark("frozen")
                rows, ancestry = readback(env, checkpoint.marker, base, tag, "recovered")
                ambiguous = [row for row in rows if row["operation"] == "write-5"]
                snapshot.require(len(ambiguous) == 1, "unsettled write")
                append(stream, "confirmed_by_read", ambiguous[0])
            entries = accepted(client)
            recovered = reconcile(entries, rows, ancestry, "recovered")
            delta, data = export_delta(env, home, base)
            mark("recovered")
        mark("stopped")
        # The receiver has stopped before another writer can exist.
        with receiver(checkpoint, receipt, systems) as env:
            mark("restored")
            apply_delta(env, home, base, delta, data)
            mark("applied")
            rows, ancestry = readback(env, checkpoint.marker, base, tag, "rolled_back")
            rolled = reconcile(entries, rows, ancestry, "rolled_back")
            visible = snapshot.sql(env, "SELECT marker,head FROM projects WHERE id<>1 ORDER BY id", writer=True)
            snapshot.require(visible.decode().splitlines() == [e["operation"]+"|"+e["head"] for e in entries],
                             "reader unavailable")
            read = mark("read")
            # A fresh connection must see the row version returned by the writer.
            xid = snapshot.sql(env, "UPDATE projects SET marker=marker WHERE id=5 RETURNING xmin", writer=True).strip()
            visible_xid = snapshot.sql(env, "SELECT xmin FROM projects WHERE id=5", writer=True).strip()
            snapshot.require(xid.isdigit() and visible_xid == xid, "writer unavailable")
            complete = mark("write")
            rows, ancestry = readback(env, checkpoint.marker, base, tag, "rolled_back")
            post_write = reconcile(entries, rows, ancestry, "rolled_back")
            verified = mark("verified")
            snapshot.fence(env)
            mark("refenced")
        mark("finished")
        events = [ledger.decode(row) for row in client.read_bytes().splitlines()]
        return dict(profile="synthetic-pg-bare-git", live_ce="not_run", execution=dict.fromkeys(PHASES, "not_run"),
                    accepted=compare(entries, entries, "accepted"), recovered=recovered, rolled_back=rolled,
                    post_write=post_write, write_probe=dict(returned_xmin=xid.decode(), observed_xmin=visible_xid.decode()),
                    client_sha256=ledger.digest(client.read_bytes()), client_events=events,
                    implementation_sha256=ledger.digest(Path(__file__).read_bytes()), delta=delta,
                    postgres=original["witness"]["sql"]["version"], checkpoint=receipt,
                    explicit_acknowledgements=2, confirmed_by_read=1, independent_clusters=len(systems),
                    measured_ns=dict(receiver_fence=frozen-start, rollback_to_read=read-start,
                                     rollback_to_write=complete-start, rollback_verified=verified-start,
                                     source_freeze=original["freeze_ns"], initial_copy=original["copy_ns"]),
                    rpo_target="unset", rto_target="unset", readiness="unresolved")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--synthetic", action="store_true", required=True)
    cli.parse_args()

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        print(ledger.encode(exercise()).decode().strip())
    except Mismatch as error:
        print(ledger.encode(dict(error="mismatch", leg=error.leg, discrepancies=error.discrepancies)).decode().strip())
        raise SystemExit(1) from None
    except (snapshot.CheckpointError, KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        raise SystemExit("Synthetic recovery failed or unavailable") from None
