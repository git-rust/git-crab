"""D05. Read the imported private project with fresh Git LFS clients before and after restart."""
import http.client
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

import conversion_readers as readers
import ledger
import rest_local
import timed_lfs

git = timed_lfs.git
MEDIA = "application/vnd.git-lfs+json"
ALLOWED = ("owner", "developer", "reporter")
DENIED = {"outsider": (404, "Not found"), "anonymous": (401, "Credentials required")}


def response(app, path, user, token, body, status):
    headers = {"Accept": MEDIA, "Content-Type": MEDIA}
    if token:
        headers["Authorization"] = rest_local.smoke.auth(user, token)
    conn = http.client.HTTPConnection("127.0.0.1", rest_local.client.endpoint(app), timeout=12)
    try:
        conn.request("GET" if body is None else "POST", path, body=body, headers=headers)
        result = conn.getresponse()
        data = result.read(32769)
        ledger.require(result.status == status and result.getheader("Content-Type", "").split(";")[0] == MEDIA
                       and len(data) <= 32768, "unexpected LFS response")
        return ledger.decode(data)
    finally:
        conn.close()


def fetch(home, app, remote, user, token, item):
    with tempfile.TemporaryDirectory(dir=home, prefix="reader-") as tmp:
        root = Path(tmp)
        repo, store = root/"client", root/"store"
        store.mkdir()
        env = timed_lfs.credentials(root, app.base, user, token) | {"TMPDIR": tmp}
        rest_local.client.endpoint(app)
        git._local(root, env, "clone", "--template=", "--no-checkout", "--branch", "main", remote, "client")
        pointer = (f"version https://git-lfs.github.com/spec/v1\noid sha256:{item.oid}\n"
                   f"size {len(item.content)}\n").encode()
        ledger.require(git._local(repo, env, "remote", "get-url", "--all", "origin") == (remote+"\n").encode()
                       and git._local(repo, env, "rev-parse", "HEAD") == (item.commit+"\n").encode()
                       and git._local(repo, env, "show", "HEAD:payload.bin") == pointer, "wrong LFS client history")
        config = ("-c", f"lfs.storage={store}")
        timed_lfs.check_settings(git._local(repo, env, *config, "lfs", "env").decode(), remote, store)
        timed_lfs.inspect_store(store, empty=True)
        git._local(repo, env, *config, "lfs", "fetch", "--include=payload.bin", "origin", "HEAD")
        rest_local.client.endpoint(app)
        ledger.require((store/"objects").is_dir(), "missing LFS object store")
        timed_lfs.inspect_store(store, empty=False, expected=item.content)


def check(home, app, tokens, names, ids, item):
    readers.check_users(app, tokens, names, ids)
    pid, _, _, owner, name = item.project
    remote = git._remote(app.base, owner+"/"+name)
    base = urlsplit(remote).path+"/info/lfs/objects/"
    obj = dict(oid=item.oid, size=len(item.content))
    body = ledger.encode(dict(operation="download", transfers=["basic"], objects=[obj]))
    link = dict(href=remote+"/info/lfs/objects/"+item.oid)
    expected = dict(transfer="basic", hash_algo="sha256", objects=[dict(obj, actions=dict(download=link))])
    fetched, denials = 0, 0
    for role in ALLOWED:
        project = rest_local.api(app, tokens[role], f"/projects/{pid}")
        ledger.require(isinstance(project, dict) and type(project.get("id")) is int and project["id"] == pid
                       and project.get("visibility") == "private" and project.get("http_url_to_repo") == remote
                       and project.get("default_branch") == "main" and project.get("lfs_enabled") is True,
                       "wrong imported LFS project")
        batch = response(app, base+"batch", names[role], tokens[role], body, 200)
        ledger.require(ledger.encode(batch) == ledger.encode(expected), "wrong LFS download action")
        fetch(home, app, remote, names[role], tokens[role], item)
        fetched += 1
    for role, (status, message) in DENIED.items():
        # A rejected batch alone does not prove that the object URL is hidden.
        for suffix, data in (("batch", body), (item.oid, None)):
            error = response(app, base+suffix, names.get(role), tokens.get(role), data, status)
            ledger.require(error == dict(message=message), "wrong LFS denial")
            denials += 1
    return fetched, denials


def rehearse(home, env, binary, item, accounts, mapping):
    _, run, _, owner, _ = item.project
    owner_id, = (uid for instance, uid, user in accounts["accounts"] if instance == run and user == owner)
    start = readers.prepare(home, env, binary, mapping, run=run, owner=owner, owner_id=owner_id)
    totals = dict(starts=0, roles=len(ALLOWED)+len(DENIED), cold_fetches=0, denied_reads=0)
    for _ in range(2):
        with start() as (app, tokens, names, ids):
            fetched, denied = check(home, app, tokens, names, ids, item)
            ledger.require((fetched, denied) == (3, 4), "incomplete LFS client checks")
        totals["starts"] += 1
        totals["cold_fetches"] += fetched
        totals["denied_reads"] += denied
    return totals
