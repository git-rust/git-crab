"""Independent pins for inputs consumed by an E8 conversion."""
import base64
import contextlib
from copy import deepcopy
from functools import cache
import gzip
import hashlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

import conversion_copies as copies
import ledger
import test_conversion_stages


PAYLOAD = hashlib.shake_256(b"e701234567-lfs\n").digest(65536)
OID = hashlib.sha256(PAYLOAD).hexdigest()
MEMBERS = {
    "./ce.tar": f"gitlab-rails/shared/lfs-objects/{OID[:2]}/{OID[2:4]}/{OID[4:]}",
    "./forge.tar": f"repos/11111111-aaaa-bbbb-cccc-222222222222.git/forge-lfs/{OID[:2]}/{OID[2:]}",
}


def archive(*entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as out:
        for path, data in entries:
            info = tarfile.TarInfo(path)
            if isinstance(data, str):
                info.type = tarfile.SYMTYPE
                info.linkname = data
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def registry_image(tag, *, payload=None, size_delta=0, diff=None, mtime=0):
    payload = payload if payload is not None else hashlib.shake_256(f"forge-e7-{tag}\n".encode()).digest(65536)
    tar = archive(("payload.bin", payload))
    layer = gzip.compress(tar, mtime=mtime)
    config = ledger.encode(dict(architecture="amd64", os="linux",
                                rootfs=dict(type="layers", diff_ids=[diff or "sha256:" + ledger.digest(tar)])))
    manifest = ledger.encode(dict(schemaVersion=2, mediaType="application/vnd.oci.image.manifest.v1+json",
        config=dict(mediaType="application/vnd.oci.image.config.v1+json",
                    digest="sha256:" + ledger.digest(config), size=len(config) + size_delta),
        layers=[dict(mediaType="application/vnd.oci.image.layer.v1.tar+gzip",
                     digest="sha256:" + ledger.digest(layer), size=len(layer))]))
    files = {}
    tree = "registry/blobs/docker/registry/v2"
    repo = tree + "/repositories/e8001122334455owner/e701234567-registry"
    for content in (config, layer, manifest):
        digest = ledger.digest(content)
        files[f"{tree}/blobs/sha256/{digest[:2]}/{digest}/data"] = content
        if content is not manifest:
            files[f"{repo}/_layers/sha256/{digest}/link"] = ("sha256:" + digest).encode()
    digest = ledger.digest(manifest)
    ref = ("sha256:" + digest).encode()
    files[f"{repo}/_manifests/revisions/sha256/{digest}/link"] = ref
    files[f"{repo}/_manifests/tags/{tag}/index/sha256/{digest}/link"] = ref
    files[f"{repo}/_manifests/tags/{tag}/current/link"] = ref
    receipt = dict(op="registry", tag=tag, file="sha256:" + ledger.digest(payload), manifest=ref.decode(),
                   first_release_verified=True,
                   reporter_publish=dict(generic=403, oci=401), outsider_read=dict(generic=404, oci=401))
    return files, receipt


@cache
def registry_files():
    files = {}
    for phase, count in ((0, 2), (1, 100)):
        for i in range(1, count + 1):
            image, receipt = registry_image(f"{phase}.0.{i}")
            files.update(image)
    return files, receipt, archive(*files.items())


def producer(payload):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("assembled.bin"), payload)
        info = archive.getinfo("assembled.bin")
    metadata = ledger.encode(dict(size=info.file_size, zipped=info.compress_size, crc=info.CRC))
    fields = [b"GitLab Build Artifacts Metadata 0.0.2\n", b"{}", b"assembled.bin", metadata]
    record = b"".join(len(field).to_bytes(4, "big") + field for field in fields)
    return buffer.getvalue(), gzip.compress(record, mtime=0)


