"""W03 branch policy transitions on the private T05 loopback fixture."""

import http.client
import subprocess
from typing import NamedTuple
from urllib.parse import quote

import ce_sources
import clients_git as t05
import ledger

git = t05.git_ops
ONE = "refs/heads/release/one"
TWO = "refs/heads/release/two"
NEAR = "refs/heads/releases/control"
PATTERN = "release/*"
RULES = "/protected_branches"
RULE = RULES + "/" + quote(PATTERN, safe="")
CHECK = "spec/lib/gitlab/checks/branch_check_spec.rb"
PROTECTION = "spec/requests/api/protected_branches_spec.rb"
BRANCH = "spec/requests/api/branches_spec.rb"
MEMBER = "spec/requests/api/members_spec.rb"


class Case(NamedTuple):
    actor: str
    ref: str
    new: str
    result: str
    force_allowed: bool
    source: str
    line: int


CASES = {
    "seed": Case("owner", "", "", "create_rule", False, PROTECTION, 307),
    "fast_forward": Case("developer", ONE, "topic", "forward", False, BRANCH, 478),
    "deny_force": Case("developer", ONE, "main", "reject", False, CHECK, 152),
    "create_control": Case("developer", NEAR, "main", "create", False, PROTECTION, 307),
    "delete_control": Case("developer", NEAR, "", "delete", False, PROTECTION, 307),
    "deny_delete": Case("owner", TWO, "", "reject", False, CHECK, 339),
    "allow_force": Case("developer", ONE, "main", "forced", True, CHECK, 137),
    "restart": Case("owner", "", "", "read", True, PROTECTION, 86),
    "force_sibling": Case("developer", TWO, "main", "forced", True, CHECK, 137),
    "restore": Case("developer", TWO, "topic", "forward", False, PROTECTION, 422),
    "relock": Case("developer", TWO, "main", "reject", False, CHECK, 152),
    "demote": Case("reporter", ONE, "topic", "forbidden", False, MEMBER, 1307),
    "revoke": Case("revoked", ONE, "topic", "hidden", False, MEMBER, 722),
    "restart_revoked": Case("revoked", ONE, "topic", "hidden", False, MEMBER, 722),
}
BATCHES = (
    (
        "seed",
        "fast_forward",
        "deny_force",
        "create_control",
        "delete_control",
        "deny_delete",
        "allow_force",
    ),
    ("restart", "force_sibling", "restore", "relock", "demote", "revoke"),
    ("restart_revoked",),
)
FLAGS = {"forward": b" ", "forced": b"+", "create": b"*", "delete": b"-"}


def catalog(checkout):
    sources, cases = {}, {}
    for key, case in CASES.items():
        if case.source not in sources:
            sources[case.source] = subprocess.check_output(
                [*ce_sources.git(checkout), "show", ledger.CE + ":" + case.source]
            )
        content = sources[case.source]
        if (
            not content.splitlines()[case.line - 1]
            .strip()
            .startswith((b"it ", b"it_behaves_like "))
        ):
            raise ValueError("unavailable protected branch example")
        cases[key] = dict(
            selector=f"{case.source}#L{case.line}",
            source_sha256=ledger.digest(content),
            actor=case.actor,
            ref=case.ref,
            new=case.new,
            result=case.result,
            allow_force_push=case.force_allowed,
        )
    return cases


def profile():
    return [
        dict(
            case_id="w03." + key,
            role=case.actor,
            data_state="private-wildcard",
            config="git-http-ssh",
            domain="W03",
            driver="git",
            client="git",
            legs=list(ledger.LEGS),
            steps=[
                dict(id="policy", kind="read" if case.result == "read" else "write"),
                dict(id="clone", kind="readback"),
            ],
        )
        for key, case in CASES.items()
    ]


