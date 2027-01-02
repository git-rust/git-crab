"""Bulk-import a long synthetic fork chain; real Git transport is covered in import_forks.py."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time

import smoke


def exercise(root,count):
    env=os.environ.copy()
    with smoke.cluster(root,env) as db:
        env["DATABASE_URL"]=db
        smoke.run(smoke.BINARY,"create-user","owner",env=env)
        def sql(statement):
            return smoke.run("psql","-XAtq","-v","ON_ERROR_STOP=1",db,"-c",statement,env=env).stdout.decode().strip()
        sql(f"INSERT INTO projects(storage_id,owner,path,ready) SELECT gen_random_uuid(),'owner','p'||i,true FROM generate_series(1,{count}) i; ANALYZE projects;")
        mapping,source=root/"projects.tsv",root/"graph.ndjson"
        mapping.write_text("".join(f"{i}\towner/p{i}\n" for i in range(1,count+1)))
        edge=lambda child,parent:json.dumps({"id":child,"forked_from_project":{"id":parent}})+"\n"
        source.write_text("".join(edge(i,i-1) for i in range(count,1,-1)))
        def load(*extra,check=True):
            return smoke.run(smoke.BINARY,"import-forks","--actor","owner","--projects",mapping,"--source",source,*extra,env=env,check=check)
        durations={}
        for label,options in [("preview",["--dry-run"]),("apply",[]),("replay",[])]:
            start=time.monotonic()
            report=load(*options).stdout
            durations[label]=round(time.monotonic()-start,3)
            expected="existing" if label=="replay" else "new"
            assert f"{count-1} {expected} links".encode() in report,report
            assert int(sql("SELECT count(*) FROM project_forks"))==(0 if label=="preview" else count-1)
        source.write_text(edge(1,count))
        assert load(check=False).returncode
        assert int(sql("SELECT count(*) FROM gitlab_fork_imports"))==count-1
        assert sql("SELECT count(*) FROM project_forks f JOIN projects c ON c.storage_id=f.project_id JOIN projects p ON p.storage_id=f.parent_id "
                   "WHERE substring(c.path FROM 2)::int = 1+substring(p.path FROM 2)::int")==str(count-1)
        print(f"PASS: {count} synthetic projects, all fork edges and receipts verified, long cycle rejected, seconds {durations}")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--projects",type=int,default=12000)
    count=parser.parse_args().projects
    if not 2<=count<=50000:parser.error("--projects must be between 2 and 50000")
    with tempfile.TemporaryDirectory(prefix="forge-fork-network-scale-") as tmp:
        exercise(Path(tmp),count)
