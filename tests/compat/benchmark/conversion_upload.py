"""D05. Reconcile one frozen project attachment and rehearse its native import."""
from datetime import datetime
import hashlib
import json
from pathlib import PurePosixPath
import re
import tarfile
from typing import NamedTuple

import conversion_copies as copies
import conversion_packages
import conversion_upload_api
import fixtures_local as lab
import ledger
import snapshot

DATA = b"attachment bytes\n"
NAME = "attachment.txt"
TABLE = "public.project_uploads"


class Upload(NamedTuple):
    run: str
    owner: str
    metadata: dict
    data: bytes


def metadata(stream, digest, projects, git, owner):
    # Plain pg_dump writes the 'Project' partition, while the E8 query
    # reads uploads and splits the path into just two components.
    selected = None
    ids = {str(pid) for pid in projects}
    for _, row in conversion_packages.copy_rows(stream, digest, tables=(TABLE,)):
        if row["project_id"] not in ids and row["model_id"] not in ids:
            continue
        ledger.require(selected is None and row["project_id"] == row["model_id"] == str(git)
                       and row["model_type"] == "Project" and row["uploader"] == "FileUploader"
                       and row["uploaded_by_user_id"] == str(owner) and row["store"] == "1"
                       and row["size"] == str(len(DATA)) and row["checksum"] == ledger.digest(DATA)
                       and re.fullmatch("[1-9][0-9]{0,18}", row["id"]) and int(row["id"]) < 2**63-1,
                       "different upload identity or content")
        secret = row["secret"]
        ledger.hexadecimal(secret, 32)
        ledger.require(row["path"] == f"{secret}/{NAME}", "wrong upload location")
        created = row["created_at"]
        ledger.require(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d{1,6})?", created),
                       "invalid CE upload time")
        stamp = datetime.fromisoformat(created)
        # Match chrono's UTC serialization for the metadata fingerprint.
        precision = "microseconds" if stamp.microsecond % 1000 else "milliseconds" if stamp.microsecond else "seconds"
        selected = dict(project_id=git, id=int(row["id"]), secret=secret, filename=NAME, sha256=row["checksum"],
                        created_at=stamp.isoformat(timespec=precision)+"Z", uploaded_by=owner)
    ledger.require(selected is not None, "missing project upload")
    return selected


def payload(stream, row):
    key = ledger.digest(str(row["project_id"]).encode())
    prefix = f"gitlab-rails/uploads/@hashed/{key[:2]}/{key[2:4]}/{key}"
    name = f"{prefix}/{row['secret']}/{NAME}"
    directories = {str(parent) for parent in PurePosixPath(name).parents}
    directories.add(prefix+"/tmp")
    seen = set()
    data = None
    with tarfile.open(fileobj=stream, mode="r:") as archive:
        for item in archive:
            path = item.name
            ledger.require(not {"", ".", ".."}.intersection(path.split("/")), "ambiguous archive path")
            if path in directories:
                ledger.require(item.isdir() and path not in seen, "indirect upload directory")
                seen.add(path)
            elif path.startswith(prefix+"/") and not path.startswith(prefix+"/tmp/"):
                ledger.require(path == name and data is None and item.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                               and item.sparse is None and item.size == len(DATA), "unexpected attachment member")
                with archive.extractfile(item) as source:
                    data = source.read()
    ledger.require(data == DATA and ledger.digest(data) == row["sha256"], "missing or different attachment bytes")
    return data


def plan(root, raw, accounts):
    exchange = raw["exchange"]
    side = raw["rounds"]["A"]["state"]["ce"]
    receipt = side["supplemental"]["uploads"]
    ledger.require(receipt["passed"] is True and ledger.encode(receipt["statuses"]) == ledger.encode([201, 200]),
                   "missing upload API observations")
    (uid, owner), = ((uid, name) for run, uid, name in accounts["accounts"]
                     if run == raw["run_id"] and name.endswith("owner"))
    projects = side["projects"]
    with copies.directory(root) as folder:
        with copies.directory("direct", folder) as direct, copies.regular(direct, "ce.sql", True) as sql:
            sha = exchange["ce_to_forge"]["direct"]["source_sha256"]
            row = metadata(sql, sha, projects.values(), projects["git"], uid)
        with copies.regular(folder, "ce.tar", True) as stream:
            pinned = exchange["checkpoint"]["sha256"]["./ce.tar"]
            ledger.require(hashlib.file_digest(stream, "sha256").hexdigest() == pinned, "changed CE tar")
            stream.seek(0)
            try:
                content = payload(stream, row)
            except tarfile.TarError as error:
                raise ValueError("invalid upload archive") from error
    return Upload(raw["run_id"], owner, row, content)