def refs(ids, through):
    """Derive expected refs from the schedule, independently of observed push results."""
    expected = {
        "refs/heads/main": ids["main"],
        "refs/heads/topic": ids["topic"],
        "refs/tags/v1.0": ids["main"],
        ONE: ids["main"],
        TWO: ids["topic"],
    }
    for key, case in CASES.items():
        if case.result == "delete":
            del expected[case.ref]
        elif case.result in FLAGS:
            expected[case.ref] = ids[case.new]
        if key == through:
            return expected
    raise ValueError("unknown protected branch observation")


def push_args(key, ids):
    case = CASES[key]
    if not case.ref:
        raise ValueError("read-only case")
    lease = (
        ["--force-with-lease=" + case.ref + ":" + ids["topic"]]
        if case.new == "main" and case.ref != NEAR
        else []
    )
    return [*lease, (ids[case.new] if case.new else "") + ":" + case.ref]


def accepts(key, result, discovery):
    case = CASES[key]
    if case.result in ("forbidden", "hidden"):
        expected = 403 if case.result == "forbidden" else 404
        marker = b"error: 403" if expected == 403 else b"not found"
        return result.returncode > 0 and discovery == expected and marker in result.stderr.lower()
    changes = [line.split(b"\t") for line in result.stdout.splitlines() if b"\t" in line]
    if len(changes) != 1 or len(changes[0]) != 3:
        return False
    flag, target, detail = changes[0]
    if target.partition(b":")[2] != case.ref.encode():
        return False
    if case.result == "reject":
        return (
            result.returncode > 0
            and flag == b"!"
            and detail == b"[remote rejected] (pre-receive hook declined)"
        )
    return result.returncode == 0 and flag == FLAGS[case.result]


def valid_rule(data, force):
    def levels(kind, expected):
        rows = data.get(kind + "_access_levels")
        return (
            isinstance(rows, list)
            and len(rows) == 1
            and isinstance(rows[0], dict)
            and rows[0].get("access_level") == expected
        )

    return (
        isinstance(data, dict)
        and data.get("name") == PATTERN
        and data.get("allow_force_push") is force
        and levels("push", 30)
        and levels("merge", 40)
    )


def inspect_clone(clone, env, ids):
    def read(*args):
        return git._local(clone, env, *args)

    main, topic = ids["main"], ids["topic"]
    t05.check(
        read("rev-parse", "HEAD").strip() == main.encode()
        and read("symbolic-ref", "HEAD").strip() == b"refs/heads/main",
        "clone_head",
    )
    t05.check(
        sorted(read("rev-list", "--all", "--parents").decode().splitlines())
        == sorted([main, topic + " " + main]),
        "clone_history",
    )
    read("fsck", "--strict", "--no-dangling")
    for oid, raw in ((main, git.MAIN), (topic, git.TOPIC)):
        t05.check(
            read("ls-tree", oid, "--", git.GUIDE).startswith(b"100644 blob ")
            and read("cat-file", "blob", oid + ":" + git.GUIDE) == raw,
            "clone_guide",
        )
    result = {}
    for line in (
        read(
            "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin", "refs/tags"
        )
        .decode()
        .splitlines()
    ):
        name, oid = line.split()
        if name != "refs/remotes/origin/HEAD":
            result[name.replace("refs/remotes/origin/", "refs/heads/", 1)] = oid
    return result


def observe(actual, ids, key, fault):
    if fault == "moved-ref" and key == "deny_force":
        actual = actual | {ONE: ids["main"]}
    return ledger.digest(ledger.encode(actual))


def discovery_status(port, credentials):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    auth = git._auth(t05.READER, credentials["reporter"])["GIT_CONFIG_VALUE_0"]
    try:
        conn.request(
            "GET",
            f"/{t05.OWNER}/probe-http.git/info/refs?service=git-receive-pack",
            headers={"Authorization": auth.removeprefix("Authorization: ")},
        )
        return conn.getresponse().status
    finally:
        conn.close()


