#!/usr/bin/env python3
"""W08O. A local Distribution control with GitCrab authorization and real Skopeo transfers."""
import argparse
import base64
from contextlib import chdir, contextmanager
import gzip
import hashlib
import http.client
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import NamedTuple
from urllib.parse import quote, urlencode

import clients
import ledger
import rest_client
import rest_local
import snapshot

sys.path.insert(0, str(ledger.ROOT/"tools/e8"))
import registry_checkpoint as checkpoint

DIST = "20ce05ec7a693c5fe596eccc561d567bedefec883acb17a7cb81565b537c9f5b"
SKOPEO = "cd21ffca595f2cc926b7181249f8a08ca3d3f6b01242b1d520485cfafd5fed23"
GITLAB_REGISTRY = "70c58e8c38410925901a0121d23d5141d17684bafe453b891830bc8c100451a4"
INDEX = "application/vnd.oci.image.index.v1+json"
ISSUER = "w08o-fixture"
PROJECT = "owner/oci-demo"
REPO = PROJECT + "/tools/cache"
IMAGE = "/v2/" + REPO
LOOPBACK = "127.0.0.1"
ROLES = ("owner", "developer", "reporter", "revoked", "outsider")


class Target(NamedTuple):
    repository: str
    writer: str
    reader: str


DEFAULT = Target(REPO, "developer", "reporter")


class CopyFailed(Exception):
    """The Skopeo process completed with a non-zero status."""


def verify(path, expected):
    with path.open("rb") as stream:
        snapshot.require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "wrong executable")


def image(revision, text=b"W08O shared inert data\n"):
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        item = tarfile.TarInfo("payload.txt")
        item.size = len(text)
        tar.addfile(item, BytesIO(text))
    layer = gzip.compress(buf.getvalue(), mtime=0)
    config, manifest = checkpoint.image(revision, layer, checkpoint.digest(buf.getvalue()))
    return {"manifest.json": manifest, checkpoint.sha(config): config, checkpoint.sha(layer): layer}


def multi():
    amd = image("multi")
    amd_raw = amd.pop("manifest.json")
    doc = ledger.decode(amd_raw)
    config = ledger.decode(amd[doc["config"]["digest"][7:]])
    config["architecture"] = "arm64"
    arm_cfg = checkpoint.encode(config)
    doc["config"] = checkpoint.descriptor(checkpoint.CONFIG, arm_cfg)
    arm_raw = checkpoint.encode(doc)
    entries = []
    output = {**amd, checkpoint.sha(arm_cfg): arm_cfg}
    for architecture, raw in (("amd64", amd_raw), ("arm64", arm_raw)):
        output[checkpoint.sha(raw)+".manifest.json"] = raw
        entries.append(dict(checkpoint.descriptor(checkpoint.MANIFEST, raw),
                            platform={"architecture": architecture, "os": "linux"}))
    output["manifest.json"] = checkpoint.encode(dict(schemaVersion=2, mediaType=INDEX, manifests=entries))
    return output


def check_image(expected, observed):
    snapshot.require(expected == observed, "manifest or blob bytes differ")
    manifest = ledger.decode(observed["manifest.json"])
    snapshot.require(manifest["mediaType"] == checkpoint.MANIFEST and manifest["schemaVersion"] == 2
                     and len(manifest["layers"]) == 1, "wrong media type")
    for item in (manifest["config"], *manifest["layers"]):
        raw = observed[item["digest"].removeprefix("sha256:")]
        snapshot.require(item == checkpoint.descriptor(item["mediaType"], raw), "wrong blob identity")
    return checkpoint.digest(observed["manifest.json"])


def exchange(origin, path, *, headers=None, method="GET", statuses=(200,)):
    snapshot.require(path.startswith("/") and not path.startswith("//") and ".." not in path, "invalid target")
    client = http.client.HTTPConnection(LOOPBACK, rest_client.endpoint(origin), timeout=12)
    try:
        client.request(method, path, headers=headers or {})
        response = client.getresponse()
        raw = response.read(256*1024+1)
        snapshot.require(response.status in statuses and len(raw) <= 256*1024, "unexpected response")
        return response.status, response.headers, raw
    finally:
        client.close()


