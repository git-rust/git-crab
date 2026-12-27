#!/usr/bin/env python3
"""Compare sanitized decisions from a private, nested migration fixture."""
import argparse
import json
from pathlib import Path
import sys

ROLES = {
    "anonymous": ("anonymous", 0), "outsider": ("outsider", 0),
    "guest": ("direct_guest", 10), "reporter": ("inherited_reporter", 20),
    "developer": ("direct_developer", 30), "maintainer": ("direct_maintainer", 40),
    "owner": ("inherited_owner", 50), "blocked": ("blocked", 0),
}
READS = [
    ("rest", "project", 10), ("graphql", "project", 10),
    ("rest", "confidential_issue", 20), ("rest", "internal_note", 20),
    ("git_http", "repository", 20), ("lfs", "download", 20),
    ("package", "download", 20), ("artifact", "download", 20),
]
# Each mutation uses a unique destination. Re-read it with a different
# authorized account even when the writer received a denial.
WRITES = {"protected_branch", "protected_tag", "write", "scoped_write", "removed_write"}
PROBES = [
    ("developer", "git_http", "protected_branch", False),
    ("maintainer", "git_http", "protected_branch", True),
    ("developer", "rest", "protected_tag", False),
    ("maintainer", "rest", "protected_tag", True),
    ("developer", "rest", "scoped_read", True),
    ("developer", "rest", "scoped_write", False),
    ("developer", "rest", "revoked_token", False),
    ("developer", "rest", "write", True),
    ("developer", "rest", "removed_write", False),
    ("developer", "rest", "membership_replay", False),
    ("developer", "lfs", "old_url", False),
    ("developer", "web", "session", True),
    ("developer", "web", "old_session", False),
    ("maintainer", "ssh", "deploy_read", True),
    ("maintainer", "ssh", "write", False),
    ("maintainer", "ssh", "revoked_key", False),
    ("guest", "rest", "expired_grant", False),
    ("reporter", "rest", "transferred_project", False),
    ("maintainer", "rest", "transferred_project", True),
]
VISIBLE_FORM = {
    "rest": "object", "graphql": "object", "git_http": "refs", "ssh": "refs",
    "artifact": "bytes", "package": "bytes", "lfs": "bytes", "browser": "dom", "web": "html",
}
FORMATS = {*VISIBLE_FORM.values(), "empty", "masked", "denied", "login"}
FIELDS = {"phase", "actor", "role", "transport", "action", "expected", "actual",
          "status", "representation", "effect", "observer"}


def plan(local=False):
    """Use a fixed contract. Observed rows never define their own coverage."""
    cases = {(actor, transport, action): level >= minimum
             for actor, (_, level) in ROLES.items() for transport, action, minimum in READS}
    for actor, transport, action, allow in PROBES:
        cases[actor, transport, action] = allow
    if not local:
        # A cookie-based HTTP test alone cannot attest to rendered UI visibility.
        for actor, (_, level) in ROLES.items():
            cases[actor, "browser", "project"] = level >= 10
        cases["developer", "browser", "old_session"] = False
    return cases


def decision(allow):
    return "allow" if allow else "deny"


def expected(phase, case, allow):
    actor, transport, action = case
    return {"phase": phase, "actor": actor, "role": ROLES[actor][0],
            "action": action, "transport": transport, "expected": decision(allow)}


