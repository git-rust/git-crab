"""Exercise real API pagination and Git with many unrelated catalog entries in PostgreSQL."""
import json
import os
from pathlib import Path
import statistics
import tempfile
import time

import smoke
import v4


def exercise(root, env):
    with smoke.cluster(root, env) as db:
        env = env | {"DATABASE_URL": db, "GIT_TERMINAL_PROMPT": "0"}
        def user(name):
            token = smoke.run(smoke.BINARY, "create-user", name, env=env).stdout.decode().strip()
            return smoke.auth(name, token)
        owner, reader = user("owner"), user("reader")
        with smoke.application(root, env) as base:
            def post(endpoint, payload):
                code, data = smoke.api(base, "/api/v4"+endpoint, owner, "POST", payload)
                assert code == 201, (code, data)
                return json.loads(data)
            parent = post("/groups", {"name":"Visible", "path":"visible"})
            child = post("/groups", {"name":"Child", "path":"child", "parent_id":parent["id"]})
            project = post("/projects", {"name":"real", "namespace_id":child["id"], "initialize_with_readme":True})
            post("/groups/"+str(parent["id"])+"/members", {"username":"reader", "access_level":20})
            # Page 500 in descending ID order contains the oldest 20 synthetic projects.
            sql = """
                INSERT INTO namespaces(kind,path,name) SELECT 'group','org'||i,'Organization '||i FROM generate_series(1,200) i;
                INSERT INTO group_members SELECT id,'owner',50 FROM namespaces WHERE path LIKE 'org%';
                INSERT INTO namespaces(kind,path,name,parent_id)
                  SELECT 'group','sub'||i,'Subgroup '||i,n.id FROM namespaces n CROSS JOIN generate_series(1,5) i WHERE n.path LIKE 'org%';
                INSERT INTO projects(storage_id,owner,path,ready)
                  SELECT gen_random_uuid(),n.full_path,'project'||i,true FROM namespaces n CROSS JOIN generate_series(1,10) i WHERE n.path LIKE 'sub%';
                ANALYZE namespaces; ANALYZE group_members; ANALYZE projects;
                SELECT storage_id FROM projects WHERE owner LIKE 'org%' ORDER BY id LIMIT 20;
            """
            ids = smoke.run("psql", "-XAtq", "-v", "ON_ERROR_STOP=1", db, "-c", sql, env=env).stdout
            for storage_id in ids.decode().splitlines():
                smoke.git(env, "init", "--bare", "--initial-branch=main", root/"repos"/f"{storage_id}.git")
            fixtures = [
                ("owner catalog", "/projects?owned=true&per_page=20&page=500", owner, 10001, 20),
                ("reader catalog", "/projects", reader, 1, 1),
                ("reader groups", "/groups", reader, 2, 2),
                ("inherited projects", "/groups/visible/projects?include_subgroups=true", reader, 1, 1),
            ]
            for label, endpoint, credentials, count, page_size in fixtures:
                times = []
                for _ in range(6):
                    start = time.monotonic()
                    code, headers, data = v4.request(base+"/api/v4"+endpoint, credentials)
                    times.append((time.monotonic()-start)*1000)
                    rows = json.loads(data)
                    assert code==200 and int(headers["X-Total"])==count and len(rows)==page_size, (label,code,headers)
                    if label in ("inherited projects", "reader catalog"):
                        assert rows[0]["id"]==project["id"] and rows[0]["namespace"]["parent_id"]==parent["id"]
                print(f"{label}: median {statistics.median(times):.1f} ms, max {max(times):.1f} ms")
            smoke.git(env, "clone", project["http_url_to_repo"], root/"clone", credentials=reader)
            assert (root/"clone/README.md").is_file()
            print("PASS: 10,001 catalog projects, 1,202 private groups, scoped counts, names and inherited Git clone")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="forge-group-scale-") as tmp:
        exercise(Path(tmp), os.environ.copy())
