"""Generate two independent bundles from a shared pool and verify with local Git and Git LFS."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def fixture(root):
    root.mkdir(mode=0o700)
    env = {"HOME": str(root), "PATH": os.environ["PATH"], "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
           "GIT_AUTHOR_DATE": "2026-01-02T03:04:05Z", "GIT_COMMITTER_DATE": "2026-01-02T03:04:05Z"}

    def git(directory, *args, fail=False):
        result = subprocess.run(["git", "-c", "user.name=Migration", "-c", "user.email=fixture@example.invalid",
                                 *args], env=env, cwd=directory, capture_output=True, timeout=30)
        if bool(result.returncode) != fail:
            raise RuntimeError(f"Unexpected git {args[0]} result: {result.returncode} {result.stderr.decode()}")
        return result.stdout.decode().strip()

    def inventory(repo):
        git(repo, "fsck", "--strict")
        return {"head": git(repo, "ls-remote", "--symref", ".", "HEAD"),
                "refs": git(repo, "ls-remote", "--refs", "."),
                "objects": sorted(git(repo, "rev-list", "--objects", "--no-object-names", "--all").splitlines())}

    projects = {
        "parent": ("main", ["main"], ["base", "public-release"], ["shared", "public"]),
        "fork": ("fork-main", ["fork-main", "maintenance"], ["base", "private-release"],
                 ["shared", "private-old", "private-new", "maintenance"]),
    }
    source, assets = {}, {}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        pool = Path(tmp)
        git(pool, "init", "-q", "-b", "main")
        git(pool, "lfs", "install", "--local")
        git(pool, "lfs", "track", "*.bin")

        def version(name):
            body = (name.encode() + b"\x00\xff\n") * 4096
            oid = sha256(body).hexdigest()
            (pool / "asset.bin").write_bytes(body)
            git(pool, "add", ".gitattributes", "asset.bin")
            git(pool, "commit", "-qm", name)
            pointer = git(pool, "show", "HEAD:asset.bin")
            assert pointer == f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(body)}"
            obj = pool / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
            assert obj.read_bytes() == body
            target = root / "store" / oid[:2] / oid[2:4] / oid[4:]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            assets[name] = {"oid": oid, "size": len(body), "commit": git(pool, "rev-parse", "HEAD")}

        version("shared")
        git(pool, "tag", "-a", "base", "-m", "Shared annotated tag")
        version("public")
        git(pool, "tag", "-a", "public-release", "-m", "Parent release")
        git(pool, "switch", "-q", "-c", "fork-main", "base")
        version("private-old")
        version("private-new")
        git(pool, "tag", "-a", "private-release", "-m", "Fork release")
        git(pool, "switch", "-q", "-c", "maintenance", "base")
        version("maintenance")
        # A non-public source ref must not enter either exported object graph.
        git(pool, "switch", "--detach", "-q")
        git(pool, "commit", "--allow-empty", "-qm", "Excluded source ref")
        hidden = git(pool, "rev-parse", "HEAD")
        git(pool, "update-ref", "refs/keep-around/" + hidden, hidden)
        git(pool, "switch", "-q", "main")

        for name, (head, branches, tags, names) in projects.items():
            repo = root / f"{name}.git"
            git(root, "clone", "-q", "--bare", "--shared", pool, repo)
            assert (repo / "objects/info/alternates").is_file()
            git(repo, "symbolic-ref", "HEAD", f"refs/heads/{head}")
            visible = {f"refs/heads/{b}" for b in branches} | {f"refs/tags/{t}" for t in tags}
            for ref in git(repo, "for-each-ref", "--format=%(refname)").splitlines():
                if ref not in visible:
                    git(repo, "update-ref", "-d", ref)
            git(repo, "cat-file", "-e", hidden)
            source[name] = inventory(repo)
            git(repo, "bundle", "create", root / f"{name}.bundle", "HEAD", "--branches", "--tags")
            (root / f"{name}.tsv").write_text("".join(
                f"{assets[key]['oid']}\t{assets[key]['size']}\n" for key in names))

    for name, (head, _, _, names) in projects.items():
        # Both originals are unusable now. Only the bundle and project-authorized objects remain.
        git(root / f"{name}.git", "fsck", "--strict", fail=True)
        with tempfile.TemporaryDirectory(dir=root) as scratch:
            bare, client = Path(scratch) / "restored.git", Path(scratch) / "client"
            git(root, "clone", "--bare", "-q", root / f"{name}.bundle", bare)
            assert not (bare / "objects/info/alternates").exists()
            assert inventory(bare) == source[name]
            stored = git(bare, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
            assert sorted(stored.splitlines()) == source[name]["objects"]
            git(bare, "cat-file", "-e", hidden, fail=True)
            git(root, "clone", "--no-checkout", "--no-local", "-q", bare, client)
            git(client, "lfs", "install", "--local")
            for key in names:
                oid = assets[key]["oid"]
                local = client / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes((root / "store" / oid[:2] / oid[2:4] / oid[4:]).read_bytes())
                git(client, "checkout", "-q", "--detach", assets[key]["commit"])
                git(client, "lfs", "fsck", "--objects", "HEAD")
                assert sha256((client / "asset.bin").read_bytes()).hexdigest() == oid
        source[name].update(default_branch=head, assets={key: assets[key] for key in names})
    return source


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as output:
            result = fixture(Path(output) / "fixture")
            print(json.dumps({key: {"reachable": len(row["objects"]), "lfs": len(row["assets"])}
                              for key, row in result.items()}, sort_keys=True))
    else:
        print(json.dumps(fixture(Path(sys.argv[1]).resolve()), sort_keys=True))
