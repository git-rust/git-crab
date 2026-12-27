"""Rehearse file conversion from a synthetic private project on disposable CE."""
from base64 import b64encode
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import sha1, sha256, sha512
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from urllib.parse import quote, unquote

from ce_import import ROOT, BINARY, digest, stage
from ce_lab import VERSION, disposable, require, run

INSTANCE = "ce-files"
NAME = "@lab/widget"
TAGS = {"latest": "1.0.0", "beta": "2.0.0-beta.1"}
GENERIC = "/packages/generic/proof/1.0.0/proof.bin"
METADATA = "/packages/npm/" + quote(NAME, safe="@")
DIST_TAGS = "/packages/npm/-/package/" + quote(NAME, safe="@") + "/dist-tags"
USER = "/api/v4/user"


def baseline():
    for case in ("run_migration::stores::restored_files_follow_renames_and_revocation_and_upload_replay_checks_chunks",
                 "import_npm_packages::imports_npm_versions_with_verified_tarballs_and_tags"):
        output = run("cargo", "test", "--offline", "--locked", "--package", "forge-server", "--test", "server",
                     "--", "--ignored", "--exact", case, timeout=600)
        summaries = re.findall(r"^test result: .*", output, re.M)
        require(len(summaries) == 1 and summaries[0].startswith(
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; "))
    stage("gitcrab.local", 2)


def number(value):
    require(type(value) is int and 0 < value < 2**63 - 1)
    return value


def request(base, token, path, method="GET", data=None, media="application/json"):
    # Never follow a response URL, proxy, or redirect with private credentials.
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base) and path.startswith("/") and not path.startswith("//"))
    client = HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=45)
    try:
        headers = {"Content-Type": media}
        if "/packages/npm/" in path or not path.startswith("/api/v4/"):
            headers["Authorization"] = "Bearer " + token
        else:
            headers["PRIVATE-TOKEN"] = token
        client.request(method, path, data, headers)
        response = client.getresponse()
        body = response.read(1024 * 1024 + 1)
        require(len(body) <= 1024 * 1024)
        return response.status, body
    finally:
        client.close()


def api(base, token, path, method="GET", payload=None, expected=200, media="application/json"):
    if isinstance(payload, dict):
        payload = json.dumps(payload).encode()
    status, data = request(base, token, path, method, payload, media)
    require(status == expected)
    return json.loads(data) if data else None


def upload(base, token, scope, data, secure=False):
    boundary = secrets.token_hex(24)
    name = "protected.bin" if secure else "same.bin"
    field = f'--{boundary}\r\nContent-Disposition: form-data; name='
    body = (field + f'"name"\r\n\r\n{name}\r\n' if secure else "")
    body += field + f'"file"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
    path = scope + ("/secure_files" if secure else "/uploads")
    return api(base, token, path, "POST", body.encode() + data + f"\r\n--{boundary}--\r\n".encode(),
               201, "multipart/form-data; boundary=" + boundary)


def attachments(rows, posted, actor):
    require(len(rows) == len(posted) == 2 and {number(row["id"]) for row in rows} == set(posted))
    result = []
    for row in rows:
        match = re.fullmatch(r"/uploads/([0-9a-f]{32})/same\.bin", posted[row["id"]])
        require(match and row["filename"] == "same.bin" and row["uploaded_by"]["id"] == actor
                and row.get("secret", match[1]) == match[1])
        result.append(row | {"secret": match[1]})
    require(len({row["secret"] for row in result}) == 2)
    return result


