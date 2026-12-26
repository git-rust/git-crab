"""Restore release records from GitLab's NDJSON shape and preserve local edits and historical author attribution."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import gitlab
from playwright.sync_api import sync_playwright
import smoke


def exercise(root,fixture):
    live,restore=root/"live",root/"restore";live.mkdir();restore.mkdir()
    env=os.environ|{"GIT_AUTHOR_NAME":"A","GIT_COMMITTER_NAME":"A","GIT_AUTHOR_EMAIL":"a@test.invalid","GIT_COMMITTER_EMAIL":"a@test.invalid"}
    rows=[json.loads(line) for line in fixture.read_text().splitlines()]
    assert rows[0]["project_id"]==5 and rows[0]["author_id"] is None and rows[0]["milestone_releases"]
    mapping=root/"users.tsv";mapping.write_text("16\tauthor\n1\towner\n")
    file=root/"releases.ndjson"
    def dump(lines):file.write_text("".join(json.dumps(r)+"\n" for r in lines))
    def cmd(storage,source,*extra,check=True):
        return smoke.run(smoke.BINARY,"import-releases","--owner","owner","--name","migrated","--source-project","5",
                         "--source",source,"--repos",storage/"repos","--users",mapping,*extra,env=env,check=check)
    with smoke.cluster(live,env) as dsn:
        env["DATABASE_URL"]=dsn
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ["owner","author"]}
        auth=smoke.auth("owner",tokens["owner"])
        with smoke.application(live,env) as base:
            cli=gitlab.Gitlab(base,private_token=tokens["owner"])
            p=cli.projects.create({"name":"migrated","initialize_with_readme":True})
            clone=root/"clone";smoke.git(env,"clone",p.http_url_to_repo,clone,credentials=auth)
            def git(*args):return smoke.git(env,*args,cwd=clone,credentials=auth).stdout.decode().strip()
            head=git("rev-parse","HEAD")
            git("switch","-c","old");git("commit","--allow-empty","-m","Historical")
            old=git("rev-parse","HEAD");git("push","origin","old")
            p.tags.create({"tag_name":"release-1.0","ref":"main"})
            p.tags.create({"tag_name":"fallback","ref":"main","message":"Published"})
            bare=next((live/"repos").glob("*.git"))
            def pins():return smoke.git(env,"--git-dir",bare,"for-each-ref","--format=%(refname)","refs/forge/releases/").stdout.splitlines()
            assert not pins()
            # The upstream fixture deliberately contains an invalid object ID. Test the actual unmodified input first.
            rejection=cmd(live,fixture,"--dry-run",check=False)
            assert rejection.returncode and b"invalid source commit" in rejection.stderr
            anon=rows[0]|{"sha":old}
            authored=rows[1]|{"sha":head,"milestone_releases":[{"milestone_id":74,"milestone":{"id":74,"project_id":5}}]}
            authored["links"]=[authored["links"][0]|{"filepath":"/bin/rc","link_type":2}]
            fallback=rows[2]|{"sha":None,"tag":"fallback","milestone_releases":[],"links":[]}
            source=[anon,authored,fallback,{"project_id":251,"secret":"foreign relation is scoped out"}]
            dump(source)
            missing=cmd(live,file,check=False)
            assert missing.returncode and b"import project milestone 74" in missing.stderr
            assert not pins() and p.releases.list(get_all=True)==[]
            milestone=root/"milestone.ndjson"
            milestone.write_text(json.dumps({"id":74,"iid":1,"title":"Release train","state":"active","project_id":5,
                                             "created_at":anon["created_at"],"updated_at":anon["updated_at"]})+"\n")
            smoke.run(smoke.BINARY,"import-milestones","--owner","owner","--name","migrated","--source-project","5","--source",milestone,env=env)
            mapping.write_text("16\tmissing\n1\towner\n")
            assert b"does not exist" in cmd(live,file,"--dry-run",check=False).stderr
            mapping.write_text("16\tauthor\n1\towner\n")
            assert b"3 releases ready" in cmd(live,file,"--dry-run").stdout
            assert not pins() and p.releases.list(get_all=True)==[]
            with ThreadPoolExecutor(2) as pool:
                results=[f.result().stdout for f in [pool.submit(cmd,live,file),pool.submit(cmd,live,file)]]
                assert any(b"3 releases imported" in r for r in results) and any(b"3 previously imported" in r for r in results)
            assert len(pins())==3
            a=p.releases.get("release-1.0");b=p.releases.get("release-1.1")
            assert "author" not in a.attributes and a.commit["id"]==old and a.description==anon["description"]
            assert a.created_at.startswith("2019-12-25") and "milestones" not in a.attributes
            assert b.author["username"]=="author" and b.milestones[0]["title"]=="Release train"
            assert b.assets["links"][0]["link_type"]=="package" and b.assets["links"][0]["direct_asset_url"].endswith("/downloads/bin/rc")
            assert p.releases.get("fallback").commit["id"]==head and p.tags.get("release-1.0").commit["id"]==head
            git("push","origin",":refs/heads/old");smoke.git(env,"--git-dir",bare,"gc","--prune=now")
            assert p.releases.get("release-1.0").commit["id"]==old
            a.description="Local changes";a.save()
            p.releases.delete("release-1.1")
            assert b"3 previously imported" in cmd(live,file).stdout and len(pins())==2
            assert p.releases.get("release-1.0").description=="Local changes"
            dump([anon|{"description":"Changed upstream"},*source[1:]])
            assert b"changed since import" in cmd(live,file,check=False).stderr
            dump(source)
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=browser.new_page(http_credentials={"username":"owner","password":tokens["owner"],"origin":base})
                page.goto(a._links["self"])
                page.locator("#release-meta",has_text="Unknown author").wait_for()
                browser.close()
        smoke.run(smoke.BINARY,"backup","--repos",live/"repos","--destination",root/"backup",env=env)
    with smoke.cluster(restore,env) as dsn:
        env["DATABASE_URL"]=dsn
        smoke.run(smoke.BINARY,"restore","--repos",restore/"repos","--source",root/"backup",env=env)
        assert b"3 previously imported" in cmd(restore,file).stdout
        with smoke.application(restore,env) as base:
            p=gitlab.Gitlab(base,private_token=tokens["owner"]).projects.get("owner/migrated")
            assert {r.tag_name for r in p.releases.list(get_all=True)}=={"release-1.0","fallback"}
            assert p.releases.get("release-1.0").commit["id"]==old
    print("PASS: canonical GitLab CE export layout and invalid upstream fixture, authors including null, historical/missing/moved tags, mapped milestones and links, atomic validation, concurrent replay, preserved local edit/deletion, browser and snapshot restore")

if __name__=="__main__":
    parser=argparse.ArgumentParser();parser.add_argument("--upstream-fixture",type=Path,required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-import-release-") as d:exercise(Path(d),args.upstream_fixture)
