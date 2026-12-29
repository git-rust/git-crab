"""D04. Bind a normalized Rust seed to the corresponding Phase C object observations."""
import argparse
import base64
from collections import Counter
from pathlib import Path

import direct_c
import ledger

# direct_c registers its sibling DB Swap package.
import git_ops  # noqa: E402
import workload  # noqa: E402

OLD = "Confirmed before exchange"
NEW = "Confirmed after exchange"
# Minimum cardinality independently implied by db_swap/workload.py. Larger
# checkpoints may contain unrelated projects and need separate attribution.
MINIMUM = dict(projects=1, issues=2, merge_requests=1, git_head_files=1)


def required(obj, replay):
    names = ["fixture.ids"] if replay else []
    names += ["auth.owner.stable", "auth.reader.stable", "users.distinct",
              "groups.private", "groups.owner"]
    if obj == "project":
        names += ["projects.read", "projects.repeat", "projects.allowed", "projects.private",
                  "projects.anonymous", "projects.reporter", "projects.owner.inherited",
                  "projects.reporter.creator", "projects.denied", "projects.unchanged",
                  "projects.reader.id", "projects.ci.disabled", "projects.members"]
        if not replay:
            names += ["projects.create", "projects.id.stable", "projects.grant", "projects.grant.creator"]
    elif obj == "label":
        names += ["labels.read", "labels.saved"]
        if not replay:
            names += ["labels.create", "labels.id.stable"]
    elif obj == "git":
        names += ["git.http." + part for part in ("main", "topic", "tag", "reader_clone", "default_branch")]
        names += ["git.api." + part for part in ("main", "topic", "tag", "main_id", "topic_id",
                                                 "tag_id", "file", "file_bytes", "compare", "diff")]
        names += ["git.ssh.clone", "git.ssh.main", "git.ssh.topic", "git.ssh.push", "git.ssh.read_back",
                  "git.ssh.branch", "git.http.reader_push_denied", "git.http.verify_denied",
                  "git.http.denied_ref_absent"]
        if replay:
            names += ["git.ssh.preserved", "git.http.new_branch", "git.http.push_replay",
                      "git.http.fetch_replay", "git.http.replay"]
        else:
            names += ["git.http.push_main", "git.http.push_topic", "git.http.push_tag"]
    elif obj == "issues.second":
        names += ["issues.next", "issues.page.2", "issues.page.2.iid"]
        names += ["issues.sequence", "issues.page.3", "issues.page.3.iid"] if replay else ["issues.second.stable"]
    elif obj in ("issues", "mr"):
        names += [obj + "." + part for part in ("read", "inherited", "repeat", "persisted", "anonymous")]
        if not replay:
            names += [obj + "." + part for part in ("create", "id.stable", "iid.stable")]
        names += ["issues.label", "issues.page.1", "issues.page.1.iid"] if obj == "issues" else ["mr.branches"]
    elif obj in ("issues.note", "mr.note"):
        names += [obj + "." + part for part in ("add", "list", "visible")]
        if replay:
            names += [obj + "." + part for part in ("inherited", "preserved", "new")]
    else:
        raise ValueError("unexpected object")
    return names


OBJECTS = ("project", "label", "git", "issues", "issues.second", "issues.note", "mr", "mr.note")
# Notes on an unverified parent cannot be attributed to the inherited discussion.
DISCUSSIONS = {"issues.note": "issues", "mr.note": "mr"}


def masked(row, *fields):
    # The producer zeroes every numeric ID before persistence. A zero is
    # evidence of the original type only. Never compare two zeros as identities.
    return all(type(row.get(k)) is int and row[k] == 0 for k in fields)


def exactly_one(rows, text, parent):
    matches = [r for r in rows if r.get("body") == text]
    if not matches:
        return "missing"
    if len(matches) != 1:
        return "duplicate"
    note = matches[0]
    if (note.get("noteable_type") != parent or note.get("system") is not False
            or not masked(note, "id", "noteable_id", "noteable_iid")
            or not isinstance(note.get("author"), dict)
            or note["author"].get("username") != "<redacted>"):
        return "relation_mismatch"
    return None


def notes(body, obj, replay):
    parent = "Issue" if obj == "issues.note" else "MergeRequest"
    added = NEW if replay else OLD
    saved = body[obj+".list"]
    if replay:
        before = body[obj+".inherited"]
        problem = exactly_one(before, OLD, parent)
        if problem:
            return "old_before_" + problem
        if any(r.get("body") == NEW for r in before):
            return "new_present_before_write"
        problem = exactly_one(saved, OLD, parent)
        if problem:
            return "old_after_" + problem
    elif any(r.get("body") == NEW for r in saved):
        return "new_present_in_seed"
    problem = exactly_one([body[obj+".add"]], added, parent) or exactly_one(saved, added, parent)
    return "added_" + problem if problem else None


def issue(row, title, labels):
    return (masked(row, "id", "iid", "project_id") and row.get("title") == title
            and row.get("state") == "opened" and row.get("confidential") is False
            and row.get("labels") == labels)


def reporter(member):
    creator = member.get("created_by")
    return (masked(member, "id") and type(member.get("access_level")) is int
            and member["access_level"] == 20 and isinstance(creator, dict)
            and masked(creator, "id") and creator.get("username") == "<redacted>"
            and "email" not in creator and "is_admin" not in creator)