def package_paths(base, scope, metadata, tarballs):
    versions = metadata["versions"]
    require(metadata["name"] == NAME and metadata["dist-tags"] == TAGS
            and set(versions) == set(TAGS.values()) == set(tarballs))
    paths = {}
    for version, manifest in versions.items():
        require(manifest["name"] == NAME and manifest["version"] == version
                and not any(manifest.get(key) for key in ("dependencies", "optionalDependencies", "peerDependencies")))
        dist, blob = manifest["dist"], tarballs[version]
        integrity = "sha512-" + b64encode(sha512(blob).digest()).decode()
        require(blob and dist["shasum"] == sha1(blob).hexdigest() and dist.get("integrity", integrity) == integrity)
        url = dist["tarball"]
        require(url.startswith(base + scope + "/packages/npm/"))
        path = url[len(base):]
        prefix = f"{scope}/packages/npm/{NAME}/-/"
        require(unquote(path) in (prefix + f"{NAME}-{version}.tgz", prefix + f"widget-{version}.tgz"))
        paths[version] = path
    return paths


def denied(status, body, payloads):
    require(status in (403, 404))
    for payload in payloads:
        require(payload and payload not in body and b64encode(payload) not in body
                and sha256(payload).hexdigest().encode() not in body)


def now():
    return datetime.now(timezone.utc).isoformat()