def exercise(row, directory, proc, ports, host_key, tokens, fixture, fault):
    pid, main, topic, uid = fixture
    ids = dict(main=main, topic=topic)
    key = row["stage"]
    case = CASES[key]
    row.update(case_id="w03." + key, actor=case.actor, differences=[], force=case.force_allowed)
    remote = t05.discover(proc, ports, tokens["owner"], "http", pid)
    ssh = f"ssh://git@127.0.0.1:{ports[1]}/{t05.OWNER}/probe-http.git"
    root = f"/projects/{pid}"
    src = directory / "source"
    env = git._environment(directory)

    def alive():
        if proc.poll() is not None:
            raise RuntimeError("lost application")

    def api(label, path, method="GET", body=None, expected=200, role="owner"):
        alive()
        code, _, data = t05.client.request(
            f"http://127.0.0.1:{ports[0]}", tokens[role], method, path, body, timeout=12
        )
        row["api"].append(dict(step=label, method=method, status=code))
        t05.check(code == expected, "api_" + label)
        return data

    def invoke(phase, cwd, settings, *args):
        alive()
        result = git._git(cwd, settings, *args)
        row["calls"].append(dict(phase=phase, exit=result.returncode))
        if phase != "push":
            t05.check(result.returncode == 0, "git_" + phase)
        return result

    project = api("project", root)
    t05.check(project.get("ssh_url_to_repo") == ssh, "ssh_endpoint")
    actor = api("identity", "/user", role="reporter")
    t05.check(
        actor.get("username") == t05.READER
        and type(uid) is int
        and uid > 0
        and actor.get("id") == uid
        and not actor.get("is_admin"),
        "identity",
    )
    member = f"{root}/members/{uid}"
    if key == "seed":
        initial = t05.environment(directory, "ssh", "owner", tokens, initial=True)
        check = invoke("empty", directory, initial, "ls-remote", "--refs", ssh)
        t05.check(check.stdout == b"", "nonempty_project")
        owner = t05.environment(directory, "http", "owner", tokens)
        invoke(
            "seed",
            src,
            owner,
            "push",
            "--atomic",
            remote,
            "main",
            "topic",
            "refs/tags/v1.0",
            "main:" + ONE,
            "topic:" + TWO,
        )
        created = api(
            "protect",
            root + RULES,
            "POST",
            dict(name=PATTERN, push_access_level=30, merge_access_level=40, allow_force_push=False),
            201,
        )
        t05.check(valid_rule(created, False), "create_rule")
    t05.pinned_host(directory, host_key)
    reader = t05.environment(directory, "ssh", "owner", tokens)
    if key in ("seed", "demote"):
        level = 30 if key == "seed" else 20
        edited = api("change_role", member, "PUT", dict(access_level=level))
        t05.check(edited.get("access_level") == level and edited.get("id") == uid, "membership")
    if key == "revoke":
        api("remove", member, "DELETE", expected=204)
    if key in ("allow_force", "restore"):
        changed = api(
            "change_rule", root + RULE, "PATCH", dict(allow_force_push=case.force_allowed)
        )
        t05.check(valid_rule(changed, case.force_allowed), "edit_rule")
    t05.check(valid_rule(api("rule", root + RULE), case.force_allowed), "policy")
    if case.actor == "revoked":
        api("absent", member, expected=404)
        api("hidden", root, role="reporter", expected=404)
    else:
        membership = api("member", member)
        t05.check(
            membership.get("access_level") == (20 if case.actor == "reporter" else 30)
            and membership.get("id") == uid,
            "member_readback",
        )
    if case.ref:
        role = "owner" if case.actor == "owner" else "reporter"
        writer = t05.environment(directory, "http", role, tokens)
        flags = push_args(key, ids)
        pushed = invoke("push", src, writer, "push", "--porcelain", *flags[:-1], remote, flags[-1])
        if case.result in ("forbidden", "hidden"):
            alive()
            row["discovery"] = discovery_status(ports[0], tokens)
        if not accepts(key, pushed, row.get("discovery")):
            row["differences"].append("push_result")

    advertised = invoke("refs", directory, reader, "ls-remote", "--refs", ssh)
    expected = refs(ids, key)
    if sorted(advertised.stdout.splitlines()) != sorted(
        f"{v}\t{k}".encode() for k, v in expected.items()
    ):
        row["differences"].append("advertised_refs")
    clone = directory / ("clone-" + key)
    invoke("clone", directory, reader, "clone", "--no-checkout", ssh, str(clone))
    t05.check_origin(clone, env, ssh)
    try:
        actual = inspect_clone(clone, env, ids)
    except RuntimeError as error:
        raise t05.Difference("clone_integrity") from error
    row["clone_sha256"] = observe(actual, ids, key, fault)
    row["expected_sha256"] = ledger.digest(ledger.encode(expected))
    if actual != expected:
        row["differences"].append("clone_refs")
    for ref in (ONE, TWO, NEAR):
        branch = ref.removeprefix("refs/heads/")
        path = root + "/repository/branches/" + quote(branch, safe="")
        actor_role = "owner" if case.actor in ("owner", "revoked") else "reporter"
        item = api(branch, path, role=actor_role, expected=200 if ref in expected else 404)
        if ref in expected and not (
            item.get("name") == branch
            and item.get("commit", {}).get("id") == expected[ref]
            and item.get("protected") is (ref != NEAR)
            and item.get("can_push") is (case.actor != "reporter")
        ):
            row["differences"].append("branch_" + branch)
    t05.check(not row["differences"], "ref_transition")
    if row["clone_sha256"] != row["expected_sha256"]:
        row["differences"].append("clone_refs")
    row["git"] = "difference" if row["differences"] else "local_match"


