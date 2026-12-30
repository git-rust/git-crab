"""R00. Bind merge bytes to W08 package files and W09 release and deployment records."""
import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import http.client
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

import ce_sources
import contributor as c
import contributor_local as local
import git_content
import ledger
import reviews

TAG = "r00"
ENVIRONMENT = "review-r00"
PACKAGE = "guide"
VERSION = "1.0.0"
RELEASE_NAME = "Contributor fixture"
BINARY = "guide.bin"
BASELINE = "baseline.txt"
PACKAGES = c.BASE+"/packages"
GENERIC = PACKAGES+"/generic/:package_name/*package_version/(*path/):file_name"
FILES = PACKAGES+"/:package_id/package_files"
DOWNLOAD = FILES+"/:package_file_id/download"
TAGS = c.BASE+"/repository/tags"
RELEASES = c.BASE+"/releases"
ENVIRONMENTS = c.BASE+"/environments"
DEPLOYMENTS = c.BASE+"/deployments"
SOURCE = {"generic_packages": (320, 1100), "tags": (686, 577), "releases": (932, 362),
          "environments": (140, 854), "deployments": (244, 175)}
CREATED = ("upload", "baseline", "tag", "release", "environment", "deployment")
READ = ("packages", "files", "by_name", "by_id", "tag_detail", "release_detail", "asset", "linked_file",
        "environment_detail", "deployment_detail")
REJECT = ("denied_upload", "denied_release")
PHASES = ("published", "reloaded", "removed", "revoked")
BINDINGS = ("tag", "release", "environment", "deployment", "tag_detail", "release_detail")
CONFLICTS = {
    "Repository is busy; retry": "repository_busy",
    "Release already exists": "duplicate_release",
    "Tag changed during release creation": "ref_transaction",
}


@contextmanager
def hold_repository(root):
    """Exclusive guard on the single disposable repository only for the negative control."""
    if root != Path.cwd() or not root.name.startswith("r00h-"):
        raise ValueError("unexpected lab directory")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    parent = os.open(root/"repos", flags)
    try:
        names = [name for name in os.listdir(parent) if name.endswith(".git")]
        if len(names) != 1 or not re.fullmatch(r"[a-f0-9-]{36}\.git", names[0]):
            raise ValueError("expected one fixture repository")
        fd = os.open(names[0], flags, dir_fd=parent)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def conflict_reason(headers, body):
    if headers.get("Content-Type") == "application/json":
        for message, reason in CONFLICTS.items():
            if body == {"message": message}:
                return reason
    return "unclassified"


def anchors(repo):
    result = {}
    for family, lines in SOURCE.items():
        path = f"spec/requests/api/{family}_spec.rb"
        content = subprocess.check_output([*ce_sources.git(repo), "show", ledger.CE+":"+path])
        if not all(content.splitlines()[i-1].strip().startswith(b"describe '") for i in lines):
            raise ValueError("unavailable CE selector")
        result[path] = dict(lines=list(lines), sha256=ledger.digest(content))
    return result


def upload_path(pid, filename):
    if not reviews.number(pid) or filename not in (BINARY, BASELINE, "denied.bin"):
        raise ValueError("unexpected package path")
    return f"/projects/{pid}/packages/generic/{PACKAGE}/{VERSION}/{filename}"


def transfer(origin, proc, token, method, path, body):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", origin)
    if (not match or not 1024 <= int(match[1]) <= 65535 or proc.poll() is not None
            or method not in ("GET", "PUT") or not path.startswith("/projects/") or ".." in path):
        raise ValueError("lost fixture")
    client = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=12)
    try:
        headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/octet-stream"}
        client.request(method, "/api/v4"+path, headers=headers, body=body)
        response = client.getresponse()
        raw = response.read(64*1024+1)
        if len(raw) > 64*1024:
            raise ValueError("large response")
        return response.status, response.headers, raw
    finally:
        client.close()


def validate_link(expected, observed, wanted, fetched):
    c.check(observed == expected and fetched == wanted, "W09", "release_to_package")


def manual_deployment(merged, owner_id):
    return dict(ref=TAG, sha=merged, status="success", deployable=None,
                user=dict(id=owner_id, username=c.NAMES[c.OWNER]))


