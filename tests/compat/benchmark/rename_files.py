"""R00. Connect proof.txt to its Git history after a private path changes hands."""

import base64
import hashlib
from urllib.parse import quote

import ledger
import rename_data as data
from rename_reclaim import POST
from rest_requests import DENIED


CONTROL = "reclaimed.restart.claim_files.replacement.path.owner"
PATHS = {"source": data.FINAL, "fork": data.FORK, "replacement": data.OLD}
BLOB = hashlib.sha1(b"blob %d\0" % len(data.PROOF) + data.PROOF, usedforsecurity=False).hexdigest()


def schedule(access):
    for project, inherited in (("source", "maintainer"), ("fork", None), ("replacement", "reporter")):
        for lookup in ("id", "path"):
            for actor in ("owner", "reporter", "maintainer", "outsider"):
                allowed = actor in ("owner", inherited)
                if allowed or access:
                    label = f"claim_files.{project}.{lookup}.{actor}"
                    yield label, project, lookup, actor, 200 if allowed else 404


def evidence(body, ref, heads):
    # All three repositories have the same Git blob. Only the replacement has a new commit.
    history = next(
        (name for name, head in heads.items()
         if data.matches(body, dict(commit_id=head, last_commit_id=head))),
        "unexpected",
    )
    metadata = dict(file_name="proof.txt", file_path="proof.txt", size=len(data.PROOF),
                    execute_filemode=False, ref=ref, blob_id=BLOB)
    fields = {*metadata, "content", "content_sha256", "encoding", "commit_id", "last_commit_id"}
    return dict(
        metadata=data.matches(body, metadata) and body.keys() == fields,
        bytes=data.content(body) and body["content"] == base64.b64encode(data.PROOF).decode(),
        history=history,
    )


def checks(row, project, status):
    if status == 404:
        return dict(hidden=row["denial_shape"] == "project")
    expected = "replacement" if project == "replacement" else "source"
    return dict(metadata=row["metadata"], bytes=row["bytes"], history=row["history"] == expected)


def observe(journey, fault, *, access=False):
    ids = dict(source=journey.pid, fork=journey.copy, replacement=journey.tracked["replacement"])
    heads = dict(source=journey.head, replacement=journey.tracked["replacement_tip"])
    for head in heads.values():
        ledger.hexadecimal(head, 40)
    ledger.require(journey.prefix in POST and all(map(data.positive, ids.values()))
                   and len(set(ids.values())) == 3 and heads["source"] != heads["replacement"],
                   "unbound file histories")
    for label, project, lookup, actor, status in schedule(access):
        switched = fault and f"{journey.prefix}.{label}" == CONTROL
        requested = "source" if switched else project
        key = str(ids[requested]) if lookup == "id" else quote(PATHS[requested], safe="")
        tip = heads["replacement"] if project == "replacement" else heads["source"]
        ref = tip if lookup == "id" else "main"
        reply = journey.client.request("GET", f"/api/v4/projects/{key}/repository/files/proof.txt?ref={ref}", actor)
        journey.record(label, "W03", reply["status"], data.ROUTES["file"], status, actor)
        row = journey.rows[-1]
        row.update(requested_project=requested, direct=reply["location"] is None,
                   json=(reply["type"] or "").partition(";")[0].strip().lower() == "application/json")
        body = reply["body"]
        if status == 404:
            shape = "generic" if body == {"message": "Not found"} else "unexpected"
            row["denial_shape"] = "project" if body == DENIED else shape
        else:
            row.update(evidence(body, ref, heads))
        journey.check(direct=row["direct"], json=row["json"], **checks(row, project, status))


def check(rows, fault, *, access=False):
    if fault:
        ledger.require(all(not row["differences"] for row in rows if row["selector"] != CONTROL),
                       "another handoff difference during file control")
    probes = [row for row in rows if ".claim_files." in row["selector"]]
    expected = [(phase, *case) for phase in POST for case in schedule(access)]
    initial = {}
    drift = []
    for row, (phase, label, project, _, actor, status) in zip(probes, expected, strict=True):
        selector = f"{phase}.{label}"
        switched = fault and selector == CONTROL
        fields = dict(selector=selector, role=actor, domain="W03", route=data.ROUTES["file"],
                      requested_project="source" if switched else project, expected_status=status)
        extra = ["denial_shape"] if status == 404 else ["metadata", "bytes", "history"]
        ledger.fields(row, [*fields, "status", "differences", "direct", "json", *extra])
        ledger.require(data.matches(row, fields) and type(row["status"]) is int and 100 <= row["status"] <= 599
                       and type(row["direct"]) is bool and type(row["json"]) is bool, "wrong file binding")
        if status == 404:
            ledger.require(row["denial_shape"] in ("project", "generic", "unexpected"), "wrong file denial")
        else:
            ledger.require(row["history"] in ("source", "replacement", "unexpected")
                           and type(row["metadata"]) is bool and type(row["bytes"]) is bool, "wrong file evidence")
        verdicts = dict(status=row["status"] == status, direct=row["direct"], json=row["json"],
                        **checks(row, project, status))
        ledger.require(row["differences"] == [k for k, v in verdicts.items() if not v], "wrong file verdict")
        if switched:
            ledger.require(row["differences"] == ["history"] and row["history"] == "source",
                           "unconfirmed file control")
        observation = ledger.encode({k: v for k, v in row.items() if k != "selector"})
        if phase == POST[0]:
            initial[label] = observation
        elif initial[label] != observation:
            drift.append(label)
    return drift