def grant(origin, users, actor, target=DEFAULT):
    query = urlencode(dict(service="container_registry", scope=f"repository:{target.repository}:pull,push,delete"))
    basic = rest_local.smoke.auth(actor, users[actor])
    _, headers, content = exchange(origin, "/jwt/auth?"+query, headers={"Authorization": basic})
    response = ledger.decode(content)
    snapshot.require(headers.get("Cache-Control") == "no-store" and response["token"], "missing local grant")
    return {"Authorization": "Bearer "+response["token"], "Accept": checkpoint.MANIFEST}


def bootstrap(app, users):
    owner = users["owner"]
    project = rest_local.api(app, owner, "/projects",
                             dict(name="oci-demo", visibility="private", initialize_with_readme=False))
    pid = project["id"]
    snapshot.require(project["path_with_namespace"] == PROJECT and project["visibility"] == "private"
                     and type(pid) is int and pid > 0, "project identity")
    for name, level in (("developer", 30), ("reporter", 20), ("revoked", 20)):
        user = rest_local.api(app, users[name], "/user")
        snapshot.require(user["username"] == name and not user.get("is_admin"), "unexpected actor")
        member = rest_local.api(app, owner, f"/projects/{pid}/members", dict(user_id=user["id"], access_level=level))
        snapshot.require(member["access_level"] == level, "unexpected role")
        if name == "revoked":
            rest_local.api(app, users[name], f"/projects/{pid}")
            exchange(app, f"/api/v4/projects/{pid}/members/{user['id']}", method="DELETE",
                     headers={"PRIVATE-TOKEN": owner}, statuses=(204,))
            exchange(app, f"/api/v4/projects/{pid}", headers={"PRIVATE-TOKEN": users[name]}, statuses=(404,))
    return pid


def copy(tool, registry, users, ref, files, home, *, push, target=DEFAULT):
    """Pin the source policy to one inert directory or the exact loopback repository."""
    snapshot.require(all(re.fullmatch(r"(?:[a-f0-9]{64}\.)?manifest\.json|[a-f0-9]{64}", name)
                         for name in files), "unexpected fixture entry")
    snapshot.require(re.fullmatch(r":[a-z]+|@sha256:[0-9a-f]{64}", ref), "invalid reference")
    snapshot.require(re.fullmatch(r"[a-z0-9_-]+(?:/[a-z0-9_-]+)+", target.repository), "invalid registry path")
    host = LOOPBACK+":"+str(rest_client.endpoint(registry))
    with tempfile.TemporaryDirectory(dir=home, prefix="copy-") as directory:
        root = Path(directory)
        data = root/"image"
        role, side = (target.writer, "dest") if push else (target.reader, "src")
        auth = base64.b64encode((role+":"+users[role]).encode()).decode()
        authfile = root/"auth.json"
        authfile.write_bytes(ledger.encode({"auths": {host: {"auth": auth}}}))
        authfile.chmod(0o600)
        (root/"config").mkdir()
        (root/"registries.conf").write_bytes(b"")
        policy = root/"policy.json"
        transport = {"dir": {str(data): [{"type": "insecureAcceptAnything"}]}} if push else {
            "docker": {host+"/"+target.repository: [{"type": "insecureAcceptAnything"}]}}
        policy.write_bytes(ledger.encode({"default": [{"type": "reject"}], "transports": transport}))
        local, remote = "dir:"+str(data), "docker://"+host+"/"+target.repository+ref
        if push:
            data.mkdir()
            (data/"version").write_bytes(b"Directory Transport Version: 1.1\n")
            for name, content in files.items():
                (data/name).write_bytes(content)
        # Plain HTTP is confined to this loopback-only, one-run fixture.
        result = subprocess.run([tool, "--policy", policy, "--registries.d", root/"config", "copy",
                                 "--all", "--preserve-digests", f"--{side}-authfile", authfile,
                                 f"--{side}-tls-verify=false", *([local, remote] if push else [remote, local])],
                                env=dict(HOME=directory, TMPDIR=directory, PATH=os.environ["PATH"],
                                         CONTAINERS_REGISTRIES_CONF=str(root/"registries.conf"),
                                         NO_PROXY=LOOPBACK, LC_ALL="C"), cwd=root, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30)
        if result.returncode:
            raise CopyFailed
        if not push:
            observed = {p.name: p.read_bytes() for p in data.iterdir() if p.name != "version"}
            snapshot.require(files == observed, "Skopeo bytes differ")


