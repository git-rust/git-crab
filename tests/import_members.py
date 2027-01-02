"""Replay real CE group/project membership files with explicit account mapping and real Git."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import tempfile


def has_guest(path, kind, source, today):
    """The account mapped to guest is CE user 6. Ignore records from other scopes."""
    if not path.exists():
        return False
    for row in map(json.loads, path.read_text().splitlines()):
        if (row.get("source_type"), row.get("source_id"), row.get("user_id"), row.get("access_level")) != (
                kind, source, 6, 10):
            continue
        user = row.get("user") or {}
        if (user.get("id") in (None, 6) and user.get("state") in (None, "active") and not user.get("bot")
                and row.get("state") in (None, 0, "active")
                and not any(row.get(key) for key in ("ldap", "override", "forge_import_restricted"))
                and all(row.get(key) is None for key in ("requested_at", "invite_token", "member_role_id"))
                and (row.get("invite_email") is None or row.get("invite_accepted_at") is not None)
                and (row.get("expires_at") is None or row["expires_at"] > today)):
            return True
    return False


def guest_groups(tree, today):
    ids = list(map(int, (tree / "_all.ndjson").read_text().splitlines()))
    groups = {i: json.loads((tree / f"{i}.json").read_text()) for i in ids}
    direct = {i for i in ids if has_guest(tree / str(i) / "members.ndjson", "Namespace", i, today)}
    visible = {}
    for group in ids:
        path = []
        chain = set()
        while group != 4351:
            if group in chain:
                raise ValueError("cyclic fixture ancestry")
            chain.add(group)
            path.append(groups[group]["path"])
            group = groups[group]["parent_id"]
        if 4351 in direct or chain & direct:
            visible["/".join(["migrated", *reversed(path)])] = 10
    return visible


def exercise(root, fixtures, previous):
    import gitlab
    import smoke

    live, restored = root/"live", root/"restored"
    live.mkdir(); restored.mkdir()
    group_tree = root/"export"
    shutil.copytree(fixtures/"group_exports/complex/tree/groups", group_tree)
    old_tree = root/"old-tree"
    shutil.copytree(fixtures/"group_exports/visibility_levels/private/tree/groups", old_tree)
    members_file = fixtures/"complex/tree/project/project_members.ndjson"
    usermap = root/"users.tsv"
    usermap.write_text("1\towner\n42\twriter\n271\tmaint\n171\treader\n"
                       "16\tadmin\n15\treporter\n6\tguest\n1533\tforeign\n")
    old_args = ["import-groups", "--owner", "owner", "--source", old_tree, "--source-root", "283"]
    group_args = ["import-groups","--owner","owner","--source",group_tree,"--source-root","4351",
                  "--path","migrated","--users",usermap]
    project_args = ["import-project-members","--owner","owner","--name","code","--source-project","5","--users",usermap]
    sample = json.loads((group_tree/"4351/members.ndjson").read_text().splitlines()[0])
    legacy_rows = old_tree/"283/members.ndjson"
    legacy_rows.parent.mkdir()
    legacy_rows.write_text(json.dumps(sample|{"source_id":283})+"\n")
    new = smoke.BINARY
    env = os.environ | {"GIT_AUTHOR_NAME":"Local","GIT_AUTHOR_EMAIL":"local@example.invalid",
                        "GIT_COMMITTER_NAME":"Local","GIT_COMMITTER_EMAIL":"local@example.invalid",
                        "GIT_TERMINAL_PROMPT":"0"}
    def cli(args, check=True):
        return smoke.run(smoke.BINARY, *args, env=env, check=check)
    def git_auth(user):
        return smoke.auth(user,tokens[user])
    def deny_guest(project):
        reply = smoke.git(env | {"LC_ALL": "C"}, "ls-remote", project.http_url_to_repo,
                          credentials=git_auth("guest"), check=False)
        assert reply.returncode == 128 and not reply.stdout
        assert any(reason in reply.stderr.lower() for reason in (
            b"not found", b"403", b"authentication failed", b"could not read username", b"not allowed"))
    def clients(base):
        return {name:gitlab.Gitlab(base,private_token=t) for name,t in tokens.items()}
    with smoke.cluster(live,env) as db:
        env["DATABASE_URL"] = db
        def sql(stmt):
            return smoke.run("psql","-XAtq","-v","ON_ERROR_STOP=1",env["DATABASE_URL"],"-c",stmt,env=env).stdout.decode().strip()
        today="(statement_timestamp() AT TIME ZONE 'UTC')::date"
        future, later, present, past=sql(f"SELECT {today}+4,{today}+9,{today},{today}-1").split("|")
        group_rows=group_tree/"4351/members.ndjson"
        source_rows=[json.loads(line) for line in group_rows.read_text().splitlines()]
        for item in source_rows:
            if item["user_id"]==42:
                item["expires_at"]=future
        group_rows.write_text("".join(json.dumps(item)+"\n" for item in source_rows))
        expected_groups = guest_groups(group_tree, present)
        direct_guest = has_guest(members_file, "Project", 5, present)
        replayed = f"{2 + direct_guest} previously imported".encode()
        smoke.BINARY = str(previous or new)
        tokens = {u:cli(["create-user",u]).stdout.decode().strip() for u in
                  ["owner","writer","maint","reader","admin","reporter","guest","foreign","existing"]}
        assert b"Imported 4" in cli(old_args).stdout
        smoke.BINARY = new
        with smoke.application(live,env) as base:
            gl=clients(base)
            assert b"1 imported" in cli([*old_args,"--users",usermap]).stdout
            assert gl["writer"].groups.get("private/public").access_level==30
            with ThreadPoolExecutor(max_workers=2) as pool:
                outputs=list(pool.map(lambda _:cli(group_args).stdout,range(2)))
            assert sum(b"Imported 3 private groups" in o for o in outputs)==1
            assert any(b"6 foreign" in o for o in outputs)
            org=gl["owner"].groups.get("migrated")
            names={m.username:m.access_level for m in org.members.list()}
            expected = {"owner": 50, "writer": 30, "maint": 40}
            if "migrated" in expected_groups:
                expected["guest"] = 10
            assert names == expected, names
            slug=json.loads((group_tree/"4352.json").read_text())["path"]
            child=gl["reader"].groups.get("migrated/"+slug)
            assert child.access_level==20
            assert not gl["foreign"].groups.list()
            assert {g.full_path: g.access_level for g in gl["guest"].groups.list()} == expected_groups
            repo=gl["maint"].projects.create({"namespace_id":child.id,"name":"work","initialize_with_readme":True})
            if child.full_path in expected_groups:
                assert gl["guest"].projects.get(repo.id).id == repo.id
            deny_guest(repo)
            local=root/"clone"
            smoke.git(env,"clone",repo.http_url_to_repo,local,credentials=git_auth("reader"))
            smoke.git(env,"commit","--allow-empty","-m","Inherited membership",cwd=local)
            smoke.git(env,"push","origin","HEAD:feature",cwd=local,credentials=git_auth("writer"))
            ref=smoke.git(env,"rev-parse","HEAD",cwd=local).stdout.strip()
            writer=next(m for m in org.members.list() if m.username=="writer")
            assert writer.expires_at==future
            org.members.update(writer.id,{"access_level":30,"expires_at":later})
            assert b"previously imported" in cli(group_args).stdout
            assert org.members.get(writer.id).expires_at==later
            writer.delete()
            assert b"previously imported" in cli(group_args).stdout
            assert smoke.git(env,"ls-remote",repo.http_url_to_repo,credentials=git_auth("writer"),check=False).returncode
            assert gl["reader"].projects.get(repo.id).id==repo.id
            code=gl["owner"].projects.create({"name":"code","initialize_with_readme":True})
            gl["reporter"].auth()
            code.members.create({"user_id":gl["reporter"].user.id,"access_level":30})
            output=cli([*project_args,"--source",members_file]).stdout
            assert f"Memberships: {1 + direct_guest} imported,".encode() in output, output
            assert b"1 existing direct roles preserved" in output, output
            expected = {"owner": 50, "reporter": 30, "admin": 40}
            if direct_guest:
                expected["guest"] = 10
                assert gl["guest"].projects.get(code.id).id == code.id
            assert {m.username: m.access_level for m in code.members.list()} == expected
            deny_guest(code)
            admin=next(m for m in code.members.list() if m.username=="admin")
            admin.delete()
            assert replayed in cli([*project_args,"--source",members_file]).stdout
            assert smoke.git(env,"ls-remote",code.http_url_to_repo,credentials=git_auth("admin"),check=False).returncode
            changed=root/"changed.ndjson"
            row=next(r for r in map(json.loads,members_file.read_text().splitlines()) if r["id"]==36)
            for diff in [{"access_level":30},{"expires_at":"2099-01-01"},{"state":"awaiting"},{"ldap":True},
                         {"requested_at":"2026-01-01"},{"member_role_id":4},{"user":{"id":999}}]:
                changed.write_text(json.dumps(row | diff)+"\n")
                assert cli([*project_args,"--source",changed],check=False).returncode
            rows=[row|{"id":100+i,"user_id":42,"user":{"id":42},**diff} for i,diff in enumerate([
                {"source_id":6},{"source_type":"Namespace"},{"invite_token":"pending"},
                {"invite_email":"pending@example.invalid"},{"state":1},{"expires_at":"2000-12-31"},
                {"access_level":50},{"user":{"id":42,"state":"blocked"}},{"ldap":True}])]
            changed.write_text("".join(json.dumps(r)+"\n" for r in rows))
            output=cli([*project_args,"--source",changed]).stdout
            assert b"0 imported" in output and b"2 foreign" in output and b"6 restricted" in output and b"1 expired" in output
            def exported(i,user,date):
                return row|{"id":i,"user_id":user,"user":{"id":user},"access_level":30,"expires_at":date}
            imported_file=root/"timed.ndjson"
            supplied=[exported(301,42,future),exported(302,171,present),exported(303,271,past)]
            def write_export(items):
                imported_file.write_text("".join(json.dumps(x)+"\n" for x in items))
            def run_export(check=True):
                return cli([*project_args,"--source",imported_file],check)
            write_export(supplied+[exported(304,1533,"yesterday")])
            assert run_export(False).returncode
            assert not any(m.username=="writer" for m in code.members.list())
            write_export(supplied)
            output=run_export().stdout
            assert b"1 imported" in output and b"2 expired" in output,output
            project_writer=next(m for m in code.members.list() if m.username=="writer")
            assert project_writer.expires_at==future
            assert smoke.git(env,"ls-remote",code.http_url_to_repo,"main",credentials=git_auth("writer")).stdout
            write_export([supplied[0]|{"expires_at":later}])
            assert run_export(False).returncode and code.members.get(project_writer.id).expires_at==future
            # Advance the recorded date and the source row together to model a retry after midnight.
            sql(f"UPDATE gitlab_member_imports SET expires_at='{past}' WHERE source_member=301; "
                f"UPDATE members SET expires_at='{past}' WHERE project_id=(SELECT storage_id FROM projects WHERE id={code.id}) AND username='writer'")
            write_export([supplied[0]|{"expires_at":past},*supplied[1:]])
            assert b"1 previously imported" in run_export().stdout
            assert smoke.git(env,"ls-remote",code.http_url_to_repo,credentials=git_auth("writer"),check=False).returncode
            bad_map=root/"bad.tsv";bad_map.write_text("42\twriter\n171\tmissing\n")
            more=[*group_args];more[more.index("migrated")]="rollback";more[-1]=bad_map
            assert cli(more,check=False).returncode
            assert all(g.path!="rollback" for g in gl["owner"].groups.list())
            bad_map.write_text("42\twriter\n171\twriter\n")
            assert cli(more,check=False).returncode
        cli(["backup","--repos",live/"repos","--destination",root/"backup"])
    with smoke.cluster(restored,env) as db:
        env["DATABASE_URL"]=db
        cli(["restore","--source",root/"backup","--repos",restored/"repos"])
        assert b"previously imported" in cli(group_args).stdout
        assert replayed in cli([*project_args,"--source",members_file]).stdout
        assert b"1 previously imported" in run_export().stdout
        with smoke.application(restored,env) as base:
            gl=clients(base)
            assert {g.full_path: g.access_level for g in gl["guest"].groups.list()} == expected_groups
            restored_code = gl["owner"].projects.get(code.id)
            if direct_guest:
                assert gl["guest"].projects.get(restored_code.id).id == restored_code.id
            deny_guest(restored_code)
            recovered=gl["reader"].projects.get(repo.id)
            deny_guest(recovered)
            assert smoke.git(env,"ls-remote",recovered.http_url_to_repo,"feature",credentials=git_auth("reader")).stdout.split()[0]==ref
            assert smoke.git(env,"ls-remote",recovered.http_url_to_repo,credentials=git_auth("writer"),check=False).returncode
    print("PASS: real CE group and project memberships, legacy hierarchy receipt upgrade, verified ancestry, direct roles, concurrent retries, changed eligibility, rollback, revocation and restored Git access")


if __name__=="__main__":
    args=argparse.ArgumentParser()
    args.add_argument("--fixtures",type=Path,required=True,help="upstream spec/fixtures/lib/gitlab/import_export")
    args.add_argument("--previous-bin",type=Path)
    opts=args.parse_args()
    with tempfile.TemporaryDirectory(prefix="forge-member-import-") as d:
        exercise(Path(d),opts.fixtures.resolve(),opts.previous_bin)