def checked_row(row, phase, case, allow):
    if set(row) != FIELDS or any(row[k] != v for k, v in expected(phase, case, allow).items()):
        return "invalid_contract"
    status, actual, form = row["status"], row["actual"], row["representation"]
    if (actual not in ("allow", "deny") or type(status) is not int or
            not isinstance(form, str) or form not in FORMATS):
        return "invalid_observation"
    if actual != decision(allow):
        return "extra_permission" if actual == "allow" else "lost_permission"
    actor, transport, action = case
    if action in WRITES:
        if row["observer"] not in ("reporter", "maintainer", "owner") or actor == row["observer"]:
            return "missing_independent_reader"
        if row["effect"] != ("persisted" if allow else "unchanged"):
            return "wrong_persisted_effect"
    elif row["observer"] is not None or row["effect"] != ("visible" if allow else "hidden"):
        return "wrong_visibility"
    if transport in ("git_http", "ssh"):
        valid = (status == 0 and form == "refs") if allow else (status in (1, 128) and form == "denied")
    elif action == "protected_tag":
        # A missing route or an authentication failure cannot establish tag protection.
        # The recorder checks the protection message before reporting a 400 denial.
        valid = ((status, form) == (201, "object") if allow
                 else status in (400, 403) and form == "denied")
    elif allow:
        valid = ((status == 200 and form == VISIBLE_FORM[transport]) or
                 (action in WRITES and (status, form) in ((201, "object"), (204, "empty"))))
    elif transport == "rest":
        # A 401 cannot prove a permission denial for an active credential.
        may_fail_authentication = actor in ("anonymous", "blocked") or action == "revoked_token"
        valid = form == "denied" and (status in (403, 404) or (status == 401 and may_fail_authentication))
    else:
        valid = ((status in (401, 403, 404) and form == "denied") or
                 (transport == "graphql" and status == 200 and form == "masked") or
                 (transport in ("web", "browser") and status in (200, 302, 303) and form == "login"))
    if not valid:
        return "inconclusive_response"
    return None


def compare(documents, local=False):
    phases = ("converted", "restored") if local else ("source", "converted", "restored")
    cases = plan(local)
    failures, statuses, shapes = [], [], []
    baseline = {}
    for phase in phases:
        doc = documents.get(phase)
        provider = "gitlab-foss-19.6.2" if phase == "source" else "gitcrab"
        if (not isinstance(doc, dict) or set(doc) != {"provider", "observations"}
                or doc["provider"] != provider or not isinstance(doc["observations"], list)):
            failures.append([phase, "missing_or_invalid_document"])
            continue
        seen = set()
        for row in doc["observations"]:
            if not isinstance(row, dict):
                failures.append([phase, "invalid_row"])
                continue
            case = tuple(row.get(field) for field in ("actor", "transport", "action"))
            if not all(isinstance(item, str) for item in case) or case not in cases:
                failures.append([phase, "unrecognized_case"])
                continue
            if case in seen:
                failures.append([phase, *case, "duplicate"])
                continue
            seen.add(case)
            issue = checked_row(row, phase, case, cases[case])
            if issue:
                failures.append([phase, *case, issue])
                continue
            if phase == phases[0]:
                baseline[case] = row
            elif case in baseline:
                for key, bucket in (("status", statuses), ("representation", shapes)):
                    if baseline[case][key] != row[key]:
                        bucket.append([phase, *case, baseline[case][key], row[key]])
        for missing in sorted(set(cases) - seen):
            failures.append([phase, *missing, "missing"])
    return {"phase_count": len(phases), "cases_per_phase": len(cases),
            "candidate_passed": not local and not failures, "local_only": local,
            "blockers": failures, "status_differences": statuses, "representation_differences": shapes}


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def read(path):
    if path.stat().st_size > 512 * 1024:
        raise ValueError("oversized document")
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", action="store_true", help="compare two local rehearsals without approving a candidate")
    parser.add_argument("--plan", action="store_true", help="print the expected observations")
    for phase in ("source", "converted", "restored"):
        parser.add_argument("--" + phase, type=Path)
    args = parser.parse_args()
    if args.plan:
        phases = ("converted", "restored") if args.local else ("source", "converted", "restored")
        print(json.dumps([expected(phase, case, allow) for phase in phases
                          for case, allow in plan(args.local).items()], indent=2))
        return 0
    if args.local and args.source:
        parser.error("--local does not take CE evidence")
    try:
        docs = {phase: read(path) for phase, path in vars(args).items() if isinstance(path, Path)}
        result = compare(docs, args.local)
    except (OSError, ValueError, TypeError, RecursionError):
        print("Invalid access evidence. No candidate approved.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["blockers"]))


if __name__ == "__main__":
    sys.exit(main())
