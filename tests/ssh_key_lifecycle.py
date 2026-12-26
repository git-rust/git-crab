"""GitLab user SSH key API, legacy fingerprint upgrade, scoped SSH and LFS access."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shlex
import tempfile
import time
import urllib.parse
import urllib.request

import gitlab
from playwright.sync_api import expect, sync_playwright
import smoke
import work_item_session


def exercise(root,old):
    live,restored=root/"live",root/"restored"
    live.mkdir()
    restored.mkdir()
    env=os.environ|{"GIT_AUTHOR_NAME":"A","GIT_COMMITTER_NAME":"A",
                    "GIT_AUTHOR_EMAIL":"a@test.invalid","GIT_COMMITTER_EMAIL":"a@test.invalid"}
    def generate(name,kind,bits=None):
        key=root/name
        args=["ssh-keygen","-q","-N","","-t",kind,"-C","private-comment@example.invalid","-f",key]
        if bits:args+=["-b",str(bits)]
        smoke.run(*args,env=env)
        return key,key.with_suffix(".pub").read_text().strip()
    def listing(ctx,remote):
        return smoke.git(ctx,"ls-remote","--heads",remote,check=False)
    def hosts(where):
        public=smoke.run("ssh-keygen","-y","-f",where/"repos/.forge-ssh-host-key",env=env).stdout
        (root/"known-hosts").write_bytes(b"forge-test "+public)
    new=smoke.BINARY
    smoke.BINARY=str(old)
    legacy,old_pub=generate("legacy","ed25519")
    rsa,rsa_pub=generate("rsa","rsa",3072)
    ec,ec_pub=generate("ec","ecdsa",256)
    signing,sign_pub=generate("signing","ed25519")
    browser_key,browser_pub=generate("browser","ecdsa",384)
    with smoke.cluster(live,env) as dsn:
        env["DATABASE_URL"]=dsn
        tokens={name:smoke.run(old,"create-user",name,env=env).stdout.decode().strip() for name in ["owner","viewer"]}
        basic={name:smoke.auth(name,t) for name,t in tokens.items()}
        with smoke.application(live,env) as base:
            gl=gitlab.Gitlab(base,private_token=tokens["owner"])
            gl.projects.create({"name":"code","initialize_with_readme":True})
            old_id=json.loads(smoke.api(base,"/api/ssh-keys",basic["owner"],"POST",{"title":"Before upgrade","public_key":old_pub})[1])["id"]
        smoke.BINARY=new
        with smoke.application(live,env) as base:
            gl=gitlab.Gitlab(base,private_token=tokens["owner"])
            gl.auth()
            keys=gl.user.keys
            project=gl.projects.get("owner/code")
            remote=project.ssh_url_to_repo
            port=urllib.parse.urlsplit(remote).port
            hosts(live)
            legacy_row=keys.list()[0]
            assert legacy_row.key is None and legacy_row.created_at is None and legacy_row.last_used_at is None
            assert listing(smoke.ssh_context(root,env,legacy),remote).returncode==0
            record=keys.get(legacy_row.id)
            assert record.key==" ".join(old_pub.split()[:2]) and record.last_used_at and record.created_at is None
            assert json.loads(smoke.api(base,"/api/ssh-keys",basic["owner"])[1])[0]["id"]==old_id
            assert isinstance(legacy_row.id,int)
            future=(dt.datetime.now(dt.timezone.utc)+dt.timedelta(days=14)).date().isoformat()
            created=keys.create({"title":"RSA key","key":rsa_pub,"expires_at":future,"usage_type":"auth"})
            assert created.expires_at.startswith(future+"T00:00:00") and created.created_at and created.usage_type=="auth"
            assert "fingerprint" not in created.attributes
            assert created.key==" ".join(rsa_pub.split()[:2])
            ed=keys.create({"title":"ECDSA","key":ec_pub})
            only_sign=keys.create({"title":"Signing","key":sign_pub,"usage_type":"signing"})
            assert only_sign.last_used_at is None and ed.usage_type=="auth_and_signing"
            def register(pub,**fields):
                return smoke.api(base,"/api/v4/user/keys",basic["owner"],"POST",{"key":pub,"title":"Validation"}|fields)
            assert register(rsa_pub)[0]==422
            assert register(browser_pub,expires_at="2000-01-01")[0]==422
            assert register(browser_pub,expires_at="tomorrow")[0]>=400
            all_keys=list(keys.list(iterator=True,per_page=1))
            assert [k.id for k in all_keys]==sorted([record.id,created.id,ed.id,only_sign.id])
            foreign=f"/api/v4/user/keys/{created.id}"
            assert smoke.api(base,foreign,basic["viewer"])[0]==404
            assert smoke.api(base,foreign,basic["viewer"],"DELETE")[0]==404
            assert not json.loads(smoke.api(base,"/api/v4/user/keys",basic["viewer"])[1])
            sc=smoke.ssh_context(root,env,rsa)
            for algorithm in ["rsa-sha2-256","rsa-sha2-512"]:
                selected=sc|{"GIT_SSH_COMMAND":sc["GIT_SSH_COMMAND"]+" -o PubkeyAcceptedAlgorithms="+algorithm}
                assert listing(selected,remote).returncode==0
            assert listing(smoke.ssh_context(root,env,signing),remote).returncode!=0
            client=root/"client"
            smoke.git(smoke.ssh_context(root,env,ec),"clone",remote,client)
            smoke.git(env,"commit","--allow-empty","-m","Via ECDSA",cwd=client)
            smoke.git(smoke.ssh_context(root,env,ec),"push","origin","HEAD:ec-branch",cwd=client)
            assert keys.get(ed.id).last_used_at and not keys.get(only_sign.id).last_used_at
            control=str(root/"control")
            command=shlex.split(sc["GIT_SSH_COMMAND"])
            with smoke.process([*command,"-M","-N","-S",control,"-p",str(port),"git@127.0.0.1"],sc,root/"master.log") as master:
                smoke.wait_for(lambda:Path(control).exists(),master,root/"master.log")
                reused=sc|{"GIT_SSH_COMMAND":shlex.join(command+["-S",control])}
                assert listing(reused,remote).returncode==0
                grant=json.loads(smoke.run(*command,"-S",control,"-p",str(port),"git@127.0.0.1","git-lfs-authenticate","owner/code.git","download",env=sc).stdout)
                ticket=grant["header"]["Authorization"]
                def batch():
                    req=urllib.request.Request(grant["href"]+"/objects/batch",data=json.dumps({"operation":"download","transfers":["basic"],"objects":[]}).encode(),
                                               headers={"Content-Type":"application/vnd.git-lfs+json","Accept":"application/vnd.git-lfs+json","Authorization":ticket})
                    try:
                        with urllib.request.urlopen(req) as resp:return resp.status
                    except urllib.error.HTTPError as e:return e.code
                assert batch()==200
                # Shorten this test fixture's lifetime while its authenticated control socket is open.
                sql=f"UPDATE ssh_keys SET expires_at=clock_timestamp()+interval '0.4 seconds' WHERE api_id={created.id}"
                smoke.run("psql","-XAtq",dsn,"-c",sql,env=env)
                deadline=time.monotonic()+5
                while batch()==200 and time.monotonic()<deadline:time.sleep(.04)
                assert batch()==401 and listing(reused,remote).returncode!=0 and listing(sc,remote).returncode!=0
            browser_password = work_item_session.password(env, "owner")
            with sync_playwright() as p:
                browser=p.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=browser.new_page()
                work_item_session.sign_in(page, base, "owner", browser_password)
                page.goto(base+"/-/user_settings/ssh_keys")
                page.get_by_role("button",name="Add new key").click()
                page.get_by_test_id("key-public-key-field").fill(browser_pub)
                page.get_by_test_id("key-title-field").fill("Browser scope")
                page.get_by_label("Usage type").select_option("signing")
                expiration = page.locator("#key_expires_at")
                expiration.fill(future)
                expiration.press("Escape")
                expect(expiration).to_have_value(future)
                page.get_by_test_id("add-key-button").click()
                expect(page.get_by_test_id("usage")).to_have_text("Signing")
                browser.close()
            browser_record=next(k for k in keys.list() if k.title=="Browser scope")
            assert browser_record.expires_at.startswith(future) and listing(smoke.ssh_context(root,env,browser_key),remote).returncode!=0
            ed.delete()
            assert listing(smoke.ssh_context(root,env,ec),remote).returncode!=0
        smoke.run(new,"backup","--repos",live/"repos","--destination",root/"copy",env=env)
    with smoke.cluster(restored,env) as dsn:
        env["DATABASE_URL"]=dsn
        smoke.run(new,"restore","--repos",restored/"repos","--source",root/"copy",env=env)
        with smoke.application(restored,env) as base:
            gl=gitlab.Gitlab(base,private_token=tokens["owner"])
            gl.auth()
            assert gl.user.keys.get(record.id).key==record.key
            project=gl.projects.get("owner/code")
            assert listing(smoke.ssh_context(root,env,legacy),project.ssh_url_to_repo).returncode==0
            assert listing(smoke.ssh_context(root,env,rsa),project.ssh_url_to_repo).returncode!=0
            assert listing(smoke.ssh_context(root,env,signing),project.ssh_url_to_repo).returncode!=0
    print("PASS: GitLab user key API and browser, legacy fingerprint recovery, RSA SHA-2 and ECDSA Git, signature-only keys, expiration across OpenSSH multiplexing and existing LFS tickets, isolated users, restore")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--old",required=True,type=Path)
    with tempfile.TemporaryDirectory(prefix="forge-key-life-") as d:
        exercise(Path(d),parser.parse_args().old.resolve())