def configuration(root, app, port, storage):
    rest_client.endpoint(app)
    path = root/"registry.yml"
    snapshot.require(re.fullmatch(r"[/A-Za-z0-9_.-]+", str(root)), "unsupported scratch path")
    path.write_text(f"""version: 0.1
log:
  level: warn
storage:
  filesystem:
    rootdirectory: {storage / 'registry' / 'blobs'}
  delete:
    enabled: true
http:
  addr: 127.0.0.1:{port}
  relativeurls: true
auth:
  token:
    realm: {app.base}/jwt/auth
    service: container_registry
    issuer: {ISSUER}
    rootcertbundle: {root / 'issuer.crt'}
""")
    return path


@contextmanager
def serve(root, env, app, port, executable, storage=None):
    config = configuration(root, app, port, storage or root)
    with rest_local.smoke.process([executable, "serve", config], env, root/"distribution.log") as child:
        verify(Path(f"/proc/{child.pid}/exe"), DIST)
        registry = rest_local.Local(f"http://{LOOPBACK}:{port}", child)
        for _ in range(100):
            try:
                _, headers, _ = exchange(registry, "/v2/", statuses=(401,))
            except ConnectionRefusedError:
                time.sleep(.05)
                continue
            challenge = headers.get("WWW-Authenticate", "")
            snapshot.require(challenge.lower().startswith("bearer ") and f'realm="{app.base}/jwt/auth"' in challenge
                             and 'service="container_registry"' in challenge, "unexpected registry challenge")
            yield registry
            return
        raise snapshot.CheckpointError("registry unavailable")


def configure_issuer(root, env, port):
    key, cert = root/"issuer.key", root/"issuer.crt"
    snapshot.invoke(env, "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-noenc",
                    "-subj", "/CN="+ISSUER, "-days", "1", "-keyout", key, "-out", cert)
    origin = f"http://{LOOPBACK}:{port}"
    env.update(FORGE_REGISTRY_KEY_FILE=str(key), FORGE_REGISTRY_CERT_FILE=str(cert),
               FORGE_REGISTRY_ISSUER=ISSUER, FORGE_REGISTRY_API_URL=origin, FORGE_REGISTRY_PUBLIC_URL=origin)


def configure(root, env, port):
    configure_issuer(root, env, port)
    env.update(FORGE_GRAVATAR_ENABLED="false", DATABASE_URL="postgresql://lab_admin@localhost/postgres?host="
               +quote(env["PGHOST"], safe="")+"&sslmode=disable")


def tags(registry, headers, expected):
    target = IMAGE+"/tags/list"
    _, _, raw = exchange(registry, target, headers=headers)
    listing = ledger.decode(raw)
    names = sorted(expected)
    snapshot.require(listing["name"] == REPO and sorted(listing["tags"]) == names, "tag list mismatch")
    _, fields, raw = exchange(registry, target+"?n=1", headers=headers)
    first = ledger.decode(raw)
    if first["name"] == REPO and sorted(first["tags"]) == names and len(names) > 1 and not fields.get("Link"):
        return "distribution_ignored_limit"
    snapshot.require(first["name"] == REPO and first["tags"] == names[:1]
                     and 'rel="next"' in fields.get("Link", ""), "unexpected first page")
    _, _, raw = exchange(registry, target+"?n=1&last="+names[0], headers=headers)
    second = ledger.decode(raw)
    snapshot.require(second["name"] == REPO and second["tags"] == names[1:2], "unexpected second page")
    return "observed_two_pages"