def ci_history(sha="a" * 40):
    """Match the E7 API projection and CI history export, including logs awaiting archival."""
    rows, logs, files = [], {}, {}
    stamp = "2026-03-01T10:12:15+00:00"
    project_hash = ledger.digest(b"5")
    root = f"gitlab-rails/shared/artifacts/{project_hash[:2]}/{project_hash[2:4]}/{project_hash}/2026_03_01"
    payload = hashlib.shake_256(b"forge-e7\n").digest(65536)
    for index in range(22):
        pipeline = 51 + 3 * index
        assembled = payload + f"{pipeline}-{sha}\n".encode()
        digest = ledger.digest(assembled)
        jobs = []
        for offset, (role, stage) in enumerate((("producer", "build"), ("consumer", "test"))):
            jid = 400 + index * 5 + offset
            trace = f"private-job-{jid}\n".encode()
            artifacts = []
            if role == "producer":
                archive, metadata = producer(assembled)
                artifacts.extend([(1, "artifacts.zip", archive), (2, "metadata.gz", metadata)])
            else:
                trace += f"{digest}  assembled.bin\n".encode()
            logs[jid] = ledger.digest(trace)
            if index % 2:
                files[f"gitlab-ci/builds/2026_03/5/{jid}.log"] = trace
            else:
                artifacts.append((3, "job.log", trace))
            exported = []
            for kind, filename, content in artifacts:
                aid = 10 * jid + kind
                files[f"{root}/{jid}/{aid}/{filename}"] = content
                exported.append(dict(id=aid, type=kind, filename=filename, location=None, path=None,
                                     store=1, created_at=stamp, size=len(content), sha256=ledger.digest(content)))
            jobs.append(dict(id=jid, name=role, stage=stage, type="Ci::Build", status="success",
                             created_at=stamp, artifacts=exported))
        rows.append(dict(project_id=5, id=pipeline, iid=1+index, sha=sha, status="success",
                         user_id=1, ref="main", source=5, jobs=jobs))
    state = dict(ci=dict(op="ci", jobs=["producer", "consumer"], sha=sha, status="success",
                         artifact_verified=True, outsider=404),
                 pipelines=dict(first=rows[0]["id"], last=rows[-1]["id"], last_artifact_sha256=digest))
    return state, rows, logs, files


def storage_archive(name, *entries):
    files = ci_history()[3] if name == "./ce.tar" else registry_files()[0]
    return archive(*entries, *files.items())


def sums(values):
    return "".join(f"{value}  {key}\n" for key, value in values.items())


def repository(pid):
    digest = hashlib.sha256(str(pid).encode()).hexdigest()
    return f"{pid} @hashed/{digest[:2]}/{digest[2:4]}/{digest}\n".encode()


def protection(pid, key, name="main"):
    level = dict(id=key+30, protected_branch_id=key, access_level=40, user_id=None,
                 group_id=None, deploy_key_id=None)
    return dict(project_id=pid, id=key, name=name, created_at="2025-01-02T12:01:11", updated_at=None,
                code_owner_approval_required=False, allow_force_push=False,
                push_access_levels=[level], merge_access_levels=[dict(level)], unprotect_access_levels=[])


def public_row(uid, role):
    # Deliberately synthetic wire bytes for the framing and ownership checks.
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes([uid]) * 32
    title = "e701234567-git-" + role
    return dict(id=uid+20, user_id=uid, title=title,
                key="ssh-ed25519 " + base64.b64encode(blob).decode() + " " + title,
                fingerprint_sha256=base64.b64encode(hashlib.sha256(blob).digest()).decode(),
                usage_type=0, type=None, state="active", external=False, user_type=0,
                isolated_organization=False, created_at="2026-01-01T10:00:00+00:00",
                expires_at=None, last_used_at=None)


def access_exports():
    names = {i: "e8001122334455" + role for i, role in enumerate(("owner", "developer", "reporter", "outsider"), 1)}
    accounts = [dict(id=i, username=name, name=name, state="active", user_type=0, external=False,
                     verified_primary_email=None, profile={}) for i, name in names.items()]
    members = []
    grants = []
    for pid in (5, 7, 11, 12):
        for uid, level in ((1, 50), (2, 30), (3, 20)):
            if uid != 1 and pid not in (7, 11):
                continue
            members.append(dict(id=len(members)+1, source_type="Project", source_id=pid, user_id=uid,
                                access_level=level, expires_at=None, state=0, forge_import_restricted=False,
                                created_at="2026-01-01T11:00:00+00:00"))
            grants.append((pid, names[uid], level))
    rows = [public_row(i, role) for i, role in enumerate(("developer", "reporter", "outsider"), 2)]
    return {"ce/keys": b"".join(map(ledger.encode, rows)),
            "ce/accounts": b"".join(map(ledger.encode, accounts)), "ce/members": b"".join(map(ledger.encode, members)),
            "ce/grants": "".join(f"{pid}\t{name}\t{level}\n" for pid, name, level in sorted(grants)).encode()}


