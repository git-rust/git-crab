# shellcheck shell=bash
# The Jobs API does not prove which actor or event created a pipeline.
# Recheck every restored row using the same CE mappings as reverse-ci.rb.
read_recovered_ci() {
    target_sql <<'SQL'
WITH pipelines AS (
    SELECT id,iid,ref,sha,protected,project_id,user_id,before_sha,source
    FROM p_ci_pipelines WHERE status='success' AND NOT tag AND user_id IS NOT NULL AND project_id IS NOT NULL
), jobs AS (
    SELECT j.id,j.name,j.commit_id FROM p_ci_builds j JOIN p_ci_pipelines p
      ON j.commit_id=p.id AND j.project_id=p.project_id AND j.partition_id=p.partition_id
     AND j.user_id=p.user_id AND j.ref=p.ref AND j.protected=p.protected
    JOIN p_ci_build_sources s ON s.build_id=j.id AND s.partition_id=j.partition_id
     AND s.project_id=j.project_id AND s.source=p.source
    JOIN p_ci_build_names n ON n.build_id=j.id AND n.partition_id=j.partition_id
     AND n.project_id=j.project_id AND n.name=j.name
    WHERE j.type='Ci::Build' AND j.status='success' AND NOT j.tag AND NOT j.retried
      AND NOT j.allow_failure AND j."when"='on_success'
)
SELECT json_build_object('pipelines',(SELECT json_agg(p ORDER BY id) FROM pipelines p),
                         'jobs',(SELECT json_agg(j ORDER BY id) FROM jobs j))
WHERE (SELECT count(*) FROM p_ci_pipelines)=22 AND (SELECT count(*) FROM p_ci_builds)=44
  AND (SELECT count(*) FROM p_ci_build_sources)=44 AND (SELECT count(*) FROM p_ci_build_names)=44;
SQL
}

verify_recovered_ci() {
    read_recovered_ci | jq -se --slurpfile frozen "$1" '
        select(length==1 and ($frozen|length)==1) | .[0] as $db | $frozen[0] as $src |
        ($src.history | length)==22 and
        all($src.history[]; .status=="success" and .tag==false and (.builds|length)==2 and
            all(.builds[]; .status=="success" and .when=="on_success")) and
        ($src.history | map({
            id,iid,ref,sha,protected,project_id:$src.map.projects[.project].id,user_id:$src.map.users[.actor],
            before_sha:(.before_sha // ("0"*40)),
            source:(if .source=="api" and .ref=="main" then 5
                    elif .source=="push" and .ref=="e8-proof-a" and .iid==2 then 1
                    else error("unsupported pipeline source") end)
        }) | sort_by(.id))==$db.pipelines and
        ([$src.history[] as $p | $p.builds[] | {id,name,commit_id:$p.id}] | sort_by(.id))==$db.jobs' >/dev/null || {
        echo 'Recovered CE pipeline or job differs from the frozen source.' >&2
        return 1
    }
}