def problem(body, obj, replay):
    if obj.endswith(".note"):
        return notes(body, obj, replay)
    if obj == "git":
        item = body["git.api.file"]
        text = item.get("content")
        if not (item.get("file_path") == git_ops.GUIDE and item.get("ref") == "topic"
                and type(item.get("size")) is int and item["size"] == len(git_ops.TOPIC)
                and item.get("encoding") == "base64"
                and isinstance(text, str) and "".join(text.split()) == base64.b64encode(git_ops.TOPIC).decode()):
            return "guide_bytes"
        if any(body["git.api."+key].get("name") != ref
               for key, ref in (("main", "main"), ("topic", "topic"), ("tag", "v1.0"))):
            return "ref_name"
        return None
    if obj == "issues.second":
        page = body["issues.page.2"]
        if len(page) != 1 or not issue(page[0], "Check permissions", []):
            return "second_issue_not_retained"
        if not issue(body["issues.next"], "Retest permissions" if replay else "Check permissions", []):
            return "wrong_next_issue"
        if replay:
            third = body["issues.page.3"]
            if len(third) != 1 or not issue(third[0], "Retest permissions", []):
                return "new_issue_readback"
        return None
    if obj == "issues":
        page = body["issues.page.1"]
        if len(page) != 1 or not issue(page[0], "Verify guide", [workload.LABEL]):
            return "first_issue_not_retained"
    family = {"project": "projects", "label": "labels"}.get(obj, obj)
    actions = ["read"] if replay else ["create", "read"]
    if obj != "label":
        actions.append("repeat")
    if obj == "project":
        actions.append("allowed")
        members = body["projects.members"]
        if (len(members) != 2 or sum(map(reporter, members)) != 1
                or not any(masked(row, "id") and type(row.get("access_level")) is int
                           and row["access_level"] == 50 and "created_by" not in row for row in members)
                or (not replay and not reporter(body["projects.grant"]))):
            return "project_roles"
    for action in actions:
        row = body[family+"."+action]
        if obj == "project":
            if not (masked(row, "id") and row.get("path_with_namespace") == workload.FULL_PATH
                    and row.get("visibility") == "private" and row.get("description") == workload.DESCRIPTION
                    and row.get("jobs_enabled") is False and row.get("builds_access_level") == "disabled"):
                return "private_project_projection"
        elif obj == "label":
            if not (masked(row, "id") and row.get("name") == workload.LABEL and row.get("color") == "#336699"):
                return "label_projection"
        elif obj == "issues":
            if not issue(row, "Verify guide", [workload.LABEL]):
                return "issue_projection"
        elif not (masked(row, "id", "iid", "project_id") and row.get("title") == "Review guide"
                  and row.get("state") == "opened" and row.get("source_branch") == "topic"
                  and row.get("target_branch") == "main"):
            return "review_projection"
    return None


def assess(cases, obj, replay):
    names = required(obj, replay)
    absent = [key for key in names if direct_c.selector(key, cases.get(key)) != "observed"]
    if absent:
        return dict(state="incomplete", selectors=absent)
    reason = problem({key: cases[key].get("body") for key in names}, obj, replay)
    return dict(state="difference", reason=reason) if reason else dict(state="observed")


def extract(raw, receipt, candidate):
    base = direct_c.extract(raw, receipt, candidate)
    runs = ledger.decode(raw)["runs"]
    seed = runs.get("rust", {}).get("cases", {})
    receiver = runs.get("C", {})
    witness = receiver.get("witness")
    counts = {}
    if base["stages"]["copy"]:
        for name, needed in MINIMUM.items():
            n = witness[name]
            counts[name] = "below_seed" if n < needed else "extra" if n > needed else "expected"
    gate = next((name for name in ("seed_identity", "rust_seed_workload", "copy", "receiver_identity",
                                   "read_probe", "write_probe", "probe_pair", "rails_ready")
                 if not base["stages"][name]), None)
    if (gate not in ("seed_identity", "rust_seed_workload", "copy", "receiver_identity")
            and "below_seed" in counts.values()):
        gate = "copy_count_shortfall"
    result = {}
    for obj in OBJECTS:
        source = (assess(seed, obj, False) if base["stages"]["seed_identity"]
                  else dict(state="blocked", reason="seed_identity"))
        reason = gate if gate == "seed_identity" or source["state"] == "observed" else "invalid_seed_projection"
        if not reason and obj in DISCUSSIONS and result[DISCUSSIONS[obj]]["receiver"]["state"] != "observed":
            reason = "unverified_parent"
        replay = (dict(state="blocked", reason=reason) if reason
                  else assess(receiver.get("cases", {}), obj, True))
        result[obj] = dict(seed=source, receiver=replay)
    statuses = Counter(item["receiver"]["state"] for item in result.values())
    complete = (base["supported_evidence_complete"] and statuses["observed"] == len(OBJECTS)
                and set(counts.values()) == {"expected"})
    return dict(version=1, kind="phase_c_objects", source=base["gitcrab"], ce=base["ce"], receipt=receipt,
                binary_sha256=base["binary_sha256"], pinned_image=base["pinned_image"],
                explicit_targets=base["explicit_targets"],
                input_gate=base["first_failed_requirement"], receiver_gate=gate, copy_counts=counts,
                read_probe=base["read_probe"], write_probe=base["write_probe"],
                diagnostics=base["diagnostics"], replay_selectors=base["counts"],
                objects=result, object_states=statuses, supported_evidence_complete=complete,
                phase_c_verified=False, behavioral_passes=0, numeric_identity="masked",
                unproven=base["unproven"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        report = extract(ledger.read_file(args.results.parent, args.results.name), args.sha256, args.candidate)
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        parser.error("invalid or incompatible DB Swap evidence")
    print(ledger.encode(report).decode().rstrip())
    return int(not report["supported_evidence_complete"])


if __name__ == "__main__":
    raise SystemExit(main())