def validate_record(merged, tag, release, environment, deployment, summary, *, owner_id):
    c.fields(tag, dict(name=TAG, commit=dict(id=merged)), "W09", "tag_to_merge")
    c.fields(release, dict(tag_name=TAG, name=RELEASE_NAME, commit=dict(id=merged), author=dict(id=owner_id)),
             "W09", "release_to_tag")
    deployment_id, environment_id = summary["deployment_id"], summary["environment_id"]
    last = dict(manual_deployment(merged, owner_id), id=deployment_id, iid=summary["deployment_iid"])
    c.fields(deployment, dict(**last, environment=dict(id=environment_id, name=ENVIRONMENT)),
             "W09", "deployment_to_tag")
    c.fields(environment, dict(id=environment_id, name=ENVIRONMENT, tier="testing", state="available",
                               last_deployment=last),
             "W09", "environment_to_deployment")


def complete(summary):
    expected = []
    for phase in PHASES:
        names = CREATED if phase == "published" else REJECT if phase in ("removed", "revoked") else ()
        expected.extend("publish."+phase+"."+name for name in (*names, *READ))
    observed = summary["steps"]
    c.check(summary["verified"] == list(PHASES), "R00", "missing_publication_slice")
    c.check(summary["linked_sha256"] == dict.fromkeys(PHASES, summary["sha256"]), "W09", "asset_digest_drift")
    c.check([row["selector"] for row in observed] == expected, "R00", "incomplete_publication")
    for row in observed:
        name = row["selector"].split(".")[-1]
        status = (403, 404) if name in REJECT else (201,) if name in CREATED else (200,)
        c.check(row["status"] in status, row["owner"], "publication_status")
        if name in BINDINGS:
            c.check(row.get("binding") is True, "W09", "missing_release_binding")


