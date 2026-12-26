"""Required CE 19.6.2 REST v4 fields for this synthetic workload.

These are projections for the pinned CE revision 1d622aeef067af01274e9569ac3760c8c15c7e1d.
See tests/compat/{user_directory,paired_fixture,mr_reviewers}.py, tools/e8/revoke.sh
and examples/e8/probe/{access,git,public,review}.rs for the reference scenarios.
tests/compat/run.py validates full upstream schemas from a separate CE checkout.

Object keys below are required, additional keys are allowed. A one-element list
describes every item. Tuples allow multiple JSON types, including explicit null.
Only static contract paths and types may be emitted in diagnostics.
"""

from itertools import islice


TEXT_OR_NULL = (str, type(None))
USER = {"id": int, "username": str, "name": str, "state": str, "web_url": str}
DIRECTORY = USER | {"public_email": TEXT_OR_NULL, "avatar_url": TEXT_OR_NULL, "locked": bool}
MEMBER = USER | {"access_level": int, "expires_at": TEXT_OR_NULL}
TOKEN = {
    "id": int, "user_id": int, "name": str, "active": bool, "revoked": bool,
    "scopes": [str], "created_at": str, "last_used_at": TEXT_OR_NULL, "expires_at": TEXT_OR_NULL,
}
GROUP = {
    "id": int, "name": str, "path": str, "full_path": str, "visibility": str,
    "description": TEXT_OR_NULL, "parent_id": (int, type(None)), "web_url": str,
}
PROJECT = {
    "id": int, "name": str, "path": str, "path_with_namespace": str, "visibility": str,
    "description": TEXT_OR_NULL, "default_branch": TEXT_OR_NULL, "web_url": str,
    "builds_access_level": str, "jobs_enabled": bool,
    "namespace": {"id": int, "path": str, "full_path": str, "kind": str},
}
LABEL = {"id": int, "name": str, "color": str, "description": TEXT_OR_NULL}
ITEM = {
    "id": int, "iid": int, "project_id": int, "title": str, "description": TEXT_OR_NULL,
    "state": str, "author": USER, "labels": [str], "created_at": str, "updated_at": str,
    "assignees": [USER], "web_url": str,
}
ISSUE = ITEM | {"confidential": bool, "closed_at": TEXT_OR_NULL}
MR = ITEM | {"source_branch": str, "target_branch": str, "reviewers": [USER]}
NOTE = {
    "id": int, "body": str, "author": USER, "system": bool, "created_at": str,
    "noteable_id": int, "noteable_iid": int, "noteable_type": str,
}
COMMIT = {"id": str, "short_id": str, "title": str, "message": str, "parent_ids": [str]}
BRANCH = {"name": str, "commit": COMMIT, "default": bool, "protected": bool, "can_push": bool}
TAG = {"name": str, "commit": COMMIT, "target": str, "message": TEXT_OR_NULL, "protected": bool}
FILE = {
    "file_name": str, "file_path": str, "commit_id": str, "blob_id": str,
    "encoding": str, "content": str, "size": int, "ref": str,
}
COMPARE = {
    "commits": [COMMIT], "compare_timeout": bool, "compare_same_ref": bool,
    "diffs": [{"old_path": str, "new_path": str, "diff": str, "new_file": bool, "deleted_file": bool}],
}

RESPONSES = {
    "auth.owner": USER, "auth.reader": USER,
    "auth.owner.self": TOKEN, "auth.reader.self": TOKEN, "auth.temporary": TOKEN,
    "auth.revoked.read": TOKEN,
    "users.owner": [DIRECTORY], "users.reader": [DIRECTORY], "users.missing": [DIRECTORY],
    "groups.create": GROUP, "groups.read": GROUP, "groups.members": [MEMBER],
    "projects.create": PROJECT, "projects.read": PROJECT,
    "projects.allowed": PROJECT, "projects.repeat": PROJECT,
    "projects.grant": MEMBER | {"created_by": DIRECTORY}, "projects.members": [MEMBER],
    "labels.create": LABEL, "labels.read": LABEL, "issues.next": ISSUE,
    "git.api.main": BRANCH, "git.api.topic": BRANCH, "git.api.tag": TAG,
    "git.api.file": FILE, "git.api.compare": COMPARE,
    "git.ssh.register": {"id": int, "title": str, "key": str},
}
for resource, shape in (("issues", ISSUE), ("mr", MR)):
    for action in ("create", "read", "repeat", "close", "reopen"):
        RESPONSES[f"{resource}.{action}"] = shape
    RESPONSES[f"{resource}.note.add"] = NOTE
    RESPONSES[f"{resource}.note.list"] = [NOTE]
    RESPONSES[f"{resource}.note.inherited"] = [NOTE]
for page in range(1, 5):
    RESPONSES[f"issues.page.{page}"] = [ISSUE]

NO_CONTENT = {"auth.revoke", "git.ssh.revoke"}
DENIALS = {
    "auth.guest", "auth.invalid", "auth.revoked.denied", "groups.outsider",
    "projects.outsider", "projects.anonymous", "projects.denied", "issues.outsider",
    "issues.anonymous", "issues.invalid", "issues.missing", "mr.anonymous",
}

TYPES = {int: "integer", str: "string", bool: "boolean", type(None): "null"}


def _errors(shape, value, path):
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            yield f"{path} expected object"
            return
        for key, child in shape.items():
            field = f"{path}.{key}"
            if key not in value:
                yield f"{field} missing"
            else:
                yield from _errors(child, value[key], field)
    elif isinstance(shape, list):
        if not isinstance(value, list):
            yield f"{path} expected array"
            return
        for i, row in enumerate(value):
            yield from _errors(shape[0], row, f"{path}[{i}]")
    else:
        allowed = shape if isinstance(shape, tuple) else (shape,)
        if type(value) not in allowed:  # JSON booleans must not count as integers.
            yield f"{path} expected " + " or ".join(TYPES[t] for t in allowed)


def _message(value, depth=0):
    """CE returns strings or structured validation messages keyed by request field."""
    if isinstance(value, str):
        return bool(value.strip())
    if not value or depth >= 3:
        return False
    if isinstance(value, dict):
        return all(_message(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return all(_message(v, depth + 1) for v in value)
    return False


def validate(name, status, value) -> list[str]:
    """Check decoded JSON before normalization. The client checks expected HTTP statuses."""
    if name not in RESPONSES and name not in NO_CONTENT and name not in DENIALS:
        return ["unregistered REST case"]
    if 400 <= status < 600:
        if isinstance(value, dict) and any(_message(value.get(k)) for k in ("message", "error")):
            return []
        return ["$ expected error object with message or error"]
    if name in NO_CONTENT:
        return [] if status == 204 and value is None else ["$ expected empty 204 response"]
    if name in DENIALS:
        return ["$ expected HTTP error"]
    if status not in (200, 201):
        return ["$ unexpected response status"]
    return list(islice(_errors(RESPONSES[name], value, "$"), 16))
