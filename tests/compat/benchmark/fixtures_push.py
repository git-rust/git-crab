"""F04. Exercise Git HTTP pushes and compare the owner's actual private and fork refs."""
from pathlib import Path
import tempfile

import fixtures
import git_ops
import rest_client


def classify(result, url, refspec):
    if result.returncode == 0:
        expected = [f"To {url}", f"*\t{refspec}\t[new branch]", "Done"]
        fixtures.require(result.stdout.splitlines() == [line.encode() for line in expected],
                         "unexpected Git push result")
        return "created"
    if result.returncode == 128 and not result.stdout:
        last = result.stderr.splitlines()[-1:]
        if last == [f"fatal: repository '{url}/' not found".encode()]:
            return "hidden"
        if last == [f"fatal: unable to access '{url}/': The requested URL returned error: 403".encode()]:
            return "forbidden"
    raise fixtures.FixtureError("unconfirmed Git push denial")


def probe(tenant, phase):
    graph = tenant.graph
    lease = tenant.origin.lease
    paths = dict(private=graph["groups"]["root"]["path"] + "/division/team/private",
                 personal=graph["users"]["owner"] + "/personal")
    fixtures.require(all(tenant.paths[k] == path for k, path in paths.items()), "wrong Git project paths")
    urls = {alias: git_ops._remote(lease.base, path) for alias, path in paths.items()}
    name = "f04-push-" + phase
    refspec = "HEAD:refs/heads/" + name
    original = {f"{tenant.commits[index]}\trefs/heads/{branch}".encode()
                for branch, index in graph["git"]["tips"].items()}

    with tempfile.TemporaryDirectory(prefix="f04-push-") as raw:
        root = Path(raw)
        env = git_ops._environment(root) | {"GIT_ALLOW_PROTOCOL": "http"}
        git_ops._local(root, env, "init", "--template=", "-b", "probe")

        def remote(role, *args):
            rest_client.endpoint(tenant.origin)
            fixtures.require(tenant.origin.lease == lease, "changed Git lease")
            auth = git_ops._auth(graph["users"][role], tenant.tokens[role])
            result = git_ops._git(root, env | auth, *args)
            rest_client.endpoint(tenant.origin)
            fixtures.require(tenant.origin.lease == lease, "changed Git lease")
            return result

        def read(alias, tip=None):
            result = remote("owner", "ls-remote", "--refs", urls[alias], "refs/heads/*")
            rows = result.stdout.splitlines()
            refs = set(rows)
            fixtures.require(result.returncode == 0 and len(rows) == len(refs), "invalid Git advertisement")
            if refs == original:
                return False
            fixtures.require(tip is not None and refs == original | {f"{tip}\trefs/heads/{name}".encode()},
                             "unexpected Git branch or tip")
            return True

        def attempt(alias):
            # Two distinct commits on the same ref make a misrouted fork update visible.
            message = f"F04 {tenant.side} {phase} {alias} [skip ci]"
            git_ops._local(root, env, "commit", "--allow-empty", "-m", message)
            tip = git_ops._local(root, env, "rev-parse", "HEAD").decode("ascii").strip()
            fixtures.require(fixtures.git_oid(tip) and tip not in tenant.commits, "invalid Git probe commit")
            result = remote("outsider", "push", "--porcelain", urls[alias], refspec)
            return classify(result, urls[alias], refspec), tip

        for alias in paths:
            read(alias)
        status, tip = attempt("private")
        present = read("private", tip)
        read("personal")
        fork_status, fork_tip = attempt("personal")
        fork_present = read("personal", fork_tip)
        fixtures.require(read("private", tip) == present, "fork push changed private branch")
        for alias, created in (("private", present), ("personal", fork_present)):
            if created:
                path = f"/projects/{tenant.ids['projects'][alias]}/repository/branches/{name}"
                tenant.request("owner", "DELETE", path, status=204, shape=None)
        for alias in paths:
            read(alias)
    return dict(git_push=status, git_ref=present, fork_push=fork_status, fork_ref=fork_present)