class Publication:
    def __init__(self, journey, origin, artifact, baseline, fault, *, root=None):
        self.journey = journey
        self.root = root
        self.origin = origin
        self.merged = journey.merged
        self.pid = journey.values["id"]
        c.check(artifact and baseline and artifact != baseline, "W03", "merged_package_input")
        self.files = {BINARY: artifact, BASELINE: baseline}
        self.links = {name: origin+"/api/v4"+upload_path(self.pid, name) for name in self.files}
        self.summary = dict(merge_sha=self.merged, bytes=len(artifact), sha256=ledger.digest(artifact),
                            tag_name=TAG, verified=[], metadata_only=True, fault=fault, steps=[], linked_sha256={})
        journey.result["publication"] = self.summary
        self.params = dict(id=self.pid, tag_name=TAG)

    def binding(self, operation):
        j = self.journey
        if operation == "environment":
            return dict(name=ENVIRONMENT, tier="testing", state="available")
        if operation == "deployment":
            return dict(manual_deployment(self.merged, j.actors[c.OWNER]),
                        environment=dict(id=self.params["environment_id"], name=ENVIRONMENT))
        commit = dict(id=self.merged, parent_ids=[j.base, j.topic])
        if operation in ("tag", "tag_detail"):
            release = None if operation == "tag" else dict(tag_name=TAG, description="")
            return dict(name=TAG, target=self.merged, commit=commit, release=release)
        return dict(tag_name=TAG, name=RELEASE_NAME, description="", commit=commit,
                    author=dict(id=j.actors[c.OWNER]), assets=dict(links=[self.asset]))

    def diagnose(self, headers, body):
        # A failed write is final. Sample both owner views once, without saving response data.
        self.summary["release_conflict"] = conflict_reason(headers, body)
        for operation, route in (("tag_detail", TAGS), ("release_detail", RELEASES)):
            key = "GET "+route+"/:tag_name"
            if key not in self.journey.routes:
                continue
            row = dict(owner="W09", role=c.OWNER, route=key, state="unavailable", status=None,
                       selector=f"publish.{self.phase}.conflict_{operation}")
            self.summary["steps"].append(row)
            path = route.replace(":id", str(self.pid))+"/"+TAG
            try:
                code, fields, value = self.journey.request(c.OWNER, "GET", path, None)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                continue
            row.update(status=code, state="unexpected_response")
            if fields.get("Content-Type") != "application/json":
                continue
            if code == 404 and value == {"message": "Not found"}:
                row["state"] = "not_found"
            elif code == 200:
                row["state"] = "mismatch"
                if operation == "tag_detail" and not git_content.errors(value, self.binding("tag")):
                    row["state"] = "tag_without_release"
                elif not git_content.errors(value, self.binding(operation)):
                    if operation == "tag_detail" or reviews.number(value["assets"]["links"][0].get("id")):
                        row["state"] = "bound"

    def call(self, operation, method, route, payload=None, *, actor=c.OWNER, filename=None):
        key = method+" "+route
        if key not in self.journey.routes:
            raise ValueError("unregistered route")
        if route == GENERIC:
            path = upload_path(self.pid, filename)
        else:
            path = re.sub(r":([a-z_]+)", lambda m: str(self.params[m[1]]), route)
        binary = route in (DOWNLOAD, GENERIC)
        owner = "W08" if route.startswith(PACKAGES) else "W09"
        send = self.binary if binary else self.journey.request
        busy = operation == "release" and self.summary["fault"] == "busy-release"
        with hold_repository(self.root) if busy else nullcontext():
            code, headers, body = send(actor, method, path, payload)
        self.summary["steps"].append(dict(owner=owner, selector=f"publish.{self.phase}.{operation}",
                                          role=actor, route=key, status=code))
        if operation == "release" and code == 409:
            self.diagnose(headers, body)
        if busy:
            c.check(code == 409, "R00", "missed_busy_release")
        if operation in REJECT:
            c.check(code in (403, 404), owner, operation)
            return None
        c.check(code == (201 if operation in CREATED else 200), owner, operation+"_status")
        if binary and method == "GET":
            if route == GENERIC:
                c.check(headers.get("X-Checksum-Sha256") == ledger.digest(body), owner, "download_checksum")
        elif not binary:
            c.check(headers.get("Content-Type") == "application/json", owner, operation+"_type")
        if operation in BINDINGS:
            c.fields(body, self.binding(operation), owner, operation+"_binding")
            if operation in ("release", "release_detail"):
                self.pin("link_id", body["assets"]["links"][0].get("id"))
            elif operation == "environment":
                self.pin("environment_id", body.get("id"))
            elif operation == "deployment":
                self.pin("deployment_id", body.get("id"))
                self.pin("deployment_iid", body.get("iid"))
            self.summary["steps"][-1]["binding"] = True
        return body

    def pin(self, name, value):
        c.check(reviews.number(value), "W08" if name.startswith("package") else "W09", name)
        c.check(self.params.setdefault(name, value) == value, "W08" if name.startswith("package") else "W09", name)
        self.summary[name] = value

    def create(self):
        self.call("upload", "PUT", GENERIC, self.files[BINARY], actor=c.DEV, filename=BINARY)
        self.call("baseline", "PUT", GENERIC, self.files[BASELINE], actor=c.DEV, filename=BASELINE)
        self.call("tag", "POST", TAGS, dict(tag_name=TAG, ref=self.merged))
        self.target = BASELINE if self.summary["fault"] == "wrong-asset" else BINARY
        self.asset = dict(name="Merged guide", url=self.links[self.target], link_type="package")
        self.call("release", "POST", RELEASES, dict(tag_name=TAG, name=RELEASE_NAME, assets=dict(links=[self.asset])))
        self.call("environment", "POST", ENVIRONMENTS, dict(name=ENVIRONMENT, tier="testing"))
        self.call("deployment", "POST", DEPLOYMENTS, dict(environment=ENVIRONMENT, ref=TAG,
                                                         tag=True, sha=self.merged, status="success"))

    def verify_files(self):
        packages = self.call("packages", "GET", PACKAGES)
        c.fields(packages, [dict(name=PACKAGE, version=VERSION, package_type="generic")], "W08", "package_identity")
        self.pin("package_id", packages[0].get("id"))
        records = self.call("files", "GET", FILES)
        c.check(len(records) == 2 and {row.get("file_name") for row in records} == self.files.keys(),
                "W08", "exact_files")
        for record in records:
            name = record["file_name"]
            c.fields(record, dict(size=len(self.files[name]), file_sha256=ledger.digest(self.files[name])),
                     "W08", "file_metadata")
            self.pin("package_file_id" if name == BINARY else "package_baseline_id", record.get("id"))
        c.check(self.params["package_file_id"] != self.params["package_baseline_id"], "W08", "distinct_file_ids")
        named = self.call("by_name", "GET", GENERIC, filename=BINARY)
        by_id = self.call("by_id", "GET", DOWNLOAD)
        c.check(named == by_id == self.files[BINARY], "W08", "package_to_merge")

    def verify_release(self):
        tag = self.call("tag_detail", "GET", TAGS+"/:tag_name")
        release = self.call("release_detail", "GET", RELEASES+"/:tag_name")
        links = release["assets"]["links"]
        link = self.call("asset", "GET", RELEASES+"/:tag_name/assets/links/:link_id")
        c.fields(link, links[0], "W09", "asset_identity")
        # Never connect to a URL read from an API. The only possible targets are the two fixture paths.
        filenames = [name for name, url in self.links.items() if url == link["url"]]
        c.check(len(filenames) == 1, "W09", "unexpected_asset")
        payload = self.call("linked_file", "GET", GENERIC, filename=filenames[0])
        environment = self.call("environment_detail", "GET", ENVIRONMENTS+"/:environment_id")
        deployment = self.call("deployment_detail", "GET", DEPLOYMENTS+"/:deployment_id")
        self.summary["linked_sha256"][self.phase] = ledger.digest(payload)
        validate_record(self.merged, tag, release, environment, deployment, self.summary,
                        owner_id=self.journey.actors[c.OWNER])
        validate_link(self.links[BINARY], link["url"], self.files[BINARY], payload)

    def visit(self, phase, origin, binary):
        c.check(origin == self.origin and self.journey.merged == self.merged, "W09", "publication_identity")
        self.phase, self.binary = phase, binary
        if phase == "published":
            self.create()
        elif phase in ("removed", "revoked"):
            self.call("denied_upload", "PUT", GENERIC, self.files[BINARY], actor=c.DEV, filename="denied.bin")
            self.call("denied_release", "GET", RELEASES+"/:tag_name", actor=c.DEV)
        self.verify_files()
        self.verify_release()
        self.summary["verified"].append(phase)


