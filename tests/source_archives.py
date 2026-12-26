"""Download repository and release archives using GitLab, Python archive readers, and regular Git."""
import hashlib
import time
import io
import os
from pathlib import Path
import stat
import tarfile
import tempfile
import zipfile
import gitlab
from playwright.sync_api import sync_playwright
import requests
import smoke
from work_item_session import password, sign_in


def unpack(data,fmt):
    if fmt=="zip":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            assert z.testzip() is None
            roots={n.split("/")[0] for n in z.namelist()}
            assert len(roots)==1
            root=roots.pop()+"/"
            return {i.filename[len(root):]:(i.external_attr>>16,z.read(i)) for i in z.infolist() if not i.is_dir()}
    with tarfile.open(fileobj=io.BytesIO(data),mode="r:*") as archive:
        roots={e.name.split("/")[0] for e in archive}
        assert len(roots)==1
        root=roots.pop()+"/"
        return {e.name[len(root):]:(e.mode|(stat.S_IFLNK if e.issym() else stat.S_IFREG),
                e.linkname.encode() if e.issym() else archive.extractfile(e).read()) for e in archive if e.isfile() or e.issym()}


def exercise(root):
    env=os.environ|{"GIT_AUTHOR_NAME":"Owner","GIT_COMMITTER_NAME":"Owner","GIT_AUTHOR_EMAIL":"owner@test.invalid",
                    "GIT_COMMITTER_EMAIL":"owner@test.invalid","GIT_CONFIG_GLOBAL":"/dev/null"}
    with smoke.cluster(root,env) as dsn:
        env["DATABASE_URL"]=dsn
        tokens={u:smoke.run(smoke.BINARY,"create-user",u,env=env).stdout.decode().strip() for u in ["owner","reader","outside"]}
        reader_password = password(env, "reader")
        headers=lambda user:{"PRIVATE-TOKEN":tokens[user]}
        auth=smoke.auth("owner",tokens["owner"])
        with smoke.application(root,env,with_process=True) as (base,server):
            gl=gitlab.Gitlab(base,private_token=tokens["owner"])
            p=gl.projects.create({"name":"archive","initialize_with_readme":True})
            reader=gitlab.Gitlab(base,private_token=tokens["reader"]);reader.auth()
            p.members.create({"user_id":reader.user.id,"access_level":20})
            clone=root/"clone"
            smoke.git(env,"clone",p.http_url_to_repo,clone,credentials=auth)
            def git(*args):
                return smoke.git(env,*args,cwd=clone,credentials=auth).stdout
            content=os.urandom(1024*1024+139)
            oid=hashlib.sha256(content).hexdigest()
            # A committed pointer, even without client-side LFS filters, must use only this project's object store.
            pointer=f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n".encode()
            batch=requests.post(p.http_url_to_repo+"/info/lfs/objects/batch",headers={"Authorization":auth},
                                json={"operation":"upload","objects":[{"oid":oid,"size":len(content)}]},timeout=5)
            batch.raise_for_status()
            action=batch.json()["objects"][0]["actions"]["upload"]
            upload=requests.put(action["href"],headers={"Authorization":auth}|action.get("header",{}),data=content,timeout=5)
            upload.raise_for_status()
            folder=clone/"folder";folder.mkdir()
            (folder/"asset.bin").write_bytes(pointer)
            (folder/"run").write_text("#!/bin/sh\nexit 0\n");(folder/"run").chmod(0o755)
            (folder/"link").symlink_to("run")
            (folder/"new\nline").write_bytes(b"newline")
            (folder/"*").write_text("star")
            longname="long"+("ю"*64)+".txt";(folder/longname).write_bytes(b"pax")
            rawdir=os.fsencode(clone)+b"/bytes-\xff"
            os.mkdir(rawdir)
            with open(rawdir+b"/raw-\xfe","wb") as f:f.write(b"byte path")
            (clone/".gitattributes").write_text("secret export-ignore\nrevision export-subst\n")
            (clone/"secret").write_text("not included in exports")
            (clone/"revision").write_text("$Format:%H$\n")
            module=root/"module-source"
            smoke.git(env,"init","--quiet","-b","main",module)
            smoke.git(env,"commit","--quiet","--allow-empty","-m","Separate module history",cwd=module)
            git("-c","protocol.file.allow=always","submodule","add","--quiet",module,"sample-module")
            git("add",".");git("commit","-m","Publish tree");git("push","origin","HEAD")
            sha=git("rev-parse","HEAD").decode().strip()
            src=base+f"/api/v4/projects/{p.id}/repository/archive"
            p.branches.create({"branch":"topic/slash","ref":"main"})
            branch_archive = requests.get(src+".zip",params={"sha":"topic/slash"},headers=headers("reader"),timeout=10)
            assert branch_archive.ok and branch_archive.headers["Content-Disposition"] == f'attachment; filename="archive-topic-slash-{sha}.zip"'
            assert unpack(branch_archive.content,"zip")["folder/asset.bin"][1] == content
            abbreviated = requests.get(src+".zip",params={"sha":sha[:8]},headers=headers("reader"),timeout=10)
            assert abbreviated.ok and abbreviated.headers["Content-Disposition"] == f'attachment; filename="archive-{sha[:8]}-{sha}.zip"'
            assert unpack(abbreviated.content,"zip")["folder/asset.bin"][1] == content
            for ref, stem in [("topic/slash","archive-topic-slash"),(sha,f"archive-{sha}")]:
                archive_url = f"{p.web_url}/-/archive/{ref}/{stem}.zip"
                response = requests.get(archive_url,headers=headers("reader"),timeout=10)
                assert response.ok and response.headers["Content-Disposition"] == f'attachment; filename="{stem}.zip"'
                assert unpack(response.content,"zip")["folder/asset.bin"][1] == content
                assert requests.get(archive_url,headers=headers("outside"),timeout=10).status_code == 404
                assert requests.get(archive_url.replace(stem + ".zip","unexpected.zip"),headers=headers("reader"),timeout=10).status_code == 404
            release=p.releases.create({"tag_name":"version/1","ref":"main"})
            assert {a["format"] for a in release.assets["sources"]}=={"tar","tar.gz","tar.bz2","zip"}
            for item in release.assets["sources"]:
                fmt=item["format"]
                req=requests.get(item["url"],headers=headers("reader"),timeout=15)
                req.raise_for_status()
                assert req.headers["X-Commit-Id"]==sha and req.headers["Content-Disposition"].endswith(fmt+'"')
                if fmt=="zip":
                    with zipfile.ZipFile(io.BytesIO(req.content)) as z:
                        raw_names=[i.filename.encode("cp437") for i in z.infolist() if not (i.flag_bits & 0x800)]
                        assert any(n.endswith(b"/bytes-\xff/") for n in raw_names)
                        assert any(n.endswith(b"/bytes-\xff/raw-\xfe") for n in raw_names)
                files=unpack(req.content,fmt)
                assert files["folder/asset.bin"][1]==content and "secret" not in files
                assert files["revision"][1].strip()==sha.encode()
                assert stat.S_ISLNK(files["folder/link"][0]) and files["folder/link"][1]==b"run"
                assert files["folder/run"][0]&0o111 and files["folder/new\nline"][1]==b"newline"
                assert files["folder/"+longname][1]==b"pax"
            filtered=p.repository_archive(sha=sha,format="zip",path="folder",query_parameters={
                "exclude_paths":"folder/link,folder/run","include_lfs_blobs":"false"})
            got=unpack(filtered,"zip")
            assert got["folder/asset.bin"][1]==pointer and "folder/run" not in got and "README.md" not in got
            assert set(unpack(p.repository_archive(sha=sha,format="tar",path="folder/*"),"tar"))=={"folder/*"}
            submodule=p.repository_archive(sha=sha,format="tar",path="sample-module")
            with tarfile.open(fileobj=io.BytesIO(submodule),mode="r:") as archive:
                assert [(entry.name.partition("/")[2],entry.isdir()) for entry in archive]==[
                    ("",True),("sample-module",True)]
            stream=io.BytesIO()
            p.repository_archive(sha="version/1",format="tgz",streamed=True,action=stream.write)
            assert unpack(stream.getvalue(),"tar.gz")["folder/asset.bin"][1]==content
            def request(user="reader",params=None,method="GET",extra=None):
                return requests.request(method,src,params=params,headers=headers(user)|(extra or {}),timeout=10)
            head=request(method="HEAD")
            assert head.ok and not head.content and head.headers["Content-Type"]=="application/octet-stream"
            assert request(params={"path":"sample-module"},method="HEAD").status_code==200
            etag=head.headers["ETag"]
            assert request(extra={"If-None-Match":etag}).status_code==304
            assert request(user="outside",extra={"If-None-Match":etag}).status_code==404
            assert request(params={"path":"../folder"}).status_code==400
            assert request(params={"path":"no-such-path"}).status_code==404
            for kind in ["heads","tags"]:
                assert request(params={"sha":"main" if kind=="heads" else "version/1","ref_type":kind},method="HEAD").ok
            assert request(params={"sha":"version/1","ref_type":"heads"}).status_code==404
            assert request(params={"include_lfs_blobs":"false"},method="HEAD").headers["ETag"]!=etag
            git("commit","--allow-empty","-m","Later")
            git("push","origin","main")
            git("push","--force","origin","HEAD:refs/tags/version/1")
            for item in p.releases.get("version/1").assets["sources"]:
                assert requests.head(item["url"],headers=headers("owner"),timeout=5).headers["X-Commit-Id"]==sha
            with sync_playwright() as pw:
                b=pw.chromium.launch(executable_path=os.environ["CHROMIUM"])
                page=b.new_page()
                sign_in(page,base,"reader",reader_password)
                page.goto(release._links["self"])
                with page.expect_download() as pending:page.get_by_role("link",name="Download zip",exact=True).click()
                dl=pending.value
                assert dl.suggested_filename=="archive-version-1.zip"
                assert unpack(Path(dl.path()).read_bytes(),"zip")["folder/asset.bin"][1]==content
                b.close()
            # Build a large export from repeated small pointers and cancel while the codec is blocked on output.
            for n in range(32):(folder/f"replica-{n}").write_bytes(pointer)
            git("add","folder");git("commit","-m","Repeated assets");git("push","origin","HEAD")
            def codec_pids():
                result=set()
                for proc in Path("/proc").glob("[0-9]*"):
                    try:
                        stat_fields=(proc/"stat").read_text().rsplit(")",1)[-1].split()
                        if int(stat_fields[1])==server.pid and b"internal-archive" in (proc/"cmdline").read_bytes().split(b"\0"):
                            result.add(proc.name)
                    except (ProcessLookupError, FileNotFoundError, PermissionError):
                        continue
                return result
            with requests.get(src+".tar",headers=headers("reader"),stream=True,timeout=5) as suspended:
                assert suspended.status_code==200
                chunks=suspended.iter_content(1024)
                assert next(chunks)
                assert codec_pids(),("codec already exited",suspended.headers)
            for _ in range(100):
                if not codec_pids():break
                time.sleep(.035)
            assert not codec_pids() and request(method="HEAD").ok
            # A missing object must not produce a successful but incomplete archive.
            bare=next((root/"repos").glob("*.git"))
            obj=bare/"forge-lfs"/oid[:2]/oid[2:]
            held=root/"held-object"
            obj.rename(held)
            try:
                try:request(params={"sha":sha})
                except requests.exceptions.ChunkedEncodingError:pass
                else:raise AssertionError("incomplete source archive was accepted")
                assert request(params={"sha":sha,"include_lfs_blobs":"false"}).ok
            finally:held.rename(obj)
    print("PASS: source archives in four formats, actual Git attributes and LFS bytes, pointer mode, symlinks, modes, long names, subpaths, exclusions, ETag, project ACL, immutable release URLs, SDK and browser download")

if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-archives-") as folder:
        exercise(Path(folder))
