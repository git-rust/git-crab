"""R00. Publish an inert merge artifact to an owned Distribution and re-read it with Skopeo."""
import re
import socket

import contributor as c
import contributor_publish as publish
import ledger
import oci_local as oci

TARGET = oci.Target(c.PATH + "/tools/cache", c.NAMES[c.DEV], c.NAMES[c.OWNER])
TAG = "merged"


def requested(distribution, skopeo, publication, fault):
    if bool(distribution) != bool(skopeo) or distribution and not publication or fault == "wrong-oci" and not distribution:
        raise ValueError("OCI requires both pinned executables and publication")
    return bool(distribution)


def start():
    plan = oci.plan()
    return dict(distribution_sha256=plan["distribution_sha256"], skopeo_sha256=plan["skopeo_sha256"],
                matrix_sha256=plan["matrix_sha256"], checks=[], paired=False)


def complete(report, publication, phases):
    rows = report["checks"]
    c.check(report["distribution_sha256"] == oci.DIST and report["skopeo_sha256"] == oci.SKOPEO
            and report["matrix_sha256"] == oci.clients.PIN and report["paired"] is False
            and [row["stage"] for row in rows] == list(phases), "W08O", "oci_schedule")
    first = rows[0]
    c.check(re.fullmatch("sha256:[a-f0-9]{64}", first["manifest"])
            and type(first["repository_id"]) is int and first["repository_id"] > 0, "W08O", "oci_identity")
    for i, row in enumerate(rows):
        c.check(row["manifest"] == first["manifest"] and type(row["repository_id"]) is int
                and row["repository_id"] == first["repository_id"]
                and row["pushed"] is (i == 0) and row["pulled"] is True, "W08O", "oci_persistence")
        c.check(row["developer_read"] in ((200,) if i < 2 else (401, 403))
                and row["developer_upload"] in ((None,) if i < 2 else (401, 403)), "W08O", "oci_access")
        c.check(row["merge_sha"] == publication["merge_sha"] and row["sha256"] == publication["sha256"],
                "W08O", "oci_to_package")


class Observer:
    def __init__(self, args, report, root, env):
        self.args, self.report, self.root, self.env = args, report, root, env
        with socket.socket() as reservation:
            reservation.bind((oci.LOOPBACK, 0))
            self.port = reservation.getsockname()[1]
            oci.configure_issuer(root, env, self.port)

    def __call__(self, label, publication, origin, tokens, proc):
        names = {name: tokens[role] for role, name in c.NAMES.items()}
        app = oci.rest_local.Local(origin, proc)
        artifact = publication.files[publish.BASELINE if self.args.fault == "wrong-oci" else publish.BINARY]
        files = oci.image(publication.merged, artifact)
        with oci.serve(self.root, self.env, app, self.port, self.args.distribution) as registry:
            if label == "merged":
                oci.copy(self.args.skopeo, registry, names, ":"+TAG, files, self.root, push=True, target=TARGET)
            owner = oci.grant(app, names, TARGET.reader, TARGET)
            digest = oci.manifest(registry, owner, TAG, files, TARGET)
            oci.copy(self.args.skopeo, registry, names, "@"+digest, files, self.root, push=False, target=TARGET)
            path = oci.metadata(app, names, publication.pid, {TAG: digest}, TARGET)
            developer = oci.grant(app, names, TARGET.writer, TARGET)
            removed = label in ("after_restart", "after_revoked")
            base = "/v2/"+TARGET.repository
            status, headers, content = oci.exchange(registry, base+"/manifests/"+TAG, headers=developer,
                                                    statuses=(200, 401, 403))
            denied = None
            if removed:
                denied, _, _ = oci.exchange(registry, base+"/blobs/uploads/", method="POST", headers=developer,
                                            statuses=(202, 401, 403))
                c.check(status in (401, 403) and denied in (401, 403), "W08O", "oci_access")
                c.check(oci.manifest(registry, owner, TAG, files, TARGET) == digest, "W08O", "oci_after_denial")
            else:
                c.check(status == 200 and headers["Docker-Content-Digest"] == digest
                        and content == files["manifest.json"], "W08O", "oci_developer_read")
        self.report["checks"].append(dict(
            stage=label, merge_sha=publication.merged, sha256=ledger.digest(artifact),
            manifest=digest, pushed=label == "merged", pulled=True, repository_id=int(path.split("/")[-2]),
            developer_read=status, developer_upload=denied))