def requests(key):
    yield "project", "GET", 200
    yield "identity", "GET", 200
    if key == "seed":
        yield "protect", "POST", 201
    if key in ("seed", "demote"):
        yield "change_role", "PUT", 200
    if key == "revoke":
        yield "remove", "DELETE", 204
    if key in ("allow_force", "restore"):
        yield "change_rule", "PATCH", 200
    yield "rule", "GET", 200
    if CASES[key].actor == "revoked":
        yield "absent", "GET", 404
        yield "hidden", "GET", 404
    else:
        yield "member", "GET", 200
    yield "release/one", "GET", 200
    yield "release/two", "GET", 200
    yield "releases/control", "GET", 200 if key == "create_control" else 404


def blocked_cases(rows):
    observed = {row["stage"] for row in rows if row["git"] in ("local_match", "difference")}
    return ["w03." + key for key in CASES if key not in observed]


def complete(rows, ids):
    for name in ("main", "topic"):
        ledger.hexadecimal(ids[name], 40)
    if ids["main"] == ids["topic"]:
        raise ValueError("missing fast-forward history")
    if [r["stage"] for r in rows] != list(CASES):
        raise ValueError("incomplete protected branch timeline")
    for row in rows:
        stage = row["stage"]
        case = CASES[stage]
        phases = ["empty", "seed"] if stage == "seed" else ["push"] if case.ref else []
        expected = ledger.digest(ledger.encode(refs(ids, stage)))
        ledger.hexadecimal(row["clone_sha256"])
        different = expected != row["clone_sha256"]
        if (
            [call["phase"] for call in row["calls"]] != [*phases, "refs", "clone"]
            or [(r["step"], r["method"], r["status"]) for r in row["api"]] != list(requests(stage))
            or row["git"] != ("difference" if different else "local_match")
            or row["differences"] != (["clone_refs"] if different else [])
            or row["expected_sha256"] != expected
            or row["force"] is not case.force_allowed
            or row.get("discovery") != {"forbidden": 403, "hidden": 404}.get(case.result)
            or row["actor"] != case.actor
            or row["case_id"] != "w03." + stage
        ):
            raise ValueError("missing protected branch observation")
        for call in row["calls"]:
            denied = call["phase"] == "push" and case.result in ("reject", "hidden", "forbidden")
            if type(call["exit"]) is not int or (
                call["exit"] <= 0 if denied else call["exit"] != 0
            ):
                raise ValueError("unexpected client exit")
    return "difference" if any(r["differences"] for r in rows) else "local_match"
