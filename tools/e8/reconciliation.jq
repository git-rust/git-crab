# Cross-check the two private converter receipts before enabling client writes.
# Publish only counts and digests. A receipt also contains private identifier maps.
def require($condition; $message):
  if $condition then . else error($message) end;

require(($ce|length)==1 and ($forge|length)==1; "expected one receipt per target") |
$ce[0] as $back | $forge[0] as $out | $back.data as $db |
.exchange.checkpoint.ce as $fence | $out.ci.queues as $queues |
require($out.source_sha256==.exchange.ce_to_forge.direct.source_sha256 and
        $back.source_sha256==.exchange.forge_to_ce.direct.source_sha256 and
        $out.target_sha256==.environment.forge.sha256; "wrong checkpoint or binary") |
require($out.source_schema=="20261112221109" and
        $out.links.unvalidated==0 and ($out.links.projects|length)==4 and
        ($out.links.accounts|length)==4 and $db.projects==4 and
        $out.grants==8 and $db.grants==8 and $out.ssh_keys==3 and
        $out.protected_branches==4 and $out.events==44 and $db.transitions==44;
        "incomplete identities, grants or history") |
.rounds.A.state as $state |
($state.forge.supplemental | has("standalone_push")) as $ci_push |
require(([$state.ce,$state.forge] | all(
    (.supplemental | has("standalone_push"))==$ci_push and
    (if $ci_push then .supplemental.standalone_push.passed==true and
        .supplemental.standalone_push.branch=="e8-proof-a" and
        .supplemental.standalone_push.source=="push" and .supplemental.standalone_push.iid==2 and
        .supplemental.standalone_push.deliveries==1 and .supplemental.standalone_push.sha==.ci.sha and
        .ci.sha==$state.forge.ci.sha and (.ci.sha | test("^[0-9a-f]{40}$"))
     else true end))); "missing or inconsistent CI push") |
require((if $state.forge.supplemental | has("revocation") then
            .rounds.A.state.forge.supplemental.revocation.passed==true and
            $db.pushes==(if $ci_push then 82 else 81 end) and $db.queues.measured==3
         else ($ci_push | not) and $db.pushes==79 and ($db.queues.measured==2 or $db.queues.measured==3) end);
        "incomplete push history or repository measurements") |
require($out.ci.complete==true and $out.ci.single_checkpoint==true and
        $out.ci.verified_via_api==true and $out.ci.supplemented==0 and
        $out.ci.pipelines==22 and $out.ci.jobs==44 and $out.ci.indexes_preserved==22 and
        $db.ci.entries==22 and $db.ci.denied==2 and
        ([$out.ci,$db.ci]|all(.traces==44 and .archives==22)); "incomplete CI history") |
require(([$fence.ready,$fence.retry,$fence.schedule]|all(type=="number" and .>=0 and .==floor)) and
        $queues.ready==$fence.ready and $queues.mail_retries_held==$fence.retry and
        $queues.scheduled==$fence.schedule and
        $queues.unique_ids==($fence.ready+$fence.retry+$fence.schedule) and
        ([$db.queues|.hooks,.acknowledged,.mail_held]|all(.==1)); "queue count differs from checkpoint") |
require($db.registry==$out.registry and $db.registry.complete==true and
        $db.registry.reporter_publish=={generic:403,oci:401} and
        $db.registry.outsider_read=={generic:404,oci:401} and
        ($db.registry.inventory_sha256|test("^[0-9a-f]{64}$")) and
        ([$db.registry|.packages,.manifests,.configs,.layers]|all(.==102));
        "different registry contents or access decisions") |
{
  registry:($db.registry|{inventory_sha256,packages,manifests,configs,layers,reporter_publish,outsider_read}),
  ce_to_forge:($out|{source_schema, native_schema:.links.schema, events,grants,ssh_keys,protected_branches,
    ci:(.ci|{traces,archives,indexes_preserved,supplemented,unarchived}),
    queues:(.ci.queues|{ready,scheduled,mail_retries_held,unique_ids})}),
  forge_to_ce:($db|{projects,issues,transitions,grants,pushes, restart_ms:$back.restart_ms,
    ci:(.ci|{traces,archives,entries,denied}), queues:(.queues|{hooks,acknowledged,measured,mail_held})})
}
