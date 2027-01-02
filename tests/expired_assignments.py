"""Check issue and MR assignees across expiration, renewal, and delayed cleanup."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile

import gitlab
import smoke


def exercise(root):
    env=os.environ.copy()
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        def cli(*args):
            return smoke.run(smoke.BINARY,*args,env=env).stdout.decode().strip()
        def sql(stmt):
            return smoke.run("psql","-XAtq","-v","ON_ERROR_STOP=1",db,"-c",stmt,env=env).stdout.decode().strip()
        owner,member=(cli("create-user",name) for name in ("owner","member"))
        today,future=sql("SELECT d,d+7 FROM (SELECT (statement_timestamp() AT TIME ZONE 'UTC')::date AS d) days").split("|")
        with smoke.application(root,env,with_process=True) as (base,service):
            gl=gitlab.Gitlab(base,private_token=owner)
            client=gitlab.Gitlab(base,private_token=member)
            client.auth()
            uid=client.user.id
            group=gl.groups.create({"name":"team","path":"team"})
            project=gl.projects.create({"name":"code","namespace_id":group.id,"initialize_with_readme":True})
            project.members.create({"user_id":uid,"access_level":20,"expires_at":future})
            group.members.create({"user_id":uid,"access_level":30,"expires_at":future})
            project.branches.create({"branch":"topic","ref":"main"})
            issue=project.issues.create({"title":"Work","assignee_id":uid})
            mr=project.mergerequests.create({"source_branch":"topic","target_branch":"main","title":"Review","assignee_id":uid})
            def assignees():
                return [r.assignees for r in (project.issues.get(issue.iid),project.mergerequests.get(mr.iid))]
            def visible():
                assert all(len(row)==1 and row[0]["id"]==uid for row in assignees())
            def hidden():
                assert assignees()==[[],[]]
                for items in (project.issues,project.mergerequests):
                    assert not items.list(assignee_id=uid)
            visible()
            group.members.update(uid,{"access_level":30,"expires_at":today})
            visible()
            # The temporary DB now represents the moment after natural midnight:
            # dates have elapsed but no role-edit trigger or scheduled cleanup ran.
            def midnight(table,trigger):
                sql(f"BEGIN; ALTER TABLE {table} DISABLE TRIGGER {trigger}; "
                    f"UPDATE {table} SET expires_at='{today}' WHERE username='member' AND expires_at IS NOT NULL; "
                    f"ALTER TABLE {table} ENABLE TRIGGER {trigger}; COMMIT")
            midnight("members","expire_project_assignments")
            assert sql("SELECT count(*) FROM issue_assignees")=="1"
            hidden()
            project.members.create({"user_id":uid,"access_level":30,"expires_at":future})
            hidden()
            assert sql("SELECT (SELECT count(*) FROM issue_assignees),(SELECT count(*) FROM review_assignees)")=="0|0"
            issue.assignee_id=uid
            issue.save()
            mr.assignee_id=uid
            mr.save()
            visible()
            project.members.update(uid,{"access_level":30,"expires_at":today})
            hidden()
            # Batched cleanup running concurrently must remove each expired row once.
            pid=sql(f"SELECT storage_id FROM projects WHERE id={project.id}")
            sql("INSERT INTO accounts(username,token_digest) SELECT 'batch-'||n,decode(md5(n::text),'hex') FROM generate_series(1,270) n; "
                f"INSERT INTO members(project_id,username,role,expires_at) SELECT '{pid}',username,'reader','{today}' FROM accounts WHERE username LIKE 'batch-%'; "
                f"INSERT INTO group_members(namespace_id,username,access_level,expires_at) SELECT {group.id},username,20,'{today}' FROM accounts WHERE username LIKE 'batch-%'")
            with ThreadPoolExecutor(2) as threads:
                totals=list(threads.map(lambda _:int(cli("expire-members").split()[1]),range(2)))
            assert sum(totals)==542,totals
            assert cli("expire-members")=="Removed 0 expired memberships."
            group.members.create({"user_id":uid,"access_level":20,"expires_at":future})
            issue.assignee_id=uid
            issue.save()
            midnight("group_members","expire_group_assignments")
            assert not project.issues.get(issue.iid).assignees
            # A destination that already grants access must not revive a stale assignment.
            other=gl.groups.create({"name":"new-team","path":"new-team"})
            other.members.create({"user_id":uid,"access_level":30})
            group.members.create({"user_id":uid,"access_level":20,"expires_at":future})
            issue.assignee_id=uid
            issue.save()
            midnight("group_members","expire_group_assignments")
            assert not project.issues.get(issue.iid).assignees
            project.transfer(other.id)
            assert project.members_all.get(uid).access_level==30
            hidden()
        with smoke.application(root,env,with_process=True) as (base,service):
            smoke.wait_for(lambda:sql("SELECT count(*) FROM group_members WHERE username='member' AND expires_at IS NOT NULL")=="0",service,root/"app.log")
            assert sql("SELECT count(*) FROM issue_assignees")=="0"
    print("PASS: visible assignments honor remaining grants, renewal cannot resurrect obsolete assignments, concurrent cleanup spans batches, startup catches missed expirations")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="forge-expired-assignments-") as tmp:
        exercise(Path(tmp))