def metadata(app, users, pid, expected, target=DEFAULT):
    api = f"/projects/{pid}/registry/repositories"
    rows = rest_local.api(app, users[target.reader], api)
    snapshot.require(len(rows) == 1 and rows[0]["path"] == target.repository and type(rows[0]["id"]) is int
                     and rows[0]["id"] > 0,
                     "wrong registry repository")
    path = api+"/"+str(rows[0]["id"])+"/tags"
    listed = rest_local.api(app, users[target.reader], path)
    snapshot.require(sorted(row["name"] for row in listed) == sorted(expected), "REST tags differ")
    for index, name in enumerate(sorted(expected), 1):
        page = rest_client.exchange(app, users[target.reader], "/api/v4"+path+f"?per_page=1&page={index}")
        snapshot.require(page["status"] == 200 and [row["name"] for row in page["body"]] == [name]
                         and page["headers"]["x-total"] == str(len(expected))
                         and page["headers"]["x-page"] == str(index), "REST pagination drift")
    for name, digest in expected.items():
        row = rest_local.api(app, users[target.reader], path+"/"+name)
        snapshot.require(row["name"] == name and row["digest"] == digest, "stale REST digest")
    return path


def manifest(registry, headers, tag, files, target=DEFAULT):
    image_path = "/v2/" + target.repository
    observed = {}
    raw = files["manifest.json"]
    if tag == "multi":
        digest = checkpoint.digest(raw)
        for ref in (tag, digest):
            _, fields, data = exchange(registry, image_path+"/manifests/"+ref, headers={**headers, "Accept": INDEX})
            snapshot.require(fields["Docker-Content-Digest"] == digest and fields["Content-Type"] == INDEX
                             and data == raw, "index bytes differ")
        return digest
    digest = checkpoint.digest(raw)
    for ref in (tag, digest):
        _, fields, data = exchange(registry, image_path+"/manifests/"+ref, headers=headers)
        snapshot.require(fields["Docker-Content-Digest"] == digest and fields["Content-Type"] == checkpoint.MANIFEST
                         and data == raw, "wrong manifest")
        observed["manifest.json"] = data
    for name in files.keys()-{"manifest.json"}:
        target = image_path+"/blobs/sha256:"+name
        _, fields, data = exchange(registry, target, headers=headers)
        snapshot.require(fields["Docker-Content-Digest"] == "sha256:"+name, "wrong blob digest")
        observed[name] = data
        _, fields, first = exchange(registry, target, headers={**headers, "Range": "bytes=0-7"}, statuses=(206,))
        snapshot.require(first == data[:8] and fields["Content-Range"] == f"bytes 0-7/{len(data)}", "wrong byte range")
    return check_image(files, observed)


def observe(app, registry, users, pid, expected):
    reader = grant(app, users, "reporter")
    pagination = tags(registry, reader, expected)
    digests = {name: manifest(registry, reader, name, data) for name, data in expected.items()}
    path = metadata(app, users, pid, digests)
    denied = {}
    for actor in ("revoked", "outsider"):
        headers = grant(app, users, actor)
        denied[actor], _, _ = exchange(registry, IMAGE+"/manifests/stable", headers=headers, statuses=(401, 403))
    denied["reporter_upload"], _, _ = exchange(registry, IMAGE+"/blobs/uploads/", method="POST",
                                               headers=reader, statuses=(401, 403))
    unique = {checkpoint.digest(raw): len(raw) for data in expected.values() for raw in data.values()}
    return path, dict(tags=digests, pagination=pagination, refused=denied,
                      unique_bytes=sum(unique.values()), unique_objects=len(unique), rest_pages=len(expected))


