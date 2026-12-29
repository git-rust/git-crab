"""Read private Git paths with each inherited role across both route changes."""
import re
import tempfile
from pathlib import Path

import ledger
import rename_data as data
import rest_client
import rest_local as local

STAGES = {"before": 0, "moved": 1, "initial.verify": 2, "restart.verify": 2}
ROLES = ("reporter", "maintainer", "outsider")
CONTROL = "restart.verify.git_access.0.reporter"


def schedule(stage):
    index = STAGES[stage]
    for i, path in enumerate(data.PATHS[:index+1]):
        for role in ROLES:
            allowed = role == ("reporter" if index == 0 else "maintainer")
            yield f"git_access.{i}.{role}", path, role, allowed


def read(client, path, role):
    ledger.require(path in data.PATHS and role in ROLES, "unknown Git read")
    port = rest_client.endpoint(client.origin)
    ledger.require(client.base == f"http://127.0.0.1:{port}", "wrong Git origin")
    suffix = "/" + path + ".git"
    response = client.request("GET", suffix+"/info/refs?service=git-upload-pack", actor=role, git=True)
    git = local.git_ops
    with tempfile.TemporaryDirectory(dir=client.root) as scratch:
        root = Path(scratch)
        env = git._environment(root) | git._auth(local.NAMES[role], client.tokens[role])
        ledger.require(rest_client.endpoint(client.origin) == port, "Git endpoint changed")
        result = git._git(root, env, "ls-remote", "--exit-code", "--refs", client.base+suffix, "refs/heads/main")
        ledger.require(rest_client.endpoint(client.origin) == port, "Git endpoint changed")
    return response, result


def observe(journey, fault=False):
    ledger.hexadecimal(journey.head, 40)
    head = journey.head.encode("ascii")
    for label, path, role, allowed in schedule(journey.prefix):
        actor = "maintainer" if fault and journey.prefix + "." + label == CONTROL else role
        reply, result = read(journey.client, path, actor)
        journey.record(label, "W03", reply["status"], expected=200 if allowed else 404, actor=role)
        journey.rows[-1].update(repository=path, actual_role=actor, git_exit=result.returncode)
        journey.check(actor=role == actor, direct=reply["location"] is None)
        advertisement = (reply["type"] == "application/x-git-upload-pack-advertisement"
                         and re.search(head + rb" refs/heads/main(?:\x00|\n|$)", reply["raw"]) is not None)
        listed = result.returncode == 0 and result.stdout == head + b"\trefs/heads/main\n"
        if actor != role:
            ledger.require(advertisement and listed, "control actor did not read the expected main tip")
        if allowed:
            journey.check(advertisement=advertisement, ls_remote=listed)
        else:
            journey.check(no_refs=b"refs/" not in reply["raw"] and head not in reply["raw"],
                          denied=result.returncode == 128 and not result.stdout
                          and (b"not found" in result.stderr or b"error: 404" in result.stderr))


def check(rows, fault):
    probes = [row for row in rows if ".git_access." in row["selector"]]
    expected = [(stage + "." + label, path, role, allowed)
                for stage in STAGES for label, path, role, allowed in schedule(stage)]
    ledger.require(len(probes) == len(expected), "incomplete Git access schedule")
    for row, (selector, path, role, allowed) in zip(probes, expected, strict=True):
        changed = fault and selector == CONTROL
        actor = "maintainer" if changed else role
        ledger.require(row["selector"] == selector and row["repository"] == path and row["role"] == role
                       and row["actual_role"] == actor and row["domain"] == "W03" and row["route"] is None
                       and type(row["git_exit"]) is int and row["expected_status"] == (200 if allowed else 404), "wrong Git access binding")
        if fault:
            ledger.require(row["status"] == (200 if allowed or changed else 404)
                           and row["git_exit"] == (0 if allowed or changed else 128)
                           and row["differences"] == (["status", "actor", "no_refs", "denied"] if changed else []),
                           "unconfirmed Git access control")