def issue_rows():
    common = dict(project_id=12, namespace_id=27, author_id=1, state_id=1, state="opened", confidential=False,
                  discussion_locked=None, service_desk_reply_to=None, imported_from=0, closed_at=None, closed_by_id=None,
                  created_at="2026-03-01T10:00:00+09:00", updated_at="2026-03-01T10:03:00+09:00")
    events = [
        dict(id=5000+2*i, issue_id=3001, user_id=1, namespace_id=27, state="closed" if i % 2 else "reopened",
             created_at=f"2026-03-01T01:00:{i:02}.123456+00:00", imported_from=0,
             merge_request_id=None, epic_id=None, source_commit=None, source_merge_request_id=None,
             close_after_error_tracking_resolve=False, close_auto_resolve_prometheus_alert=False)
        for i in range(1, 45)
    ]
    return [dict(common, id=3001, iid=1, title="E7 work item e701234567", description="Review **release**",
                 resource_state_events=events),
            dict(common, id=3002, iid=2, title="e701234567-ce", description=None, resource_state_events=[],
                 created_at="2026-03-01T10:04:00+09:00", updated_at="2026-03-01T10:05:00+09:00")]


def fixture(folder):
    pins, _, raw = test_conversion_stages.fixtures()
    raw["rounds"]["B"] = None
    for state in raw["rounds"]["A"]["state"].values():
        state["supplemental"] = dict(lfs=dict(passed=True, content_sha256=OID, commit="a"*40))
        state["registry"] = deepcopy(registry_files()[1])
    raw["rounds"]["A"]["state"]["ce"].update(
        projects=dict(git=11, ci=5, registry=7, ui=12), work_item=1,
        marker=dict(id=3002, iid=2, project_id=12, deleted=3, retried=True, outsider=404),
        ui=dict(title="E7 work item e701234567", description="Review **release**", state="opened", outsider=404))
    exchange = raw["exchange"]
    del exchange["resume"]
    exchange["round_b"] = "blocked before writes"
    for name in ("ce", "direct", "fence"):
        (folder / name).mkdir()
    hashes = {}
    access = access_exports()
    state, pipelines, logs, _ = ci_history()
    raw["rounds"]["A"]["state"]["ce"].update(state)
    access["ce/pipelines"] = b"".join(map(ledger.encode, pipelines))
    access["ce/traces.sha256"] = sums({f"{jid}.log": digest for jid, digest in logs.items()}).encode()
    for name in ("./ce.tar", "./forge.tar", "./ce-registry.tar", "ce/traces.sha256", "ce/keys",
                 "ce/members", "ce/grants", "ce/accounts", "ce/repositories", "ce/lfs", "ce/issues",
                 "ce/pipelines", "ce/branches-11", "ce/branches-7", "ce/branches-12", "ce/branches-5",
                 "fence/queues", "fence/watermark"):
        content = access.get(name, ("private-" + name).encode())
        if name in MEMBERS:
            content = storage_archive(name, (MEMBERS[name], PAYLOAD))
        if name == "./ce-registry.tar":
            content = registry_files()[2]
        if name == "ce/lfs":
            content = f"{OID}\t65536\n".encode()
        if name == "ce/issues":
            content = b"".join(map(ledger.encode, issue_rows()))
        if name == "ce/repositories":
            content = b"".join(repository(pid) for pid in (11, 5, 7, 12))
        if name.startswith("ce/branches-"):
            pid = int(name.split("-")[1])
            content = b"" if pid == 12 else ledger.encode(protection(pid, pid))
            if pid == 11:
                content = ledger.encode(protection(pid, 50, "feature-02")) + content
        (folder / name).write_bytes(content)
        hashes[name] = ledger.digest(content)
    exchange["checkpoint"]["sha256"] = hashes
    (folder / "SHA256SUMS").write_text(sums(hashes))
    sql = {}
    for source, target in (("ce", "forge"), ("forge", "ce")):
        item = exchange[source + "_to_" + target]
        item["converted"] = dict(passed=False)
        del item["proof"]
        name = source + ".sql"
        content = ("private-" + name).encode()
        (folder / "direct" / name).write_bytes(content)
        sql[name] = item["direct"]["source_sha256"] = ledger.digest(content)
    (folder / "direct/SHA256SUMS").write_text(sums(sql))
    return dict(pins, driver=raw["environment"]["driver_revision"], attempt=exchange["checkpoint"]["attempt"]), raw


