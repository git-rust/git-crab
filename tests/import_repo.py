"""Exercise a local bare-repository migration while HTTP is serving other projects."""
import concurrent.futures
import json

import v4


def check(root, env, app, base, owner, stranger, git, run, api):
    source=root/"source archive #1.git"
    working=root/"source-import"
    git(env,"init","--initial-branch=trunk",str(working))
    (working/"notes").write_text("old project\n")
    git(env,"add","notes",cwd=working)
    git(env,"commit","-m","Initial imported revision",cwd=working)
    git(env,"branch","release/stable",cwd=working)
    git(env,"tag","-a","v2","-m","Annotated release",cwd=working)
    git(env,"tag","light",cwd=working)
    git(env,"clone","--bare",str(working),str(source))
    git(env,"--git-dir",str(source),"update-ref","refs/forge/private-local-copy","HEAD")
    git(env,"--git-dir",str(source),"config","forge.sourceOnly","yes")
    (source/"hooks"/"local-example").write_text("local marker\n")
    def refs(repo):
        return git(env,"--git-dir",str(repo),"for-each-ref","--format=%(refname) %(objectname)","refs/heads","refs/tags").stdout
    original=refs(source)
    original_files = {file.relative_to(source): file.read_bytes() for file in source.rglob("*") if file.is_file()}
    import_cmd=[app,"import-repository","--owner","alice","--source",str(source)]
    def load(name, storage=root/"repos", *options, command_env=env):
        return run(*import_cmd,"--repos",str(storage),"--name",name,*options,env=command_env,check=False)

    def sql(query, dsn=env["DATABASE_URL"]):
        return run("psql","-XAtq",dsn,"-v","ON_ERROR_STOP=1","-c",query,env=env).stdout.strip()

    sql("""CREATE ROLE import_preview LOGIN;
           ALTER ROLE import_preview SET default_transaction_read_only TO on;
           GRANT USAGE ON SCHEMA public TO import_preview;
           GRANT SELECT ON namespaces,projects,_sqlx_migrations TO import_preview""")
    read_only = env | {"DATABASE_URL": "postgresql://import_preview@" + env["DATABASE_URL"].split("@", 1)[1]}
    fresh_storage = root/"missing-storage-parent"/"repos"
    path=base+"/api/v4/projects/alice%2Farchived"
    archived = " WHERE owner='alice' AND path='archived'"

    def plan(storage=root/"repos"):
        result = load("archived", storage, "--dry-run", command_env=read_only)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    denied = load("archived", fresh_storage, "--dry-run", command_env=read_only)
    assert denied.returncode and b"permission denied for view forge_projects" in denied.stderr
    sql("GRANT SELECT ON public.forge_projects TO import_preview")
    candidate = plan(fresh_storage)
    assert candidate["action"] == "create" and candidate["project"] == "alice/archived"
    assert candidate["default_branch"] == "trunk" and candidate["refs"] == len(original.splitlines())
    pin = candidate["snapshot_sha256"]
    assert pin == plan(fresh_storage)["snapshot_sha256"] and len(bytes.fromhex(pin)) == 32
    assert not fresh_storage.parent.exists() and v4.request(path, owner)[0] == 404
    assert sql("SELECT count(*) FROM public.projects WHERE path='archived'") == b"0"
    bad_temp = load("archived", fresh_storage, "--dry-run", command_env=read_only | {"TMPDIR": str(source)})
    assert bad_temp.returncode and b"TMPDIR" in bad_temp.stderr
    assert {file.relative_to(source): file.read_bytes() for file in source.rglob("*") if file.is_file()} == original_files

    sql("CREATE DATABASE import_preview_empty")
    empty_dsn = env["DATABASE_URL"].replace("/postgres?", "/import_preview_empty?")
    empty = load("archived", fresh_storage, "--dry-run", command_env=env | {"DATABASE_URL": empty_dsn})
    assert empty.returncode and b"no GitCrab schema" in empty.stderr
    assert sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", empty_dsn) == b"0"
    assert not fresh_storage.parent.exists()
    nested = source/"invalid-storage"
    assert load("archived", nested, "--dry-run").returncode
    assert load("archived", nested).returncode
    assert not nested.exists()

    git(env,"--git-dir",str(source),"update-ref","refs/tags/new","HEAD")
    rejected = load("archived", fresh_storage, "--expect-snapshot", pin)
    assert rejected.returncode and b"differ from the expected snapshot" in rejected.stderr
    assert not fresh_storage.parent.exists() and sql("SELECT count(*) FROM public.projects WHERE path='archived'") == b"0"
    git(env,"--git-dir",str(source),"update-ref","-d","refs/tags/new")

    def publish(name):
        return load(name, root/"repos", "--expect-snapshot", pin)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        copies=list(pool.map(publish,["archived","archived"]))
    assert all(p.returncode==0 for p in copies),[p.stderr for p in copies]
    assert load("demo").returncode!=0
    status,_,data=v4.request(path,owner)
    assert status==200
    project=json.loads(data)
    assert project["default_branch"]=="trunk" and v4.request(path,stranger)[0]==404
    numeric=project["id"]
    clone=root/"copied"
    git(env,"clone",project["http_url_to_repo"],str(clone),credentials=owner)
    assert git(env,"branch","--show-current",cwd=clone).stdout.strip()==b"trunk"
    original_ref_data=git(env,"ls-remote","--refs",str(source),"refs/heads/*","refs/tags/*").stdout
    assert git(env,"ls-remote","--refs",project["http_url_to_repo"],credentials=owner).stdout==original_ref_data
    git(env,"fsck","--full",cwd=clone)
    uuid=sql("SELECT storage_id FROM public.projects"+archived).decode()
    repository=root/"repos"/(uuid+".git")
    assert refs(repository)==original and not (repository/"hooks"/"local-example").exists()
    assert git(env,"--git-dir",str(repository),"config","--get","forge.sourceOnly",check=False).returncode!=0
    assert b"refs/forge/private-local-copy" not in git(env,"--git-dir",str(repository),"show-ref").stdout
    # Recreate the state after an interruption between the directory rename and the database commit.
    sql("UPDATE public.projects SET ready=false"+archived)
    assert v4.request(path,owner)[0]==404
    assert plan()["action"] == "resume" and plan()["snapshot_sha256"] == pin
    assert sql("SELECT ready FROM public.projects"+archived) == b"f" and refs(repository) == original
    tag_git = [env,"--git-dir",str(repository)]
    tag = git(*tag_git,"rev-parse","refs/tags/light").stdout.decode().strip()
    git(*tag_git,"update-ref","-d","refs/tags/light")
    try:
        stale = load("archived", root/"repos", "--dry-run", command_env=read_only)
        assert stale.returncode and b"does not match the reserved import" in stale.stderr
        assert b"refs/tags/light" not in refs(repository)
        assert sql("SELECT ready FROM public.projects"+archived) == b"f"
    finally:
        git(*tag_git,"update-ref","refs/tags/light",tag)
    assert api(base,"/api/projects",owner,"POST",{"name":"archived"})[0]==409
    assert load("archived").returncode==0 and json.loads(v4.request(path,owner)[2])["id"]==numeric
    (clone/"notes").write_text("changed on server\n")
    git(env,"commit","-am","Work after migration",cwd=clone)
    git(env,"push","origin","trunk",cwd=clone,credentials=owner)
    new=git(env,"rev-parse","HEAD",cwd=clone).stdout.decode().strip()
    assert plan()["action"] == "already_imported"
    assert load("archived").returncode==0
    wrong_storage=root/"other-storage"
    wrong_storage.mkdir()
    missing=load("archived",wrong_storage)
    assert missing.returncode!=0 and b"verify the published import" in missing.stderr, (
        missing.returncode, b"Already imported" in missing.stdout)
    assert not list(wrong_storage.iterdir())
    assert json.loads(v4.request(path+"/repository/branches/trunk",owner)[2])["commit"]["id"]==new
    git(env,"--git-dir",str(source),"update-ref","refs/tags/new","HEAD")
    assert load("archived").returncode!=0
    git(env,"--git-dir",str(source),"update-ref","-d","refs/tags/new")
    assert refs(source)==original and (source/"hooks"/"local-example").is_file()

    empty=root/"empty bare.git"
    git(env,"init","--bare","--initial-branch=unborn",str(empty))
    empty_cmd=[app,"import-repository","--owner","alice","--source",str(empty),"--repos",str(root/"repos"),"--name","empty-import"]
    run(*empty_cmd,env=env)
    empty_project=json.loads(v4.request(base+"/api/v4/projects/alice%2Fempty-import",owner)[2])
    assert empty_project["default_branch"]=="unborn"
    assert git(env,"ls-remote",empty_project["http_url_to_repo"],credentials=owner).stdout==b""
    return numeric,new
