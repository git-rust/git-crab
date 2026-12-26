"""Verify Forge's JWTs with the real GitLab Registry and OCI HTTP uploads/downloads."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
from urllib import error, parse, request

from run import api, smoke

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
ISSUER = "forge-registry-fixture"


def http(url, method="GET", headers=None, data=None):
    req = request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with request.urlopen(req, timeout=12) as response:
            return response.status, response.headers, response.read()
    except error.HTTPError as response:
        return response.code, response.headers, response.read()


def claims(token):
    _, body, _ = token.split(".")
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def credentials(root, name):
    key = root / f"{name}.key"
    cert = root / f"{name}.crt"
    smoke.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-noenc", "-keyout", key,
              "-out", cert, "-subj", f"/CN={name}", "-days", "1")
    return str(key), str(cert)


def registry_config(root, base, cert):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        addr = f"127.0.0.1:{sock.getsockname()[1]}"
    path = root / "registry.yml"
    path.write_text(f"""
version: 0.1
log:
  level: warn
database:
  enabled: false
storage:
  filesystem:
    rootdirectory: {root / 'blobs'}
http:
  addr: {addr}
auth:
  token:
    realm: {base}/jwt/auth
    service: container_registry
    issuer: {ISSUER}
    rootcertbundle: {cert}