def absent(registry, reader, ref):
    _, _, raw = exchange(registry, IMAGE+"/manifests/"+ref, headers=reader, statuses=(404,))
    snapshot.require(ledger.decode(raw)["errors"][0]["code"] == "MANIFEST_UNKNOWN", "unexpected missing manifest")


def exercise(root, env, args, result):
    with socket.socket() as reservation:
        reservation.bind((LOOPBACK, 0))
        port = reservation.getsockname()[1]
        configure(root, env, port)
        users = {u: snapshot.invoke(env, str(args.binary), "create-user", u).decode().strip() for u in ROLES}
        snapshot.require(all(users.values()) and len(set(users.values())) == len(ROLES), "wrong local users")
    stable, latest, retired, fresh = (image(label) for label in ("stable", "latest", "retired", "fresh"))
    old = checkpoint.digest(retired["manifest.json"])
    expected = {"stable": stable, "latest": latest, "multi": multi()}
    app_port = 0
    previous = None
    for phase in ("first", "restart"):
        result["stage"] = phase
        with rest_local.smoke.application(root, env, binary=args.binary, port=app_port, with_process=True) as (base, child):
            if previous:
                snapshot.require(previous.poll() is not None and child.pid != previous.pid, "missing restart")
            previous = child
            app = rest_local.Local(base, child)
            app_port = rest_client.endpoint(app)
            if phase == "first":
                result["stage"] = "bootstrap"
                pid = bootstrap(app, users)
            result["stage"] = phase+"_registry"
            with serve(root, env, app, port, args.distribution) as registry:
                if phase == "first":
                    for tag, data in (("stable", stable), ("latest", stable), ("retired", retired)):
                        copy(args.skopeo, registry, users, ":"+tag, data, root, push=True)
                    _, result["aliased"] = observe(app, registry, users, pid,
                                                   {"stable": stable, "latest": stable, "retired": retired})
                    result["stage"] = "replace_delete"
                    copy(args.skopeo, registry, users, ":latest", latest, root, push=True)
                    exchange(registry, IMAGE+"/manifests/"+old, headers=grant(app, users, "owner"),
                             method="DELETE", statuses=(202,))
                    copy(args.skopeo, registry, users, ":multi", multi(), root, push=True)
                result["stage"] = phase+"_readback"
                copy(args.skopeo, registry, users, ":multi", multi(), root, push=False)
                reader = grant(app, users, "reporter")
                absent(registry, reader, "retired")
                absent(registry, reader, old)
                path, result[phase] = observe(app, registry, users, pid, expected)
                copy(args.skopeo, registry, users, ":stable", stable, root, push=False)
                copy(args.skopeo, registry, users, "@"+result[phase]["tags"]["latest"], latest, root, push=False)
                if phase == "restart":
                    snapshot.require(result["first"] == result["restart"], "restart drift")
                    copy(args.skopeo, registry, users, ":retired", fresh, root, push=True)
                    _, result["recreated"] = observe(app, registry, users, pid, {**expected, "retired": fresh})
                    absent(registry, reader, old)
                    copy(args.skopeo, registry, users, ":retired", fresh, root, push=False)
            result["stage"] = phase+"_outage"
            with socket.socket() as offline:
                offline.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                offline.bind((LOOPBACK, port))
                status = rest_client.exchange(app, users["reporter"], "/api/v4"+path)["status"]
                result[phase+"_outage"] = status
                snapshot.require(status == 503, "stale REST after outage")
            if phase == "restart":
                result["stage"] = "missing_layer"
                result["missing_layer"] = missing(root, env, app, users, port, args, stable)


