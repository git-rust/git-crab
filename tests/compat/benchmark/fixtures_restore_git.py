"""F04. Checkpoint Git reads, attempted writes and independent content witnesses."""
from pathlib import Path
import tempfile

import fixtures
import fixtures_push as push
import git_ops
import ledger

FILE = "f04-checkpoint.bin"
ROLES = ("reporter", "developer")


def branch(phase, role):
    return "f04-" + role + "-" + phase.replace("_", "-")


def payload(graph, phase, role):
    return fixtures.binary(graph["groups"]["root"]["path"], FILE, branch(phase, role), 1024)


def expected(graph, phases):
    baseline = graph["git"]["files"][fixtures.RECREATED]["sha256"]
    histories = {}
    rows = {}
    for phase, row in phases.items():
        writes = histories.setdefault(row["marker"], {})
        before = dict(status="fetched", baseline=baseline, writes=writes.copy())
        reads, pushes = {}, {}
        for role in ROLES:
            active = row[role]["branch"] == 200
            reads[role] = before if active else dict(status="hidden")
            if row[role]["can_push"] is True:
                pushes[role] = "created"
                writes[phase] = ledger.digest(payload(graph, phase, role))
            else:
                pushes[role] = "forbidden" if active else "hidden"
        rows[phase] = dict(before=before, reads=reads, pushes=pushes, after=dict(before, writes=writes.copy()))
    return rows


def private_heads(original, marker, history):
    tips = original | {marker: original["main"]}
    tips.update({branch(phase, "developer"): tip for phase, tip in history.items()})
    return tips


def verify_heads(session, marker, history):
    tips = private_heads(session.original, marker, history)
    ledger.require(session.heads("private") == tips and session.heads("personal") == session.original,
                   "changed private or fork heads")


def fetch(session, graph, role, marker, history):
    url = session.urls["private"]
    refs = ["refs/heads/" + marker, *("refs/heads/" + branch(p, "developer") for p in history)]
    result = session.remote(role, "fetch", "--no-tags", "--no-write-fetch-head", url, *(r+":"+r for r in refs))

    def local(*args):
        return git_ops._local(session.root, session.env, *args)

    if result.returncode:
        ledger.require(role != "owner" and push.classify(result, url, "") == "hidden", "unexpected fetch error")
        ledger.require(not local("cat-file", "--batch-all-objects", "--batch-check=%(objectname)"),
                       "hidden fetch transferred objects")
        return dict(status="hidden")

    main = session.original["main"].encode()
    ledger.require(local("rev-parse", refs[0]).strip() == main, "wrong marker tip")
    baseline = ledger.digest(local("cat-file", "blob", refs[0]+":"+fixtures.RECREATED))
    ledger.require(baseline == graph["git"]["files"][fixtures.RECREATED]["sha256"], "wrong marker bytes")
    writes = {}
    for ref, (phase, tip) in zip(refs[1:], history.items(), strict=True):
        ledger.require(local("rev-parse", ref).strip() == tip.encode()
                       and local("rev-list", "--parents", "-1", ref).split() == [tip.encode(), main],
                       "wrong checkpoint history")
        data = local("cat-file", "blob", ref+":"+FILE)
        ledger.require(data == payload(graph, phase, "developer"), "wrong checkpoint bytes")
        writes[phase] = ledger.digest(data)
    return dict(status="fetched", baseline=baseline, writes=writes)


def attempt(session, graph, phase, role):
    def local(*args):
        return git_ops._local(session.root, session.env, *args).decode("ascii").strip()

    main = session.original["main"]
    name = branch(phase, role)
    local("read-tree", main)
    (session.root/FILE).write_bytes(payload(graph, phase, role))
    local("add", "--", FILE)
    tip = local("commit-tree", local("write-tree"), "-p", main, "-m", f"F04 {name} [skip ci]")
    ledger.require(fixtures.git_oid(tip) and tip not in session.original.values(), "invalid new Git commit")
    refspec = tip + ":refs/heads/" + name
    url = session.urls["private"]
    return push.classify(session.remote(role, "push", "--porcelain", url, refspec), url, refspec), tip


def probe(tenant, phase, marker, history):
    def fresh_read(role):
        with tempfile.TemporaryDirectory(prefix="f04-read-") as raw:
            return fetch(push.Session(tenant, Path(raw)), tenant.graph, role, marker, history)

    # Even a revoked user can retain a local copy. Always attempt the write
    # from a known complete parent, independently of the role's fresh fetch.
    with tempfile.TemporaryDirectory(prefix="f04-write-") as raw:
        session = push.Session(tenant, Path(raw))
        verify_heads(session, marker, history)
        before = fetch(session, tenant.graph, "owner", marker, history)
        reads = {role: fresh_read(role) for role in ROLES}
        pushes = {}
        for role in ROLES:
            pushes[role], tip = attempt(session, tenant.graph, phase, role)
            if pushes[role] == "created":
                ledger.require(role == "developer" and tip not in history.values(), "unexpected checkpoint push")
                history[phase] = tip
            verify_heads(session, marker, history)
    return dict(before=before, reads=reads, pushes=pushes, after=fresh_read("owner"))