def prepare(directory, meta, objects, start, end, actor):
    # This read window belongs only to the six files created by the lab.
    project = number(meta["project_id"])
    prefix = f"project-files/{project}"
    require(directory.resolve(strict=True) == directory)
    frozen = directory / "frozen"
    frozen.mkdir(mode=0o700)
    stores = {}

    def put(kind, path, data):
        file = frozen / path
        file.parent.mkdir(parents=True, exist_ok=True)
        with open(file, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            output.write(data)
        store = stores.setdefault(kind, {"kind": kind, "location": "ce-local-" + kind, "state": "captured",
                                          "captured_at": end, "files": []})
        store["files"].append({"path": path, "size": len(data), "sha256": sha256(data).hexdigest()})

    inventory = {"kind": "project", "id": project, "path": "root/original", "target_path": "root/renamed",
                 "records": {"uploads": 2, "secure_files": 1, "generic_packages": 1, "npm_packages": 2},
                 "stores": {}}
    for kind in ("uploads", "secure_files", "packages"):
        rows = objects[kind]
        inventory["stores"][kind] = {"objects": len(rows), "bytes": sum(map(len, rows.values()))}
        for identity, data in rows.items():
            put(kind, f"{prefix}/{kind}/{number(identity)}.bin", data)
    put("postgresql", "inventory.ndjson", (json.dumps(inventory) + "\n").encode())
    put("postgresql", prefix + "/metadata.json", json.dumps(meta).encode())
    capture = {"format_version": 1, "source_instance": INSTANCE, "edition": "ce", "version": VERSION[0],
               "freeze": {"started_at": start, "ended_at": end}, "stores": list(stores.values())}
    source = frozen / "capture.json"
    source.write_text(json.dumps(capture))
    expected = sha256(source.read_bytes()).hexdigest()
    prepared = directory / "prepared"
    report = directory / "report.json"
    run(sys.executable, "-B", ROOT / "scripts/prepare_migration_files.py", "--capture", source,
        "--approved-sha256", expected, "--output", prepared, "--report", report)
    result = json.loads(report.read_bytes())
    require(result["status"] == "prepared")
    require({"npm", "generic", "maven", "nuget", "helm", "pypi", "terraform_module"} <= set(result["families"]))
    for kind, counts in result["families"].items():
        count = {"npm": 2, "generic": 1}.get(kind, 0)
        size = sum(pkg["files"][0]["size"] for pkg in meta["packages"] if pkg["package_type"] == kind)
        require(counts["packages"] == counts["files"] == count and counts["bytes"] == size
                and counts["status"] == ("supported" if count else "absent"))
    folder = prepared / "projects" / str(project)
    index = json.loads((folder / "file-inventory.json").read_bytes())
    require(index["capture_sha256"] == expected and len(index["files"]) == 6)
    for row in index["files"]:
        store = "packages" if row["type"] in ("npm", "generic") else row["type"]
        blob = objects[store][row["id"]]
        require(row["project_id"] == project and row["owner"] == actor and row["backend"] == "ce-local-" + store
                and row["visibility"] == ("protected" if store == "secure_files" else "private")
                and row["size"] == len(blob) and row["sha256"] == sha256(blob).hexdigest())
    return folder


def receipt(packages, result, previous=None):
    rows = result["packages"]
    require(len(rows) == len(packages) > 0)
    mappings = {}
    for row in rows:
        require(row["action"] == ("created" if previous is None else "unchanged") and len(row["files"]) == 1)
        file = row["files"][0]
        mappings[row["source_package"], file["source_file"]] = (number(row["package_id"]), number(file["file_id"]))
    expected = {(package["id"], package["files"][0]["id"]) for package in packages}
    require(set(mappings) == expected and len(expected) == len(rows)
            and all(len(set(ids)) == len(rows) for ids in zip(*mappings.values()))
            and (previous is None or mappings == previous))
    return mappings


def npm(base, scope, token, *args, cwd, denied_read=False):
    require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", base)
            and re.fullmatch(r"/api/v4/projects/[1-9][0-9]*", scope))
    registry = base + scope + "/packages/npm/"
    # Every invocation has an empty cache. npm never receives the lab environment.
    with tempfile.TemporaryDirectory(dir=cwd.parent) as private:
        config = Path(private) / "npmrc"
        config.write_text(f"registry={registry}\n@lab:registry={registry}\n"
                          f"//{registry.split('://', 1)[1]}:_authToken=${{QA_NPM_TOKEN}}\n")
        env = {"HOME": private, "TMPDIR": private, "PATH": os.environ["PATH"], "QA_NPM_TOKEN": token,
               "NPM_CONFIG_USERCONFIG": str(config), "NPM_CONFIG_GLOBALCONFIG": os.devnull,
               "NO_PROXY": "127.0.0.1", "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}
        result = subprocess.run(["npm", *args, "--ignore-scripts", "--no-audit", "--no-fund", "--no-update-notifier",
                                 "--fetch-retries=0", "--cache", str(Path(private) / "cache")],
                                cwd=cwd, env=env, capture_output=True, timeout=60)
        if denied_read:
            require(result.returncode != 0 and re.search(rb"\bE40[34]\b", result.stderr))
        else:
            require(result.returncode == 0)
        return result.stdout


def publish(directory, base, scope, token):
    from ci_migration_drain import wait_for

    tarballs = {}
    for tag, version in TAGS.items():
        cwd = directory / tag
        cwd.mkdir()
        (cwd / "package.json").write_text(json.dumps({"name": NAME, "version": version, "files": ["proof.bin"]}))
        (cwd / "proof.bin").write_bytes(secrets.token_bytes(80))
        npm(base, scope, token, "pack", cwd=cwd)
        package, = cwd.glob("*.tgz")
        tarballs[version] = package.read_bytes()
        npm(base, scope, token, "publish", str(package), "--tag", tag, cwd=cwd)

        def visible():
            code, data = request(base, token, scope + METADATA)
            return code == 200 and json.loads(data)["dist-tags"].get(tag) == version

        wait_for(visible, "private npm version")
    return tarballs


def installs(directory, base, scope, token, revoked=False):
    for tag, version in TAGS.items():
        with tempfile.TemporaryDirectory(dir=directory) as work:
            cwd = Path(work)
            (cwd / "package.json").write_text('{"name":"consumer","version":"1.0.0","private":true}')
            npm(base, scope, token, "install", NAME + "@" + tag, cwd=cwd, denied_read=revoked)
            package = cwd / "node_modules" / NAME
            if revoked:
                require(not package.exists())
            else:
                manifest = json.loads((package / "package.json").read_text())
                require(manifest["version"] == version and manifest["name"] == NAME
                        and (package / "proof.bin").read_bytes() == (directory / tag / "proof.bin").read_bytes())


def package_files(base, scope, owner, actor, paths, generic, tarballs):
    rows = api(base, owner, scope + "/packages")
    expected = {("npm", NAME, version) for version in TAGS.values()} | {("generic", "proof", "1.0.0")}
    require(len(rows) == 3 and {(row["package_type"], row["name"], row["version"]) for row in rows} == expected)
    files = {}
    for package in rows:
        identity = number(package["id"])
        file, = api(base, owner, scope + f"/packages/{identity}/package_files")
        require(package.get("project_id", int(scope.split("/")[-1])) == int(scope.split("/")[-1])
                and package.get("creator_id", actor) == actor and file.get("package_id", identity) == identity)
        version = package["version"]
        if package["package_type"] == "npm":
            path, expected_data = paths[version], tarballs[version]
            require(file["file_sha1"] == sha1(expected_data).hexdigest())
        else:
            path, expected_data = scope + GENERIC, generic
            require(file["file_name"] == "proof.bin" and file["file_sha256"] == sha256(generic).hexdigest())
        code, data = request(base, owner, path)
        require(code == 200 and data == expected_data and number(file["id"]) not in files)
        files[file["id"]] = data
        package.update(creator_id=actor, files=[file | {"package_id": identity}])
    return rows, files


def capture(directory, private, env):
    from run import smoke

    base, owner, peer = private["FORGE_TEST_CE_URL"], private["QA_TOKEN"], private["QA_PEER_TOKEN"]
    actor = number(api(base, owner, USER)["id"])
    project = api(base, owner, "/api/v4/projects", "POST", {"name": "original", "visibility": "private",
                  "initialize_with_readme": True, "auto_devops_enabled": False}, 201)
    require(project["visibility"] == "private" and project["path_with_namespace"] == "root/original")
    identity = number(project["id"])
    scope = f"/api/v4/projects/{identity}"
    mirror = directory / "mirror.git"
    smoke.git(env, "-c", "http.followRedirects=false", "clone", "--bare", base + "/root/original.git", mirror,
              credentials=smoke.auth("root", owner))
    smoke.git(env, "bundle", "create", directory / "project.bundle", "--all", cwd=mirror)
    posted, uploads = {}, {}
    for _ in range(2):
        payload = secrets.token_bytes(96)
        row = upload(base, owner, scope, payload)
        posted[number(row["id"])] = row["url"]
        uploads[row["id"]] = payload
    protected = secrets.token_bytes(128)
    secure = upload(base, owner, scope, protected, secure=True)
    generic = secrets.token_bytes(80)
    require(request(base, owner, scope + GENERIC, "PUT", generic, "application/octet-stream")[0] == 201)
    stage("ce.files-created", 4)
    tarballs = publish(directory, base, scope, owner)
    stage("ce.npm-published", len(tarballs))

    start = now()
    rows = attachments(api(base, owner, scope + "/uploads"), posted, actor)
    item, = api(base, owner, scope + "/secure_files")
    require(number(item["id"]) == secure["id"] and item["name"] == "protected.bin"
            and item.get("owner_id", actor) == actor and item["checksum"] == sha256(protected).hexdigest())
    registry = api(base, owner, scope + METADATA)
    paths = package_paths(base, scope, registry, tarballs)
    packages, package_blobs = package_files(base, scope, owner, actor, paths, generic, tarballs)
    for file_id, data in uploads.items():
        require(request(base, owner, scope + f"/uploads/{file_id}") == (200, data))
    require(request(base, owner, scope + f"/secure_files/{item['id']}/download") == (200, protected))
    end = now()
    # Owners absent from the source listing are the sole authenticated publisher in this lab.
    meta = {"project_id": identity, "source_instance": INSTANCE, "visibility": project["visibility"],
            "uploads": rows, "secure_files": [item | {"owner_id": actor}], "packages": packages, "npm": {NAME: registry}}
    objects = {"uploads": uploads, "secure_files": {item["id"]: protected}, "packages": package_blobs}
    folder = prepare(directory, meta, objects, start, end, actor)
    (directory / "users.tsv").write_text(f"{actor}\troot\n")
    stage("ce.checkpoint", sum(map(len, objects.values())))
    check_access(directory, "ce", base, owner, peer, meta, objects)
    return folder, meta, objects


def downloads(base, scope, meta, objects, registry, renamed):
    paths, tarballs = {}, {}
    for package in meta["packages"]:
        file, = package["files"]
        data = objects["packages"][file["id"]]
        if package["package_type"] == "npm":
            tarballs[package["version"]] = data
        else:
            paths[scope + GENERIC] = data
    for version, path in package_paths(base, scope, registry, tarballs).items():
        paths[path] = tarballs[version]
    for row in meta["uploads"]:
        data = objects["uploads"][row["id"]]
        link = f"/uploads/{row['secret']}/same.bin"
        paths[scope + f"/uploads/{row['id']}"] = paths[scope + link] = data
        if renamed:
            paths[f"/-/project/{meta['project_id']}" + link] = data
            paths["/root/original" + link] = paths["/root/renamed" + link] = data
    secure, = meta["secure_files"]
    paths[scope + f"/secure_files/{secure['id']}/download"] = objects["secure_files"][secure["id"]]
    require(len(paths) == (14 if renamed else 8))
    return paths


def check_access(directory, phase, base, owner, peer, meta, objects, *, read_only=False):
    scope = f"/api/v4/projects/{meta['project_id']}"
    reader = number(api(base, peer, USER)["id"])
    actor = number(api(base, owner, USER)["id"])
    require(reader != actor)
    registry = scope + METADATA
    paths = downloads(base, scope, meta, objects, api(base, owner, registry), phase != "ce")
    endpoints = [*paths, registry, scope + DIST_TAGS, scope + "/secure_files", scope + "/uploads"]
    payloads = [data for store in objects.values() for data in store.values()]
    payloads.extend(row["secret"].encode() for row in meta["uploads"])

    def blocked(label):
        require(api(base, peer, USER)["id"] == reader)
        for path in endpoints:
            denied(*request(base, peer, path), payloads)
        stage(phase + "." + label, len(endpoints))

    def allowed(token):
        require(paths == downloads(base, scope, meta, objects, api(base, token, registry), phase != "ce"))
        require(api(base, token, scope + DIST_TAGS) == TAGS)
        listed = api(base, token, scope + "/uploads")
        require(len(listed) == 2 and {(row["id"], row["filename"], row["size"], row["uploaded_by"]["id"])
                                      for row in listed} == {(i, "same.bin", len(data), actor)
                                                             for i, data in objects["uploads"].items()})
        secure, = api(base, token, scope + "/secure_files")
        original, = meta["secure_files"]
        require(all(secure[key] == original[key] for key in ("id", "name", "checksum", "checksum_algorithm")))
        for path, data in paths.items():
            require(request(base, token, path) == (200, data))

    blocked("outsider")
    if read_only:
        allowed(owner)
        installs(directory, base, scope, owner)
        stage(phase + ".owner", len(endpoints))
        stage(phase + ".npm-installs", len(TAGS))
        return
    membership = api(base, owner, scope + "/members", "POST", {"user_id": reader, "access_level": 40}, 201)
    require(membership["id"] == reader and membership["access_level"] == 40)
    allowed(peer)
    installs(directory, base, scope, peer)
    stage(phase + ".maintainer", len(endpoints))
    stage(phase + ".npm-installs", len(TAGS))
    api(base, owner, scope + f"/members/{reader}", "DELETE", expected=204)
    blocked("revoked")
    installs(directory, base, scope, peer, revoked=True)
    allowed(owner)
    stage(phase + ".revoked-npm-installs", len(TAGS))
    stage(phase + ".owner", len(endpoints))


def missing_tarball(command, rows, folder, env):
    from run import smoke

    # Drop the last tarball in the importer's source-ID order. Earlier writes
    # must roll back before the next process retries the original checkpoint.
    identity = max(rows, key=lambda row: row["id"])["files"][0]["id"]
    path = folder / "npm-files" / f"{number(identity)}.bin"
    blob = path.read_bytes()
    path.unlink()
    try:
        failed = smoke.run(BINARY, *command, env=env, check=False)
        require(failed.returncode != 0 and f"open bytes for source package file {identity}".encode() in failed.stderr)
        sql = "SELECT count(*) FROM generic_packages WHERE package_type='npm'"
        require(smoke.run("psql", env["DATABASE_URL"], "-XqAt", "-v", "ON_ERROR_STOP=1",
                          "-c", sql, env=env).stdout.strip() == b"0")
    finally:
        with path.open("xb") as output:
            output.write(blob)
    stage("converted.missing-tarball", 1)


def upload_inputs(directory, folder):
    # Only import-uploads and its replays need the original source metadata.
    return ["--source", folder / "uploads", "--metadata", folder / "uploads.ndjson",
            "--upload-metadata-root", directory / "frozen"]


def check_project(base, owner, scope):
    project = api(base, owner, scope)
    require(project["path_with_namespace"] == "root/renamed" and project["visibility"] == "private")


def restore_and_verify(directory, root, env, owner, peer, meta, objects):
    from run import smoke

    # A replay could repair missing data. Make the original input paths unavailable
    # until both the restored server and a fresh npm client have read the backup.
    with ExitStack() as cleanup:
        for name in ("frozen", "prepared"):
            original = directory / name
            held = directory / ("withheld-" + name)
            original.rename(held)
            cleanup.callback(held.rename, original)
        smoke.run(BINARY, "restore", "--source", directory / "backup", "--repos", root / "repos", env=env)
        with smoke.application(root, env, binary=BINARY) as base:
            check_project(base, owner, f"/api/v4/projects/{meta['project_id']}")
            check_access(directory, "restored-before-replay", base, owner, peer, meta, objects, read_only=True)


def target(directory, env, folder, meta, objects):
    from run import smoke

    def cli(*args):
        return smoke.run(BINARY, *args, env=env).stdout

    project = str(meta["project_id"])
    scope = "/api/v4/projects/" + project
    backup = directory / "backup"
    users = directory / "users.tsv"
    mappings = {}
    for phase in ("converted", "restored"):
        root = directory / phase
        root.mkdir()
        repos = root / "repos"
        name = ["--owner", "root", "--name", "original" if phase == "converted" else "renamed"]
        common = [*name, "--source-project", project]
        storage = [*common, "--source-instance", INSTANCE, "--repos", repos]
        uploads = ["import-uploads", *common, *upload_inputs(directory, folder), "--users", users]
        secure = ["import-secure-files", *storage, "--source", folder / "secure-files.json",
                  "--files", folder / "secure"]

        def load_files(first=False):
            for args, count in ((uploads, 2), (secure, 1)):
                require(json.loads(cli(*args)) == {"imported": count if first else 0, "matched": 0 if first else count,
                                                   "locally_deleted": 0})
            for kind in ("generic", "npm"):
                rows = [row for row in meta["packages"] if row["package_type"] == kind]
                command = ["import-" + kind + "-packages", *storage, "--users", users,
                           "--source", folder / (kind + ".ndjson"), "--files", folder / (kind + "-files")]
                if first and kind == "npm":
                    missing_tarball(command, rows, folder, env)
                result = json.loads(cli(*command))
                mappings[kind] = receipt(rows, result, None if first else mappings[kind])

        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            if phase == "converted":
                owner, peer = [cli("create-user", username).decode().strip() for username in ("root", "reader")]
                repo = ["import-repository", *name, "--preserve-source-instance", INSTANCE,
                        "--preserve-source-project-id", project, "--source", directory / "project.bundle", "--repos", repos]
                plan = json.loads(cli(*repo, "--dry-run"))
                cli(*repo, "--expect-snapshot", plan["snapshot_sha256"])
                load_files(first=True)
            else:
                restore_and_verify(directory, root, env, owner, peer, meta, objects)
                key = repos / ".forge-ci-variable-key"
                held = root / "withheld"
                key.rename(held)
                try:
                    failed = smoke.run(BINARY, *secure, env=env, check=False)
                    require(failed.returncode != 0 and not key.exists()
                            and b"CI variable encryption key is missing" in failed.stderr)
                finally:
                    held.rename(key)
                stage("restored.missing-key", 1)
            load_files()
            stage(phase + ".replayed", sum(map(len, objects.values())))
            with smoke.application(root, env, binary=BINARY) as base:
                if phase == "converted":
                    require(api(base, owner, scope)["path_with_namespace"] == "root/original")
                    api(base, owner, scope, "PUT", {"path": "renamed"})
                check_project(base, owner, scope)
                check_access(directory, phase, base, owner, peer, meta, objects)
                if phase == "restored":
                    deleted = [scope + f"/uploads/{meta['uploads'][0]['id']}",
                               scope + f"/secure_files/{meta['secure_files'][0]['id']}"]
                    for path in deleted:
                        api(base, owner, path, "DELETE", expected=204)
            if phase == "converted":
                cli("backup", "--repos", repos, "--destination", backup)
            else:
                for args, remaining in ((uploads, 1), (secure, 0)):
                    require(json.loads(cli(*args)) == {"imported": 0, "matched": remaining, "locally_deleted": 1})
                with smoke.application(root, env, binary=BINARY) as base:
                    for path in (deleted[0], deleted[1] + "/download"):
                        require(request(base, owner, path)[0] == 404)
                    survivor = meta["uploads"][1]["id"]
                    require(request(base, owner, scope + f"/uploads/{survivor}") == (200, objects["uploads"][survivor]))
                stage("restored.locally-deleted", len(deleted))


def exercise():
    os.chdir(ROOT)
    revision = run("git", "rev-parse", "HEAD").strip()
    require(__debug__ and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and Path(os.environ["GITHUB_WORKSPACE"]).resolve() == ROOT
            and os.environ.get("GITHUB_SHA") == revision and re.fullmatch("[a-f0-9]{40}", revision)
            and not run("git", "status", "--porcelain"))
    baseline()
    binary = digest()
    sys.path.insert(0, str(ROOT / "tests/compat"))
    with tempfile.TemporaryDirectory(prefix="ce-file-", dir="/tmp") as work:
        directory = Path(work)
        env = {"HOME": work, "TMPDIR": work, "PATH": os.environ["PATH"], "FORGE_BIN": str(BINARY),
               "NO_PROXY": "*", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
        with disposable(peer=True) as private:
            folder, meta, objects = capture(directory, private, env)
        target(directory, env, folder, meta, objects)
    require(digest() == binary and run("git", "rev-parse", "HEAD").strip() == revision
            and not run("git", "status", "--porcelain"))
    print(json.dumps({"ce": VERSION[0], "revision": VERSION[1], "candidate": revision, "binary_sha256": binary,
                      "uploads": len(meta["uploads"]), "secure_files": len(meta["secure_files"]),
                      "generic_packages": 1, "npm_tags": len(TAGS), "npm_versions": len(meta["npm"][NAME]["versions"]),
                      "source_bytes": sum(len(data) for store in objects.values() for data in store.values()),
                      "replays": 2, "locally_deleted": 2}))


if __name__ == "__main__":
    try:
        exercise()
    except Exception:
        sys.exit("Isolated file import failed. Missing evidence or unverified cleanup blocks completion.")
