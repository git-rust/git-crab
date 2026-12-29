"""R00. Compare cached and uncached LFS reads before and after removing the contributor."""

import http.client
from urllib.parse import urlsplit

import contributor as c
import contributor_local as local
import ledger
import timed_lfs

git = local.git
MEDIA = "application/vnd.git-lfs+json"
PHASES = ("merged", "reloaded", "after_restart", "after_revoked")
OID = ledger.digest(local.ARTIFACT)
OBJECT = dict(oid=OID, size=len(local.ARTIFACT))


def batch(port, who, tokens):
    remote = git._remote(f"http://127.0.0.1:{port}", c.PATH)
    body = ledger.encode(dict(operation="download", transfers=["basic"], objects=[OBJECT]))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        headers = {
            "Authorization": local.t05.smoke.auth(c.NAMES[who], tokens[who]),
            "Content-Type": MEDIA,
            "Accept": MEDIA,
        }
        conn.request("POST", urlsplit(remote).path + "/info/lfs/objects/batch", body=body, headers=headers)
        response = conn.getresponse()
        status = response.status
        c.check(response.getheader("Content-Type", "").split(";")[0] == MEDIA, "W03", "batch_type")
        raw = response.read(32769)
        c.check(len(raw) <= 32768, "W03", "batch_size")
        entry = ledger.decode(raw)
    finally:
        conn.close()
    validate_batch(remote, entry, status)
    return status


def validate_batch(remote, entry, status):
    if status == 200:
        link = dict(href=remote + "/info/lfs/objects/" + OID)
        expected = dict(OBJECT, actions=dict(download=link))
        c.check(
            isinstance(entry, dict) and ledger.encode(entry.get("objects")) == ledger.encode([expected]),
            "W03",
            "batch_identity",
        )
    else:
        c.check(
            status == 404
            and isinstance(entry, dict)
            and entry.keys() == {"message"}
            and isinstance(entry["message"], str)
            and entry["message"].lower() == "not found",
            "W03",
            "batch_hidden",
        )


def verify_fetch(result, remote, hidden):
    if hidden:
        c.check(
            result.returncode == 2
            and b"batch response: Not found" in result.stderr
            and (remote + "/info/lfs").encode() in result.stderr,
            "W03",
            "missing_batch_denial",
        )
    else:
        c.check(result.returncode == 0, "W03", "cold_lfs_fetch")


def receipt(phase, tip, role):
    hidden = role == c.DEV and phase in PHASES[2:]
    return dict(
        phase=phase,
        tip=tip,
        role=role,
        oid=OID,
        size=OBJECT["size"],
        batch=404 if hidden else 200,
        exit=2 if hidden else 0,
        cold_objects=int(not hidden),
        cache_control=0 if role == c.DEV else None,
    )


def inspect(phase, journey, origin, tokens, proc, root):
    report = journey.result["member_reads"]
    remote = git._remote(origin, c.PATH)
    repo = root / "contributor"
    env = git._environment(root) | {"GIT_ALLOW_PROTOCOL": "http"}
    local.t05.check_origin(repo, env, remote)
    tip = git._local(repo, env, "rev-parse", "HEAD").decode().strip()
    c.check(
        tip == journey.topic and git._local(repo, env, "show", "HEAD:guide.bin") == local.pointer(),
        "W03",
        "retained_pointer",
    )
    for role in (c.DEV, c.OWNER):
        c.check(proc.poll() is None, "W03", "lost_lfs_app")
        creds = env | local.lfs_env(remote, role, tokens)
        args = ("lfs", "fetch", "--include=guide.bin", "origin", "HEAD")
        cache = None
        if role == c.DEV:
            # A cached attachment can return exit zero even after removal.
            warm = repo / ".git" / "lfs" / "objects" / OID[:2] / OID[2:4] / OID
            c.check(
                warm.is_file() and not warm.is_symlink() and warm.read_bytes() == local.ARTIFACT,
                "W03",
                "missing_cached_object",
            )
            cache = git._git(repo, creds, *args).returncode
        status = batch(urlsplit(remote).port, role, tokens)
        store = root / ("lfs-check-" + phase + "-" + role)
        store.mkdir()
        config = ("-c", f"lfs.storage={store}")
        settings = git._local(repo, env, *config, "lfs", "env").decode()
        timed_lfs.check_settings(settings, remote, store)
        timed_lfs.inspect_store(store, empty=True)
        identity = store.stat()
        result = git._git(repo, creds, *config, *args)
        expected = receipt(phase, tip, role)
        c.check(
            status == expected["batch"] and cache == expected["cache_control"], "W03", "member_lfs_access"
        )
        hidden = status == 404
        verify_fetch(result, remote, hidden)
        observed = timed_lfs.inspect_store(store, empty=hidden, expected=local.ARTIFACT)
        c.check(
            store.stat().st_ino == identity.st_ino and store.stat().st_dev == identity.st_dev,
            "W03",
            "lfs_store_changed",
        )
        count = 0 if observed is None else observed["object_count"]
        report.append(
            dict(
                phase=phase,
                tip=tip,
                role=role,
                oid=OID,
                size=OBJECT["size"],
                batch=status,
                exit=result.returncode,
                cold_objects=count,
                cache_control=cache,
            )
        )


def complete(result):
    tip = result["commits"]["topic"]
    ledger.hexadecimal(tip, 40)
    expected = [receipt(phase, tip, role) for phase in PHASES for role in (c.DEV, c.OWNER)]
    c.check(
        result["with_lfs"] is True
        and result["publication"]["sha256"] == result["attachment_sha256"] == OID
        and ledger.encode(result["member_reads"]) == ledger.encode(expected),
        "W03",
        "member_lfs_readback",
    )


def combine(sender):
    def visit(phase, journey, origin, tokens, proc, root):
        inspect(phase, journey, origin, tokens, proc, root)
        sender(phase, journey, origin, tokens, proc, root)

    return visit
