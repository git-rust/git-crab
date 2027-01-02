"""GitLab's project-export bundle, ambiguous HEAD and isolated private objects."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tarfile
import tempfile
import gitlab
import smoke


def exercise(root, env, archive):
    env=env|{"GIT_AUTHOR_NAME":"Bundle User","GIT_AUTHOR_EMAIL":"bundle@example.invalid",
             "GIT_COMMITTER_NAME":"Bundle User","GIT_COMMITTER_EMAIL":"bundle@example.invalid"}
    with smoke.cluster(root,env) as db:
        env=env|{"DATABASE_URL":db}
        token=smoke.run(smoke.BINARY,"create-user","alice",env=env).stdout.decode().strip()
        cred=smoke.auth("alice",token)
        with smoke.application(root,env) as base:
            gl=gitlab.Gitlab(base,private_token=token)
            def load(file,name,*options,check=True):
                return smoke.run(smoke.BINARY,"import-repository","--owner","alice","--name",name,
                                 "--source",file,"--repos",Path("repos"),*options,cwd=root,env=env,check=check)
            if archive:
                files=["project.bundle","tree/project/labels.ndjson","tree/project/milestones.ndjson","tree/project/issues.ndjson","tree/project/protected_branches.ndjson","tree/project/merge_requests.ndjson"]
                with tarfile.open(archive) as tar:
                    for relative in files:
                        with tar.extractfile("./"+relative) as data:
                            (root/Path(relative).name).write_bytes(data.read())
                rules = ("--source-project","62","--protected-branches",root/"protected_branches.ndjson")
                with_policy = json.loads(load(root/"project.bundle","real",*rules,"--dry-run").stdout)
                bare_plan = json.loads(load(root/"project.bundle","real","--dry-run").stdout)
                assert with_policy["action"] == bare_plan["action"] == "create"
                assert with_policy["default_branch"] == bare_plan["default_branch"] == "master"
                assert with_policy["snapshot_sha256"] != bare_plan["snapshot_sha256"]
                mismatch = load(root/"project.bundle","real",*rules,"--expect-snapshot",bare_plan["snapshot_sha256"],check=False)
                assert mismatch.returncode and b"differ from the expected snapshot" in mismatch.stderr
                assert not gl.projects.list(search="real")
                load(root/"project.bundle","real",*rules,"--expect-snapshot",with_policy["snapshot_sha256"])
                project=gl.projects.get("alice/real")
                assert project.default_branch=="master"
                assert project.protectedbranches.get("master").push_access_levels[0]["access_level"]==40
                expected={r.split()[1].decode():r.split()[0].decode() for r in
                          smoke.git(env,"bundle","list-heads",root/"project.bundle").stdout.splitlines()
                          if r.split()[1].startswith((b"refs/heads/",b"refs/tags/"))}
                refs=smoke.git(env,"ls-remote","--refs",project.http_url_to_repo,credentials=cred).stdout
                assert {r.split()[1].decode():r.split()[0].decode() for r in refs.splitlines()}==expected
                (root/"users.tsv").write_text("1\talice\n")
                for kind in ("labels","milestones","issues"):
                    extra=["--users",root/"users.tsv"] if kind=="issues" else []
                    smoke.run(smoke.BINARY,"import-"+kind,"--owner","alice","--name","real","--source-project","62",
                              "--source",root/(kind+".ndjson"),*extra,env=env)
                assert project.issues.get(1).labels==["Project Label"]
                assert project.issues.get(1).title=="New Issue 1"
                assert project.milestones.list()[0].title=="Milestone 1"
                assert not project.issues.get(1).notes.list()
                smoke.git(env,"clone",project.http_url_to_repo,str(root/"upstream-clone"),credentials=cred)
                smoke.git(env,"fsck","--full",cwd=root/"upstream-clone")
                mr_args=[smoke.BINARY,"import-merge-requests","--owner","alice","--name","real","--source-project","62",
                         "--repos",root/"repos","--users",root/"users.tsv","--source",root/"merge_requests.ndjson"]
                assert b"1 merge requests imported" in smoke.run(*mr_args,env=env).stdout
                mr=project.mergerequests.get(1)
                assert mr.title=="Update README.md" and mr.state=="opened" and mr.author["username"]=="alice"
                assert mr.created_at.startswith("2019-11-25T19:43:39") and mr.force_remove_source_branch
                notes={n.body:n for n in mr.notes.list()}
                assert set(notes)=={"Regular comment!","Diff comment!"}
                line=notes["Diff comment!"]
                assert line.type=="DiffNote" and line.position["new_path"]=="README.md" and line.position["new_line"]==3
                assert line.position["head_sha"]==expected["refs/heads/my-branch"] and line.attributes["resolved"] is False
                git_diff=smoke.git(env,"diff","--full-index","origin/master...origin/my-branch",
                                   cwd=root/"upstream-clone").stdout
                code,patch=smoke.api(base,f"/api/v4/projects/{project.id}/merge_requests/1/raw_diffs",cred)
                assert code==200 and patch==git_diff and patch
                mr.merge(sha=expected["refs/heads/my-branch"])
                assert project.mergerequests.get(1).state=="merged"
                assert project.branches.get("master").commit["id"]==expected["refs/heads/my-branch"]
                assert b"0 merge requests imported, 1 previously imported" in smoke.run(*mr_args,env=env).stdout
                print("PASS: original open merge request and comment, byte-identical diff, protected merge, retry after removal of source branch")
                print("PASS: pinned lightweight_project_export.tar.gz bundle, both original branch SHAs, fresh Git clone with original protected master, issues, labels and milestones")
            work=root/"work"
            smoke.git(env,"init","-b","trunk",work)
            def git(*args): return smoke.git(env,*args,cwd=work).stdout.decode().strip()
            git("commit","--allow-empty","-m","public")
            base_sha=git("rev-parse","HEAD")
            git("checkout","-b","temporary")
            git("commit","--allow-empty","-m","private object")
            private=git("rev-parse","HEAD")
            git("update-ref","refs/keep-around/private",private)
            git("checkout","trunk");git("branch","-D","temporary")
            git("tag","-a","release","-m","tag")
            git("branch","second")
            full=root/"ambiguous.bundle"
            git("bundle","create",full,"--all")
            assert b"unique default branch" in load(full,"ambiguous",check=False).stderr
            assert b"unique default branch" in load(full,"ambiguous","--dry-run",check=False).stderr
            assert b"unique default branch" in load(full,"ambiguous","--default-branch","absent",check=False).stderr
            assert not gl.projects.list(search="ambiguous")
            prospective = load(full,"copied","--default-branch","trunk","--dry-run")
            plan = json.loads(prospective.stdout)
            assert plan["action"] == "create" and plan["refs"] == 3
            assert not gl.projects.list(search="copied")
            with ThreadPoolExecutor(2) as pool:
                reports=list(pool.map(lambda _:load(full,"copied","--default-branch","trunk",
                                                     "--expect-snapshot",plan["snapshot_sha256"]).stdout,range(2)))
            assert len(reports)==2
            copied=gl.projects.get("alice/copied")
            assert copied.default_branch=="trunk" and copied.tags.get("release").commit["id"]==base_sha
            uuid=smoke.run("psql","-XAtq",db,"-c","SELECT storage_id FROM projects WHERE owner='alice' AND path='copied'",env=env).stdout.decode().strip()
            repo=root/"repos"/(uuid+".git")
            assert smoke.git(env,"--git-dir",repo,"cat-file","-e",private,check=False).returncode
            assert b"keep-around" not in smoke.git(env,"--git-dir",repo,"for-each-ref").stdout
            git("commit","--allow-empty","-m","post-migration work")
            smoke.git(env,"push",copied.http_url_to_repo,"trunk",cwd=work,credentials=cred)
            assert b"Already imported" in load(full,"copied","--default-branch","trunk").stdout
            assert copied.branches.get("trunk").commit["id"]==git("rev-parse","HEAD")
            partial=root/"incremental.bundle"
            git("bundle","create",partial,"trunk","^"+base_sha)
            assert load(partial,"incomplete",check=False).returncode
            broken=root/"truncated.bundle"
            broken.write_bytes(full.read_bytes()[:-97])
            assert load(broken,"broken","--default-branch","trunk",check=False).returncode
            assert load(broken,"broken","--default-branch","trunk","--dry-run",check=False).returncode
            assert not gl.projects.list(search="incomplete") and not gl.projects.list(search="broken")
            assert not list((root/"repos").glob(".bundle-*"))
    print("PASS: preserved annotated tag and branches, explicit default branch, private objects excluded, concurrent import, retry after push, rejection of partial and damaged bundles")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--upstream-archive",type=Path)
    args=p.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-import-bundle-") as tmp:
        exercise(Path(tmp),os.environ.copy(),args.upstream_archive)