READBACK = """
SELECT json_build_object(
    'counts', json_build_array((SELECT count(*) FROM gitlab_upload_imports),
                               (SELECT count(*) FROM project_uploads),
                               (SELECT count(*) FROM project_upload_chunks)),
    'receipt', (SELECT json_build_array(m.source_upload_id, r.source_instance, r.source_id, p.api_id, p.owner, p.name,
                              encode(sha256(convert_to(m.secret||'/'||m.filename,'UTF8')),'hex'),
                              encode(m.sha256,'hex'), encode(m.source_metadata_sha256,'hex'))
                FROM gitlab_upload_imports m JOIN projects p ON p.id=m.project_id
                JOIN gitlab_repository_import_projects r ON r.target_project=p.id WHERE p.ready),
    'target', (SELECT upload_id FROM gitlab_upload_imports),
    'file', (SELECT json_build_array(a.source_instance,a.source_user,u.uploaded_by,
                             to_char(u.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                             u.size,encode(sha256(u.file_header),'hex'),c.chunk_no,encode(sha256(c.contents),'hex'))
             FROM project_uploads u JOIN project_upload_chunks c ON c.upload_id=u.id
             JOIN gitlab_upload_imports m ON m.upload_id=u.id AND m.project_id=u.project_id
                AND m.secret=u.secret AND m.filename=u.filename AND m.sha256=u.sha256
             JOIN gitlab_account_imports a ON a.username=u.uploaded_by))
"""

FLIP = """
WITH changed AS (
    UPDATE project_upload_chunks SET contents=set_byte(contents,0,get_byte(contents,0) # 1)
    WHERE upload_id=(SELECT upload_id FROM gitlab_upload_imports) AND chunk_no=0 RETURNING 1
) SELECT count(*) FROM changed
"""

REMOVE = """
WITH removed AS (
    DELETE FROM project_uploads WHERE id=(SELECT upload_id FROM gitlab_upload_imports) RETURNING 1
) SELECT count(*) FROM removed
"""


def expected(item, *, altered=False, removed=False):
    row = item.metadata
    pid = row["project_id"]
    # src/v4/uploads/import/metadata.rs fingerprints the resolved struct
    # in declaration order together with the mapped username.
    fingerprint = ledger.digest(json.dumps([row, item.owner], separators=(",", ":")).encode())
    path = ledger.digest((row["secret"]+"/"+row["filename"]).encode())
    receipt = [row["id"], item.run, pid, pid, item.owner, f"d05-{pid}", path, row["sha256"], fingerprint]
    if removed:
        return dict(counts=[1, 0, 0], receipt=receipt, file=None)
    stamp = datetime.fromisoformat(row["created_at"]).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    content = bytes([item.data[0] ^ 1])+item.data[1:] if altered else item.data
    return dict(counts=[1, 1, 1], receipt=receipt,
                file=[item.run, row["uploaded_by"], item.owner, stamp, len(item.data),
                      ledger.digest(item.data[:16]), 0, ledger.digest(content)])


def reconcile(observed, planned, prior=None):
    target = observed.pop("target")
    ledger.require(ledger.encode(observed) == ledger.encode(planned), "unexpected stored upload")
    if planned["file"] is None:
        ledger.require(target is None, "upload resurrected")
    else:
        ledger.require(type(target) is int and target > planned["receipt"][0] and (prior is None or prior == target),
                       "missing or changed target identity")
    return target


def exercise(home, env, binary, item, mapping, *, api=False):
    lab.local.verify_database(home, env)
    ledger.hexadecimal(item.metadata["secret"], 32)
    source = home/"attachment"
    folder = source/item.metadata["secret"]
    folder.mkdir(mode=0o700, parents=True)
    file = folder/NAME
    file.write_bytes(item.data)
    rows = home/"attachments"
    rows.write_bytes(ledger.encode(item.metadata))
    users = home/"mapped-users.tsv"
    pid = str(item.metadata["project_id"])
    command = [str(binary), "import-uploads", "--owner", item.owner, "--name", "d05-"+pid,
               "--source-project", pid, "--users", users, "--source", source, "--metadata", rows]

    def apply(wanted):
        lab.local.verify_database(home, env)
        ledger.require(users.read_bytes() == mapping and file.read_bytes() == item.data
                       and rows.read_bytes() == ledger.encode(item.metadata), "changed upload inputs")
        result = snapshot.invoke(env, *command, success=wanted is not None)
        if wanted is None:
            ledger.require(result.returncode == 1 and b"stored upload bytes differ from the export" in result.stderr,
                           "unconfirmed corruption refusal")
        else:
            ledger.require(ledger.encode(ledger.decode(result)) == ledger.encode(wanted), "wrong import result")

    def read(prior=None, **state):
        return reconcile(ledger.decode(lab.local.pg(env, READBACK)), expected(item, **state), prior)

    def change(query):
        lab.local.verify_database(home, env)
        ledger.require(lab.local.pg(env, query) == b"1", "unexpected upload mutation")

    apply(dict(imported=1, matched=0, locally_deleted=0))
    target = read()
    apply(dict(imported=0, matched=1, locally_deleted=0))
    read(target)
    change(FLIP)
    read(target, altered=True)
    apply(None)
    read(target, altered=True)
    change(FLIP)
    read(target)
    verify_removed = None
    if api:
        verify_removed = conversion_upload_api.rehearse(home, env, binary, item, target, mapping)
    else:
        change(REMOVE)
    read(removed=True)
    apply(dict(imported=0, matched=0, locally_deleted=1))
    read(removed=True)
    result = dict(imported=1, bytes=len(item.data), stable_id=True, corruption_refused=True, removal_preserved=True)
    if verify_removed is not None:
        result["api"] = verify_removed(removed=True)
        read(removed=True)
    return result