class CheckpointInputs(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.pins, self.raw = fixture(self.root)
        self.exchange = self.raw["exchange"]
        self.index = self.exchange["checkpoint"]["sha256"]

    def verify(self):
        data = ledger.encode(self.raw)
        return copies.verify(self.root, (data, ledger.digest(data)), **self.pins)

    def reject(self):
        with self.assertRaises((ValueError, OSError, KeyError)):
            self.verify()

    def test_complete_copy_with_access_exports(self):
        result = self.verify()
        self.assertEqual(result["storage_files"], 18)
        self.assertEqual(result["sql_files"], 2)
        self.assertTrue(result["inputs_match"])
        self.assertFalse(result["conversion_verified"])
        self.assertFalse(result["release"])
        self.assertEqual(result["behavioral_passes"], 0)
        self.assertNotIn(b"private-", ledger.encode(result))

    def repin(self, name, data):
        (self.root / name).write_bytes(data)
        self.index[name] = ledger.digest(data)
        (self.root / "SHA256SUMS").write_text(sums(self.index))

    def test_access_counts_without_identities(self):
        report = self.verify()
        self.assertEqual((report["accounts"], report["direct_memberships"], report["effective_grants"]), (4, 8, 8))
        self.assertNotIn("e8001122334455", str(report))

    def change_access(self, file, row, **changes):
        records = [ledger.decode(line) for line in access_exports()[file].splitlines()]
        records[row].update(changes)
        self.repin(file, b"".join(map(ledger.encode, records)))

    def test_reordered_public_rows_do_not_disclose_any_identity(self):
        rows = access_exports()["ce/keys"].splitlines()
        self.repin("ce/keys", b"".join(row + b"\n" for row in reversed(rows)))
        result = self.verify()
        self.assertEqual(result["account_ssh_keys"], 3)
        for row in rows:
            for field in ("title", "key", "fingerprint_sha256"):
                self.assertNotIn(ledger.decode(row)[field], str(result))

    def test_regular_key_class_and_last_use(self):
        self.change_access("ce/keys", 1, type="Key", last_used_at="2026-01-08T11:00:00.012345+00:00")
        self.assertTrue(self.verify()["inputs_match"])

    def test_empty_missing_repeated_or_unscoped_key_records(self):
        rows = access_exports()["ce/keys"].splitlines(keepends=True)
        for data in (b"", b"".join(rows[1:]), b"".join(rows+rows[:1]), b"".join(rows).rstrip(),
                     b"".join(rows)+b"\n", b"".join(rows)+ledger.encode(public_row(1, "owner"))):
            self.repin("ce/keys", data)
            self.reject()

    def test_key_identifiers_are_unique_and_scoped(self):
        for change in (dict(id=23), dict(id=0), dict(id=True), dict(id=2**63), dict(user_id=1),
                       dict(user_id=3), dict(user_id=92), dict(user_id=2.0), dict(unknown=False)):
            self.change_access("ce/keys", 0, **change)
            self.reject()

    def test_swap_owners_while_preserving_all_three_ids(self):
        rows = [ledger.decode(line) for line in access_exports()["ce/keys"].splitlines()]
        rows[1]["user_id"], rows[0]["user_id"] = rows[0]["user_id"], rows[1]["user_id"]
        self.repin("ce/keys", b"".join(map(ledger.encode, rows)))
        self.reject()

    def test_reject_ineligible_or_expiring_key(self):
        for change in (dict(type="DeployKey"), dict(usage_type=1), dict(usage_type=2), dict(usage_type=False),
                       dict(isolated_organization=True), dict(user_type=False), dict(user_type=1), dict(state="blocked"),
                       dict(external=True), dict(external=0), dict(expires_at="2026-01-31"), dict(created_at=None),
                       dict(last_used_at=True)):
            self.change_access("ce/keys", 1, **change)
            self.reject()

    def test_round_b_and_other_run_keys_even_with_matching_comments(self):
        for title in ("e701234567-git-developer-b", "e701234568-git-developer", "e701234567-git-reporter"):
            key = public_row(2, "developer")["key"].rsplit(" ", 1)[0] + " " + title
            self.change_access("ce/keys", 0, title=title, key=key)
            self.reject()

    def test_public_key_framing_and_comment_match_the_fixed_profile(self):
        key = public_row(2, "developer")["key"]
        for other in (None, 1, key + " extra", key + "\n", key.replace("developer", "reporter"),
                      key.replace("ssh-ed25519", "ssh-rsa"), key.replace(" ", "  "), "ssh-ed25519 ! invalid"):
            self.change_access("ce/keys", 0, key=other)
            self.reject()

    def test_recomputed_fingerprint_cannot_mask_malformed_wire_data(self):
        row = public_row(2, "developer")
        raw = base64.b64decode(row["key"].split()[1])
        for other in (raw[:-1], raw+b"x", raw.replace(b"ed25519", b"unknown"), raw[:18]+b"!"+raw[19:]):
            self.change_access("ce/keys", 0, key="ssh-ed25519 " + base64.b64encode(other).decode() + " " + row["title"],
                               fingerprint_sha256=base64.b64encode(hashlib.sha256(other).digest()).decode())
            self.reject()

    def test_mismatched_or_reused_public_material(self):
        item = public_row(2, "developer")
        self.change_access("ce/keys", 1, fingerprint_sha256=item["fingerprint_sha256"])
        self.reject()
        self.change_access("ce/keys", 1, key=item["key"].replace("developer", "reporter"),
                           fingerprint_sha256=item["fingerprint_sha256"])
        self.reject()

    def test_missing_or_repeated_fixture_user(self):
        for update in (dict(id=1), dict(username="otherowner"), dict(id=True), dict(id=2**63),
                       dict(username="otherreviewer"), dict(username="other\treporter")):
            self.change_access("ce/accounts", 1, **update)
            self.reject()

    def test_ineligible_account_even_without_a_grant(self):
        for update in (dict(state="blocked"), dict(external=True), dict(user_type=1), dict(user_type=False),
                       dict(verified_primary_email="private@example.invalid")):
            self.change_access("ce/accounts", 3, **update)
            self.reject()

    def test_account_ids_swapped_without_grants_changing(self):
        data = access_exports()["ce/accounts"]
        self.repin("ce/accounts", data.replace(b'"id":2', b'"id":0').replace(b'"id":3', b'"id":2')
                   .replace(b'"id":0', b'"id":3'))
        self.reject()

    def test_restricted_inactive_or_expiring_member(self):
        for update in (dict(state=1), dict(state=False), dict(expires_at="2030-01-01"),
                       dict(forge_import_restricted=True), dict(source_type="Group")):
            self.change_access("ce/members", 2, **update)
            self.reject()

    def test_different_project_user_level_or_membership_id(self):
        for update in (dict(id=1), dict(user_id=1), dict(user_id=True), dict(user_id=4), dict(user_id=9),
                       dict(source_id=99), dict(source_id=7.0), dict(access_level=30.0), dict(access_level=40)):
            self.change_access("ce/members", 2, **update)
            self.reject()

    def test_grant_loss_extra_reordering_or_stale_level(self):
        data = access_exports()["ce/grants"]
        first, rest = data.split(b"\n", 1)
        for altered in (rest, first + b"\n" + data, rest + first + b"\n", data.replace(b"\t20\n", b"\t30\n", 1),
                        data.rstrip(), data.replace(b"developer", b"outsider", 1)):
            self.repin("ce/grants", altered)
            self.reject()

    def test_consistent_unauthorized_promotion_fails_even_with_both_indexes_repinned(self):
        self.change_access("ce/members", 2, access_level=40)
        self.repin("ce/grants", access_exports()["ce/grants"].replace(b"\t30\n", b"\t40\n", 1))
        self.reject()

    def test_git_policy_cannot_be_moved_to_owner_only_project(self):
        self.repin("ce/branches-11", ledger.encode(protection(11, 11)))
        self.repin("ce/branches-5", ledger.encode(protection(5, 5)) + ledger.encode(protection(5, 50, "feature-02")))
        self.reject()

    def test_no_clone_after_grants_rehashed_as_empty(self):
        self.repin("ce/grants", b"")
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()/"copy"
        with self.assertRaises(ValueError):
            data = ledger.encode(self.raw)
            copies.clone(self.root, target, (data, ledger.digest(data)), **self.pins)
        self.assertFalse(target.exists())

    def test_lfs_both_origins_without_payload_or_object_names_in_report(self):
        result = self.verify()
        self.assertEqual((result["lfs_origins_verified"], result["lfs_bytes_per_origin"]), (2, 65536))
        self.assertNotIn(OID, str(result))
        for name in MEMBERS.values():
            self.assertNotIn(name, str(result))

    def test_rehashed_wrong_bytes_and_wrong_size_stay_blocked(self):
        for name, member in MEMBERS.items():
            for changed in (PAYLOAD[:-1], b"!"*65536):
                self.repin(name, storage_archive(name, (member, changed)))
                self.reject()
            self.repin(name, storage_archive(name, (member, PAYLOAD)))
            self.verify()

    def test_rehashed_wrong_layout_and_indirect_members(self):
        for name, member in MEMBERS.items():
            parent = member.rsplit("/", 1)[0]
            for entries in ([(member + ".other", PAYLOAD)], [(member, "private")],
                            [(parent, "other"), (member, PAYLOAD)], [(member, PAYLOAD)] * 2,
                            [("other", PAYLOAD)], [("../" + member, PAYLOAD)]):
                self.repin(name, storage_archive(name, *entries))
                self.reject()
            self.repin(name, storage_archive(name, (member, PAYLOAD)))

    def test_truncated_or_concatenated_tar(self):
        name = "./ce.tar"
        data = storage_archive(name, (MEMBERS[name], PAYLOAD))
        for bad in (data[:495], data[:65536], data.rstrip(b"\0"), data + data, data + b"hidden"):
            self.repin(name, bad)
            self.reject()

    def test_alias_in_other_project_does_not_prove_single_object(self):
        name = "./forge.tar"
        path = MEMBERS[name]
        self.repin(name, storage_archive(name, (path, PAYLOAD), (path.replace("11111111", "22222222", 1), PAYLOAD)))
        self.reject()

    def test_sql_export_must_name_only_the_expected_object(self):
        data = (self.root / "ce/lfs").read_bytes()
        for changed in (b"", data * 2, data.replace(b"65536", b"65535"), data.replace(OID.encode(), b"0"*64)):
            self.repin("ce/lfs", changed)
            self.reject()

    def test_source_lfs_must_be_bound_to_both_clients_and_round_a(self):
        for state in self.raw["rounds"]["A"]["state"].values():
            item = state["supplemental"]["lfs"]
            for change in (dict(passed=1), dict(commit="bad"), dict(content_sha256="0"*64)):
                state["supplemental"]["lfs"] = item | change
                self.reject()
            state["supplemental"]["lfs"] = item
        for state in self.raw["rounds"]["A"]["state"].values():
            state["supplemental"]["lfs"]["content_sha256"] = "0"*64
        self.reject()

    def test_direct_migration_success_is_not_required_or_forbidden(self):
        direct = self.exchange["ce_to_forge"]["direct"]
        del direct["error"], direct["startup"]
        direct.update(passed=True, compatible=True)
        self.assertTrue(self.verify()["inputs_match"])

    def test_expiring_artifact_locks_are_pinned_when_present(self):
        path = self.root / "ce/artifact-locks.json"
        path.write_bytes(b"{}")
        self.reject()
        self.index["ce/artifact-locks.json"] = ledger.digest(path.read_bytes())
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.assertEqual(self.verify()["storage_files"], 19)
        path.unlink()
        self.reject()

    def test_rewritten_archive_and_local_hash_do_not_override_capture(self):
        for name in ("./ce.tar", "./forge.tar", "./ce-registry.tar", "ce/keys", "fence/watermark"):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes()
                path.write_bytes(b"changed")
                (self.root / "SHA256SUMS").write_text(sums({**self.index, name: ledger.digest(b"changed")}))
                self.reject()
                path.write_bytes(before)

    def test_manifest_alone_cannot_cover_a_changed_file(self):
        for name in (*self.index, "direct/ce.sql", "direct/forge.sql"):
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_bytes()
                path.write_bytes(before + b"1")
                self.reject()
                path.write_bytes(before)

    def test_swapped_sql_with_recalculated_local_manifest(self):
        paths = [self.root / "direct" / name for name in ("ce.sql", "forge.sql")]
        left, right = [path.read_bytes() for path in paths]
        paths[0].write_bytes(right)
        paths[1].write_bytes(left)
        (self.root / "direct/SHA256SUMS").write_text(sums({p.name: ledger.digest(p.read_bytes()) for p in paths}))
        self.reject()

    def test_missing_input_even_when_capture_and_manifest_agree(self):
        del self.index["fence/queues"]
        (self.root / "fence/queues").unlink()
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.reject()

    def test_branch_export_must_match_repository_set(self):
        self.index["ce/branches-9"] = self.index.pop("ce/branches-7")
        (self.root / "ce/branches-7").rename(self.root / "ce/branches-9")
        (self.root / "SHA256SUMS").write_text(sums(self.index))
        self.reject()

    def test_no_duplicate_project_id_or_repository(self):
        for last in (repository(7), repository(7).replace(b"7 ", b"12 ")):
            with self.subTest(last=last):
                data = repository(11) + repository(5) + repository(7) + last
                (self.root / "ce/repositories").write_bytes(data)
                self.index["ce/repositories"] = ledger.digest(data)
                (self.root / "SHA256SUMS").write_text(sums(self.index))
                self.reject()

    def test_repository_paths_are_bound_to_project_ids(self):
        data = (self.root/"ce/repositories").read_bytes()
        self.assertEqual(self.verify()["protected_branches"], 4)
        for wrong in (data.replace(b"11 ", b"13 ").replace(b"7 ", b"11 ").replace(b"13 ", b"7 "),
                      data.replace(b"@hashed/", b"@hashed/../", 1), data.replace(b"@hashed/", b"@hashed/00/", 1)):
            self.repin("ce/repositories", wrong)
            self.reject()

    def test_repin_cannot_exchange_projects_or_policy_parents(self):
        name = "ce/branches-7"
        for value in (dict(project_id=5), dict(id=11), dict(id=True), dict(project_id=7.0),
                      dict(name="main*"), dict(allow_force_push=0), dict(allow_force_push=True),
                      dict(code_owner_approval_required=True), dict(unprotect_access_levels=[{}])):
            self.repin(name, ledger.encode(protection(7, 7) | value))
            self.reject()

    def test_repin_cannot_grant_an_exception_or_lower_the_role(self):
        for kind in ("push_access_levels", "merge_access_levels"):
            for change in (dict(user_id=3), dict(group_id=1), dict(deploy_key_id=4),
                           dict(access_level=30), dict(access_level=40.0), dict(id=0), dict(id=41),
                           dict(protected_branch_id=5), dict(protected_branch_id=True),
                           dict(member_role_id=3), dict(protected_branch_namespace_id=5)):
                row = protection(7, 7)
                row[kind][0].update(change)
                self.repin("ce/branches-7", ledger.encode(row))
                self.reject()

    def test_single_level_per_action(self):
        for kind in ("push_access_levels", "merge_access_levels"):
            for count in (0, 2):
                row = protection(7, 7)
                row[kind] *= count
                self.repin("ce/branches-7", ledger.encode(row))
                self.reject()

    def test_no_duplicate_keys_blank_rows_or_unbounded_exports(self):
        raw = ledger.encode(protection(7, 7))
        for data in (raw.replace(b'{', b'{"id":7,', 1), raw + b"\n", raw.rstrip(), raw * 100, b""):
            self.repin("ce/branches-7", data)
            self.reject()

    def test_four_rules_must_cover_three_default_branches_and_feature(self):
        self.repin("ce/branches-11", ledger.encode(protection(11, 11)))
        self.repin("ce/branches-12", ledger.encode(protection(12, 12)))
        self.reject()
        self.repin("ce/branches-12", ledger.encode(protection(12, 50, "feature-02")))
        self.reject()
        self.repin("ce/branches-12", b"")
        self.repin("ce/branches-11", ledger.encode(protection(11, 11)) + ledger.encode(protection(11, 50)))
        self.reject()

    def test_no_clone_published_for_invalid_protection(self):
        self.repin("ce/branches-7", ledger.encode(protection(7, 7) | dict(allow_force_push=True)))
        raw = ledger.encode(self.raw)
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()/"copy"
        with self.assertRaises(ValueError):
            copies.clone(self.root, target, (raw, ledger.digest(raw)), **self.pins)
        self.assertFalse(target.exists())

    def test_reject_ambiguous_or_indirect_manifest(self):
        path = self.root / "SHA256SUMS"
        before = path.read_text()
        for bad in (before * 2, before.rstrip(), before.replace("./ce.tar", "../ce.tar"), "a" * 20000):
            path.write_text(bad)
            self.reject()
        path.rename(self.root / "original")
        (self.root / "original").write_text(before)
        path.symlink_to("original")
        self.reject()

    def test_unlisted_sql_or_archive_is_rejected(self):
        for name in ("direct/extra.sql", "patch.tar", "ce/branches-555"):
            path = self.root / name
            path.touch()
            self.reject()
            path.unlink()

    def test_linked_file_or_directory_is_not_an_independent_copy(self):
        path = self.root / "direct/forge.sql"
        original = self.root / "original"
        path.rename(original)
        path.symlink_to(original)
        self.reject()
        path.unlink()
        os.link(original, path)
        self.reject()
        original.unlink()
        self.assertTrue(self.verify()["inputs_match"])
        (self.root / "ce").rename(self.root / "elsewhere")
        (self.root / "ce").symlink_to("elsewhere")
        self.reject()

    def test_no_fifo_as_dump(self):
        path = self.root / "direct/ce.sql"
        path.unlink()
        os.mkfifo(path)
        self.reject()

    def test_reject_incomplete_or_resumed_capture(self):
        self.raw["error"] = "cleanup"
        self.reject()
        self.raw["error"] = ""
        self.exchange["resume"] = {}
        self.reject()
        del self.exchange["resume"]
        self.raw["rounds"]["B"] = {}
        self.reject()

    def test_each_external_pin_must_match(self):
        for name, value in self.pins.items():
            with self.subTest(name=name):
                self.pins[name] = "a" * len(value) if value[0] != "a" else "b" * len(value)
                self.reject()
                self.pins[name] = value

    def test_cli_never_discloses_input_or_path_on_wrong_receipt(self):
        path = self.root / "private-input"
        data = ledger.encode(self.raw)
        path.write_bytes(data)
        argv = ["--checkpoint", self.root.as_posix(), "--e8", str(path), ledger.digest(data)]
        for name, value in self.pins.items():
            argv.extend(["--" + name, value])
        for rc in (0, 2):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                self.assertEqual(copies.main(argv), rc)
            output = buffer.getvalue()
            self.assertNotIn("private-", output)
            self.assertNotIn("canary", output)
            self.assertNotIn(str(self.root), output)
            if rc:
                self.assertEqual(ledger.decode(output), dict(invalid=True, release=False))
            path.write_bytes(data + b" ")


if __name__ == "__main__":
    unittest.main()