class Observer:
    """Reuse the original graph and process at each verified checkpoint."""
    labels = {"merged": "published", "reloaded": "reloaded", "after_restart": "removed", "after_revoked": "revoked"}

    def __init__(self, fault):
        if fault not in ("none", "wrong-asset", "busy-release"):
            raise ValueError("unexpected publication fault")
        self.fault = fault
        self.publication = None

    def __call__(self, label, journey, origin, tokens, proc, root):
        def binary(actor, method, path, body):
            return transfer(origin, proc, tokens[actor], method, path, body)

        if label == "merged":
            c.check(self.publication is None, "R00", "duplicate_publish")
            env = local.git._environment(root)
            merged = root/"merged"
            baseline = local.git._local(merged, env, "show", journey.base+":"+local.git.GUIDE)
            if journey.result["with_lfs"]:
                artifact = (merged/"guide.bin").read_bytes()
                c.check(ledger.digest(artifact) == journey.result["attachment_sha256"], "W03", "lost_lfs_binding")
            else:
                artifact = local.git._local(merged, env, "show", journey.merged+":"+local.git.GUIDE)
                c.check(artifact == journey.content, "W03", "lost_guide_binding")
            self.publication = Publication(journey, origin, artifact, baseline, self.fault, root=root)
        c.check(self.publication is not None and self.publication.journey is journey, "R00", "replaced_graph")
        self.publication.visit(self.labels[label], origin, binary)


def run(args, result):
    result["publication_sources"] = anchors(args.ce_source)
    local.run(args, result, observer=Observer(args.fault))
    complete(result["publication"])
    c.check(args.fault == "none", "R00", "accepted_wrong_asset")
    result["remaining"].remove("release")
    result["remaining"].remove("packages")
    result["remaining"].extend(["other_package_formats", "release_policy", "restored_publication"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("binary", "ce-source", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--lfs", action="store_true", help="Publish the attachment pulled from the merge.")
    parser.add_argument("--fault", choices=("none", "wrong-asset"), default="none")
    args = parser.parse_args()
    if (args.out.resolve().is_relative_to(ledger.ROOT) or args.out.resolve().is_relative_to(args.ce_source.resolve())
            or args.out.exists() or args.out.is_symlink()
            or any(name in os.environ for name in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))):
        parser.error("use an isolated process and fresh output outside both source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, local.interrupt)
    result = c.start("none")
    result.update(mode="composed_publication", outcome="blocked")
    with args.out.open("xb") as output:
        try:
            run(args, result)
        except c.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except local.t05.Difference as exc:
            result.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
        except (Exception, KeyboardInterrupt) as exc:
            result.update(outcome="blocked", lab_error=type(exc).__name__)
        result["fault"] = args.fault
        for trace in (result, result.get("publication")):
            if trace:
                trace["requested_routes"] = sorted({row["route"] for row in trace["steps"]})
        output.write(ledger.encode(result))
    print("R00 publication", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
