#!/usr/bin/env python3
"""Compare unrelated, equal and divergent refs with GitLab's client and ordinary Git."""
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlencode

import smoke
import v4


def exercise(root,env):
    env=env|{"GIT_AUTHOR_NAME":"Compare","GIT_AUTHOR_EMAIL":"compare@example.invalid","GIT_COMMITTER_NAME":"Compare",
             "GIT_COMMITTER_EMAIL":"compare@example.invalid","GIT_CONFIG_GLOBAL":"/dev/null","GIT_CONFIG_NOSYSTEM":"1"}
    with smoke.cluster(root,env) as dsn:
        env=env|{"DATABASE_URL":dsn}
        owners={u:smoke.auth(u,smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip()) for u in ["alice","outside"]}
        with smoke.application(root,env) as base:
            assert smoke.api(base,"/api/projects",owners["alice"],"POST",{"name":"demo"})[0]==201
            local=root/"copy"
            remote=base+"/alice/demo.git"
            smoke.git(env,"init","-b","main",str(local))
            def git(*args):
                return smoke.git(env,*args,cwd=local,credentials=owners["alice"]).stdout
            (local/"common").write_text("base\n")
            git("add","."); git("commit","-m","Base")
            original=git("rev-parse","HEAD").decode().strip()
            git("tag","-a","v1","-m","Tag")
            git("branch","topic/one")
            (local/"target").write_text("Only on target\n")
            git("add","."); git("commit","-m","Target")
            main=git("rev-parse","HEAD").decode().strip()
            git("checkout","topic/one")
            (local/"common").rename(local/"renamed")
            git("add","-A"); git("commit","-m","Rename")
            (local/"feature").write_text("topic\n")
            git("add","."); git("commit","-m","Feature")
            head=git("rev-parse","HEAD").decode().strip()
            git("push",remote,"main","topic/one","v1")
            endpoint="/api/v4/projects/alice%2Fdemo/repository/compare?"
            def compare(from_,to,auth="alice",code=200,**options):
                status,_,data=v4.request(base+endpoint+urlencode({"from":from_,"to":to}|options),owners[auth])
                assert status==code,(status,code,data[:280])
                return json.loads(data)
            repo_api=base+"/api/v4/projects/alice%2Fdemo/repository/"
            def merge_base(refs,expected=200,auth="alice"):
                code,_,body=v4.request(repo_api+"merge_base?"+urlencode({"refs[]":refs},doseq=True),owners[auth])
                assert code==expected,(code,expected,body[:160])
                return json.loads(body)
            assert merge_base(["main","topic/one","v1"])["id"]==original
            merge_base(["main"],400)
            merge_base(["main","missing"],400)
            merge_base(["main","topic/one"],404,"outside")
            root_diff=json.loads(v4.request(repo_api+"commits/"+original+"/diff",owners["alice"])[2])
            assert len(root_diff)==1 and root_diff[0]["new_file"] and root_diff[0]["new_path"]=="common" and "+base" in root_diff[0]["diff"]
            merge_tree=git("rev-parse",head+"^{tree}").decode().strip()
            mixed=git("commit-tree",merge_tree,"-p",main,"-p",head,"-m","Merge trees").decode().strip()
            git("push",remote,mixed+":refs/heads/mixed")
            route=repo_api+"commits/"+mixed
            assert json.loads(v4.request(route+"/sequence?first_parent=True",owners["alice"])[2])=={"count":3}
            assert json.loads(v4.request(route+"/sequence",owners["alice"])[2])=={"count":5}
            assert v4.request(route+"/sequence",owners["outside"])[0]==404
            ref_url=repo_api+"commits/"+original+"/refs"
            branches = ("main", "mixed", "topic/one")
            for page, name in enumerate(branches, 1):
                code, headers, rows = v4.request(f"{ref_url}?type=branch&per_page=1&page={page}", owners["alice"])
                assert code == 200 and json.loads(rows) == [{"name": name, "type": "branch"}]
                assert "X-Total" not in headers and "X-Total-Pages" not in headers
                assert headers["X-Page"] == str(page) and headers["X-Per-Page"] == "1"
                assert headers["X-Prev-Page"] == (str(page - 1) if page > 1 else "")
                assert headers["X-Next-Page"] == (str(page + 1) if page < len(branches) else "")
                links = headers["Link"]
                assert 'rel="first"' in links and 'rel="last"' not in links
                assert ('rel="prev"' in links) == (page > 1)
                assert ('rel="next"' in links) == (page < len(branches))
            assert json.loads(v4.request(ref_url+"?type=tag",owners["alice"])[2])==[{"type":"tag","name":"v1"}]
            assert v4.request(ref_url+"?type=hidden",owners["alice"])[0]==400
            patches=[]
            for page in range(1,4):
                status,headers,data=v4.request(repo_api+"commits/"+mixed+"/diff?unidiff=true&per_page=1&page="+str(page),owners["alice"])
                assert status==200 and int(headers["X-Total"])==3
                patches.extend(row["diff"] for row in json.loads(data))
            def unified_body(raw_diff):
                # GitLab exposes the patch body and the file metadata as separate JSON fields.
                return b"".join(line for line in raw_diff.splitlines(keepends=True)
                                if line.startswith((b" ", b"+", b"-", b"@@ ", b"\\", b"Binary files ")))

            assert "".join(patches).encode()==unified_body(git("diff","--find-renames",main,mixed,"--"))
            with_tag=compare("v1","topic/one",unidiff="True")
            assert with_tag["commit"]["id"]==head and not with_tag["compare_timeout"]
            assert [c["title"] for c in with_tag["commits"]]==["Rename","Feature"]
            assert any(f["renamed_file"] for f in with_tag["diffs"])
            for direct in [False,True]:
                result=compare("main","topic/one",straight=str(direct),unidiff="true")
                expected=unified_body(git("diff","--find-renames",main if direct else original,head,"--"))
                assert "".join(f["diff"] for f in result["diffs"]).encode()==expected
                assert result["web_url"].startswith(base+"/alice/demo/-/compare/")
                assert result["commits"]==with_tag["commits"]
            same=compare("refs/heads/topic/one",head)
            assert same["commit"] is None and same["compare_same_ref"] and same["diffs"]==same["commits"]==[]
            backwards=compare(head,original)
            assert not backwards["compare_same_ref"] and backwards["commits"]==backwards["diffs"]==[]
            compare("missing","main",code=404)
            compare("refs/forge/closed/unknown","main",code=404)
            compare("main","topic/one",auth="outside",code=404)
            compare("main","topic/one",from_project_id=999999,code=400)
            try:
                import gitlab
            except ImportError:
                pass
            else:
                sdk=gitlab.Gitlab(base,private_token=v4.token(owners["alice"])).projects.get("alice/demo")
                assert sdk.repository_compare("main","topic/one")["commits"]==with_tag["commits"]
                assert sdk.repository_merge_base(["main","topic/one",original])["id"]==original
                merged=sdk.commits.get(mixed)
                assert len(merged.diff(iterator=False,get_all=True))==3
                assert merged.sequence()=={"count":5}
                assert list(merged.refs(type="branch",iterator=True))==[{"type":"branch","name":"mixed"}]
            git("checkout","--orphan","new-root")
            git("rm","-rf",".")
            (local/"standalone").write_text("Unrelated root\n")
            git("add","."); git("commit","-m","Unrelated root")
            git("push",remote,"new-root")
            merge_base(["topic/one","new-root"],404)
            assert compare("topic/one","new-root")["diffs"]==compare("topic/one","new-root",straight="true")["diffs"]
            (local/"large-diff").write_bytes(b"a"*(9*1024*1024))
            git("add","."); git("commit","-m","Large diff")
            git("push",remote,"new-root")
            limited=compare("topic/one","new-root",straight="true")
            assert limited["compare_timeout"] and limited["diffs"]==[] and [c["title"] for c in limited["commits"]]==["Unrelated root","Large diff"]
            print("PASS: GitLab compare, merge base, root/merge commit diffs, containing refs, first-parent count, Git patch parity and bounded diff with complete commits")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-compare-") as tmp:
        exercise(Path(tmp),os.environ.copy())