def missing(root, env, app, users, port, args, stable):
    """Stop the registry and remove a shared layer only from a throwaway copy."""
    digest = ledger.decode(stable["manifest.json"])["layers"][0]["digest"]
    snapshot.require(checkpoint.content(root, digest) == stable[digest[7:]], "wrong shared layer")
    with tempfile.TemporaryDirectory(dir=root, prefix="fault-") as work:
        clone = Path(work)
        shutil.copytree(root/"registry", clone/"registry")
        blob = checkpoint.blob(clone, digest)
        snapshot.require(blob.resolve().is_relative_to(clone) and blob.stat().st_nlink == 1, "shared storage")
        blob.rename(clone/"hold")
        with serve(root, env, app, port, args.distribution, clone) as registry:
            reader = grant(app, users, "reporter")
            _, _, data = exchange(registry, IMAGE+"/manifests/stable", headers=reader)
            snapshot.require(data == stable["manifest.json"], "lost manifest too")
            status, _, _ = exchange(registry, IMAGE+"/blobs/"+digest, headers=reader, statuses=(404, 500))
            try:
                copy(args.skopeo, registry, users, ":stable", stable, root, push=False)
            except CopyFailed:
                rejected = True
            else:
                rejected = False
            snapshot.require(rejected, "accepted missing layer")
    with serve(root, env, app, port, args.distribution) as registry:
        copy(args.skopeo, registry, users, ":stable", stable, root, push=False)
    return dict(blob_status=status, retained_manifest=True, fresh_copy_rejected=rejected, original_readable=True)


def plan():
    rows = clients.matrix(clients.MATRIX.read_bytes())
    snapshot.require(rows["oci.index"]["tools"] == {"skopeo": "1.18.0"}, "unreviewed Skopeo version")
    return dict(mode="gitcrab_distribution_control", paired=False, behavioral_passes=0,
                stage="preflight", ce_sha_target=ledger.CE, blocked_legs=list(ledger.LEGS),
                matrix_sha256=clients.PIN, required_registry_sha256=GITLAB_REGISTRY,
                distribution_sha256=DIST, skopeo_sha256=SKOPEO,
                clients={key: rows[key] for key in ("oci.index", "oci.docker")},
                blocked=["oci.docker", "gitlab_registry", "metadata_db", "ce", "transfer", "policy",
                         "public_repository", "cross_project", "active_token_revocation", "cleanup_gc",
                         "interrupted_upload", "cached_pull_after_outage", "tls", "performance"])


def verify_tools(args):
    for attr, pin in (("binary", args.binary_sha256), ("distribution", DIST), ("skopeo", SKOPEO)):
        path = getattr(args, attr).resolve(strict=True)
        snapshot.require(path.is_file() and os.access(path, os.X_OK), "not an executable")
        verify(path, pin)
        setattr(args, attr, path)


def run(args, result):
    ledger.hexadecimal(args.source_sha, 40)
    ledger.hexadecimal(args.binary_sha256)
    verify_tools(args)
    result.update(source_sha_declared=args.source_sha, binary_sha256=args.binary_sha256)
    result["stage"] = "scratch"
    snapshot.require(shutil.disk_usage(tempfile.gettempdir()).free >= 655*1024**2, "insufficient scratch")
    result["stage"] = "database"
    with tempfile.TemporaryDirectory(prefix="w08o-") as raw, chdir(raw), snapshot.cluster(Path(raw)) as env:
        version = snapshot.sql(env, "SHOW server_version_num").decode().strip()
        snapshot.require(version.isdigit() and 170000 <= int(version) < 180000, "PostgreSQL 17 required")
        result["postgres"] = version
        exercise(Path(raw), env, args, result)
    if any(result[key]["pagination"] == "distribution_ignored_limit"
           for key in ("aliased", "first", "restart", "recreated")):
        result["blocked"].append("distribution_tag_pagination")
    result["stage"] = "control_complete"


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "distribution", "skopeo", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    args = parser.parse_args()
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside the checkout")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    result = plan()
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except (Exception, KeyboardInterrupt) as exc:
            result["fault"] = type(exc).__name__
        output.write(ledger.encode(result))
    print("W08O Distribution control", result["stage"], "paired legs blocked")
    return 0 if result["stage"] == "control_complete" else 2


if __name__ == "__main__":
    sys.exit(main())