""")
    return path, "http://" + addr


def exercise(base, registry, root, env, admin, binary):
    def call(path, method="GET", payload=None, expect=200):
        status, body = api(base, admin, path, method, payload)
        assert status == expect, (method, path, status, expect)
        return body

    def lookup(username):
        users = call("/users?username=" + username)
        return next(user["id"] for user in users if user["username"] == username)

    def mint(user, scopes):
        return call(f"/users/{lookup(user)}/personal_access_tokens", "POST", {
            "name": "registry fixture " + ",".join(scopes), "scopes": scopes,
        }, 201)

    def issue(user, secret, scopes=(), expect=200, service="container_registry"):
        args = parse.urlencode([("service", service), *(("scope", value) for value in scopes)])
        status, headers, data = http(base + "/jwt/auth?" + args, headers={"Authorization": smoke.auth(user, secret)})
        assert status == expect and headers["Cache-Control"] == "no-store", (status, expect)
        if expect != 200:
            assert "errors" in json.loads(data)
            return None
        token = json.loads(data)["token"]
        body = claims(token)
        assert body["sub"] == user and body["iss"] == ISSUER and body["aud"] == "container_registry"
        assert body["exp"] - body["iat"] == 300 and body["iat"] - body["nbf"] == 5
        return token

    def access(token):
        return {permit["name"]: permit["actions"] for permit in claims(token)["access"]}

    project = call("/projects", "POST", {"name": "oci-private", "visibility": "private",
                                         "initialize_with_readme": True}, 201)
    another = call("/projects", "POST", {"name": "oci-hidden", "visibility": "private"}, 201)
    name, hidden = project["path_with_namespace"], another["path_with_namespace"]
    scope = f"/projects/{project['id']}"
    for user, level in (("reader", 20), ("writer", 30)):
        call(scope + "/members", "POST", {"user_id": lookup(user), "access_level": level}, 201)
    reader = mint("reader", ["read_registry"])
    writer = mint("writer", ["read_registry", "write_registry"])
    push_only = mint("writer", ["write_registry"])
    unscoped = mint("writer", ["read_repository"])
    read_api = mint("reader", ["read_api"])
    want = f"repository:{name}:pull,push,delete,*"
    ping = registry + "/v2/"

    with smoke.process([binary, "serve", root / "registry.yml"], env, root / "registry.log") as process:
        def challenged():
            try:
                status, head, _ = http(ping)
                return status == 401 and f'realm="{base}/jwt/auth"' in head["WWW-Authenticate"]
            except error.URLError:
                return False

        smoke.wait_for(challenged, process, root / "registry.log")
        assert http(ping, headers={"Authorization": "Bearer " + issue("writer", writer["token"])})[0] == 200
        issue("writer", writer["token"], expect=404, service="unsupported")
        issue("reader", writer["token"], expect=401)
        issue("writer", unscoped["token"], expect=403)

        reader_token = issue("reader", reader["token"], [want])
        assert access(reader_token) == {name: ["pull"]}
        assert access(issue("reader", read_api["token"], [want])) == {name: ["pull"]}
        writer_token = issue("writer", writer["token"], [want])
        assert access(writer_token) == {name: ["pull", "push"]}
        assert access(issue("writer", push_only["token"], [want])) == {name: ["push"]}
        assert access(issue("tester", admin, [f"repository:{name}:pull"])) == {name: ["pull"]}
        assert api(base, reader["token"], "/user")[0] == 403
        assert smoke.git(env, "ls-remote", base + "/" + name + ".git",
                         credentials=smoke.auth("reader", reader["token"]), check=False).returncode != 0

        def at(path, token, method="GET", data=None, extra=None):
            return http(registry + path, method, {"Authorization": "Bearer " + token} | (extra or {}), data)

        image = f"/v2/{name}"
        uploads = image + "/blobs/uploads/"
        assert at(uploads, reader_token, "POST", b"")[0] in (401, 403)
        config = json.dumps({"architecture": "amd64", "os": "linux", "rootfs": {
            "type": "layers", "diff_ids": [],
        }}, separators=(",", ":")).encode()
        digest = "sha256:" + hashlib.sha256(config).hexdigest()
        status, head, _ = at(uploads, writer_token, "POST", b"")
        assert status == 202 and head["Location"]
        location = parse.urlsplit(head["Location"])
        upload_path = location.path + "?" + parse.urlencode(parse.parse_qsl(location.query) + [("digest", digest)])
        assert at(upload_path, writer_token, "PUT", config, {"Content-Type": "application/octet-stream"})[0] == 201

        manifest = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                               "config": {"mediaType": OCI_CONFIG, "digest": digest, "size": len(config)},
                               "layers": []}, separators=(",", ":")).encode()
        endpoint = image + "/manifests/fixture"
        assert at(endpoint, writer_token, "PUT", manifest, {"Content-Type": OCI_MANIFEST})[0] == 201
        expect_oci = {"Accept": OCI_MANIFEST}
        status, head, data = at(endpoint, reader_token, extra=expect_oci)
        assert status == 200 and data == manifest
        assert head["Docker-Content-Digest"] == "sha256:" + hashlib.sha256(manifest).hexdigest()
        assert at(image + "/blobs/" + digest, reader_token)[2] == config

        multiple = issue("writer", writer["token"], [
            f"repository:{name}:pull repository:{name}/child:push", f"repository:{hidden}:pull,push",
        ])
        assert access(multiple) == {name: ["pull"], f"{name}/child": ["push"]}
        wrong_repo = issue("tester", admin, [f"repository:{name}/child:pull"])
        assert at(endpoint, wrong_repo, extra=expect_oci)[0] in (401, 403)

        call(scope + "/archive", "POST", expect=201)
        assert access(issue("writer", writer["token"], [want])) == {name: ["pull"]}
        call(scope + "/unarchive", "POST", expect=201)
        call(f"/personal_access_tokens/{writer['id']}", "DELETE", expect=204)
        issue("writer", writer["token"], [want], expect=401)
        call(scope + "/members/" + str(lookup("reader")), "DELETE", expect=204)
        after = issue("reader", reader["token"], [want])
        assert access(after) == {} and at(endpoint, after, extra=expect_oci)[0] in (401, 403)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, type=Path)
    args = parser.parse_args()
    binary = args.registry.resolve()
    version = subprocess.check_output([binary, "--version"], text=True)
    if not re.search(r"\bv4\.43\.0-gitlab\b", version):
        raise AssertionError("Unexpected registry version")
    with tempfile.TemporaryDirectory(prefix="forge-oci-registry-") as directory:
        root, env = Path(directory), os.environ.copy()
        key, cert = credentials(root, "registry")
        _, unrelated = credentials(root, "unrelated")
        with smoke.cluster(root, env) as dsn:
            env["DATABASE_URL"] = dsn
            admin = smoke.run(smoke.BINARY, "create-user", "tester", env=env).stdout.decode().strip()
            smoke.run(smoke.BINARY, "grant-instance-admin", "tester", env=env)
            for user in ("reader", "writer"):
                smoke.run(smoke.BINARY, "create-user", user, env=env)
            with smoke.application(root, env) as disabled:
                assert http(disabled + "/jwt/auth?service=container_registry")[0] == 404
            env.update(FORGE_REGISTRY_KEY_FILE=key, FORGE_REGISTRY_CERT_FILE=cert, FORGE_REGISTRY_ISSUER=ISSUER)
            mismatch = smoke.run(smoke.BINARY, "serve", "--repos", root / "repos", env=env | {
                "FORGE_REGISTRY_CERT_FILE": unrelated,
            }, check=False)
            assert mismatch.returncode != 0 and b"does not match the RSA private key" in mismatch.stderr
            traditional_key = root / "registry-pkcs1.key"
            smoke.run("openssl", "pkey", "-in", key, "-traditional", "-out", traditional_key)
            with smoke.application(root, env | {"FORGE_REGISTRY_KEY_FILE": str(traditional_key)}) as base:
                assert http(base + "/jwt/auth?service=container_registry", headers={
                    "Authorization": smoke.auth("tester", admin),
                })[0] == 200
            with smoke.application(root, env) as base:
                _, registry = registry_config(root, base, cert)
                exercise(base, registry, root, env, admin, binary)
    print("PASS: real GitLab Registry accepted Forge JWTs, writer published the OCI manifest, reader pulled it, scopes and revocation enforced")
