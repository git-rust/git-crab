"""Review T02 repository, upload and badge observations against exact F01 routes."""
import argparse
from collections import Counter
import os
from pathlib import Path
import re
import subprocess
import sys

import coverage_audit
import inventory
import ledger
import rest
import rest_trigger_jobs as triggers
import rest_badges as badges
import rest_labels as labels
import rest_milestones as milestones
import rest_boards as boards
import rest_group_members as group_members
import rest_transfer_locations as locations
import rest_hierarchy as hierarchy
import rest_integrations as integrations
import rest_variables as variables
import rest_snippet_notes as conversations
import rest_templates as templates
import rest_work_items as items
import rest_deployment_windows as delivery
import rest_merge_actions as actions
import rest_commit_actions as writes
import rest_nuget as nuget
import rest_terraform as modules
import rest_pypi as pypi
import rest_helm as helm
import rest_composer as composer
import rest_conan as conan
import rest_archive as archive
import rest_artifacts as artifacts
import rest_pipeline_reports as reports
import rest_resource_groups as queues
import rest_job_transitions as attempts
import rest_artifact_cleanup as cleanup
import rest_maven as maven
import rest_npm as npm
import rest_approvals as approvals
import rest_protections as protections
import rest_drafts as drafts
import rest_group_issues as indexes
import rest_subscriptions as subscriptions
import rest_discussions as threads
import rest_issuable_awards as reactions
import rest_issuable_time as times
import rest_feature_audiences as audiences
import rest_registry_rules as rules
import rest_integration_validation as validation
import rest_snippets as snippets
import rest_schedules as schedules
import rest_client
import rest_file_head as heads
import rest_signatures as refs
import rest_statuses as statuses
import rest_tags
import rest_uploads as uploads
import selector_inventory
import ui_bindings

PLAN = "3853037368309b12fe2985b207049c639574113ecd7a6a27ba51e09a2c8dc292"
UNSIGNED = "cb3b3eee8029c6243b0d12c7c6557987e67faf2052ef11a1d8745da676a1fbee"
FILE_HEAD = "b2e4941316211e9b8fcbd9c7f1d6f785997fb33f9d09eaa9478a3782597e8200"
STATUSES = "7a26f4a6a2bbe366b0fdf06dc7386f6d84c8f85f664baf7d6dd7287389b63ba9"
DELIVERY = "6b18b6ac243a1249c148a88a5700a15a8b4dd8f616ee874ccf642e005d0c7842"
ACTIONS = "c29d8cfa45abce7684a793ce49fbb5ccae6e14708e7ac3fe4cbde606b9fea696"
WRITES = "b34e3576291beafa91d684943ee251a07e5a2954f18842b2a144d6fc0111c95d"
NUGET = "846faf529ae1db8bbf2aa8c2a50e3cb1beccbd05357d3cc480819fbe68496cbe"
TERRAFORM = "211955e9df01b46f942b3e2c21b7fb81965e6ffd4a66d0c7e66611dc11e1c1b9"
PYPI = "fc06ac6d04d78e3da08b3909438b2699423475597e148e4f131b390b9ce0c7b2"
HELM = "4f49647ddfba4529232f93b529be160dad85dae9087a849f3994a49eb1c4374a"
COMPOSER = "d5c64e507ef145ce5872937da72c881987478c3b70890fa4e4612b93f1ceb3d4"
CONAN = "2e2b521939d500d540df5d758e5c93177d56cdb0bb8a2267dfdfa03b0d2114c0"
CLEANUP = "813d35316ff3e933fe78267dbac8beaf8dee1c8bdf9cd409979568b02e2862ac"
ATTEMPTS = "1fb420b85679237c4eef0e2f2e2f1d723c2d7d64ef2fdaf7d5467eff5a56ff8e"
QUEUES = "2971829c939c533742c596395cc5474085f5baa17d25746879cdfe51147a48f3"
REPORTS = "277bf68ba68a09048052a16fc1066c764e6645a2b6755079e4c9dd19194631f6"
ARTIFACTS = "80d61e7affcc1a291766362c5e7c03a80972a3c0e5a88aa9b44463e8d1fedbb3"
ARCHIVE = "69aa0bc315f89112901e9e3e8508d2efd974184d5c1e34a16a573a99c67f7f36"
MAVEN = "13ac69bce33cda47d18fd445a4e24bc0ec5dd95649f3f0130fdfff3f6914dca9"
NPM = "c39d634e1b0eed19463771646020d9795a7b7575694160ac80a42237dd050c4d"
APPROVALS = "bc541fb302198dee3846db9b448ae3d97fe3801f2d2c821e475bd684309461cf"
PROTECTIONS = "c2cc76626eed42115a01ca3c7c36862bb7c5d785c488c7d5ab977ee88151f2f9"
DRAFTS = "b3fe9aa888e9f6eeb760ad4113181fac9081227a7b46a32ce80b7a54a7fab896"
INDEXES = "6aba2d6ee55e5e7cde96fff072240334d2dea3dd4a9969246130d4484e81aed8"
SUBSCRIPTIONS = "ef514b7c5b36df4dc6141b78fb90185c916377270a670a98faa4c62c70208465"
DISCUSSIONS = "c58d4ce5fcf9dbcd9e37b124aad27262e1ca4785bc3c7a82e6256c7a70aab0cb"
ISSUABLE_AWARDS = "f40bfe6ecbf41d9a827c5374b3553d39cdcc141737c98fedef25819d283281ed"
ISSUABLE_TIME = "fc6452068474370329554728f536cee1d77cf2a65be63c63b695b07ac34f4c9e"
AUDIENCES = "d104553efda82ccf91f878275ac92bb5861c57871a981eb3454fa7aaddea4326"
REGISTRY_RULES = "2207a722b6935b4537d0cf472618271ee6311d1829cf0d588e065091c72c9d80"
VALIDATION = "89ec8403321052c608846cb85283fc461566d0cf75fd536c8072592e16d48472"
WORK_ITEMS = "23ecf2de936f51565dfee3bfa7ce9aa0184b80eae42971c52f67e2dd3cc5ef67"
TEMPLATES = "62a0d34546eff8ff928df2923ce75c622cba83b4cedd59689187f71ae8522ffb"
SNIPPET_NOTES = "679aace48515e375bec5e1c8e4a408625cf49a6c675a40e06499271eb773f636"
SNIPPETS = "42cddd3041ea166af40b443c9d43826bb198f11472754a57f03cf816874ae917"
VARIABLES = "2bd13488f8cb95731058349de390b2ac6429f1b5b8d7124b2935876197e0eed6"
INTEGRATIONS = "9c176ff1301a35befcee3b564f6ccad6a212fa745b4661c2387018295e320918"
SCHEDULES = "d5de072ede127fa517c3de9c22ec9f8d7c1e1de6ce6ac2284e7b9962581a1324"
TRANSFER_LOCATIONS = "bbe13538de6f44e66c35890d93b4536b868bbbd44e6a273a23f1982ffed4b9e5"
GROUP_MEMBERS = "9fdb07dbb186b1f0bbbd119b5c6b9d180bde9e062132fa0fa12582fc36a7198e"
HIERARCHY = "36bc0d8cd221025c71c949493c161cefe5191d561b0800a9aeeedbd1f65d06a8"
BOARDS = "2c0fe6902f09b38dbb68d6167ea9cc879b4947c0b342a774840822de0ac79ebf"
MILESTONES = "70f241181803d297a03db99ef32c3485d48945d1a61a5ef687ace0f0d5b32dbf"
LABELS = "13f1ef5d990367a24132ec52c685d1540e95823f47fbf3a14afd5fdeae7ebb29"
TRIGGERS = "41b029e4703e8c512113d78c4466fa69ba594af0ee1c6f2e3a99259b50ae3440"
BADGES = "e1fd2d91c63bc176578a5a0fdae9c4e6ad0a346335a083361e38f439ed84f79d"
GROUP_UPLOADS = "745995f73ccd74909546dc893aea6134cae0db290fd7a5da5f35bf3e678ef454"
UPLOADS = "8e43902ddd90a82285979fa46a0f26f913f55e3dbc738e42c98f2869107654b5"
FIXTURE = "private-five-tags"
SLUGS = {**triggers.ROUTES, rest_tags.ROUTE: "tags", statuses.ROUTE: "statuses",
         **{k: "signature." + v for k, v in refs.ROUTES.items()},
         **{k: "metadata." + v for k, v in heads.ROUTES.items()}}
ROLES = ("reporter", "outsider", "anonymous")
BATCHES = ("initial", "reloaded")


def attempt(row, request):
    ledger.fields(row, ("id", "role", "route", "step", "status", "differences"))
    ledger.require(row["id"] == rest_tags.ROUTE and all(row[key] == request[key] for key in ("step", "route", "role")),
                   "unexpected tag selector")
    status = row["status"]
    ledger.require(type(status) is int and 200 <= status <= 599, "wrong status")
    denied = request["role"] != "reporter"
    differences = row["differences"]
    ledger.require(isinstance(differences, list) and len(set(differences)) == len(differences)
                   and ("status" in differences) == (status != (404 if denied else 200)), "wrong status difference")
    order = ["status", "content-type", *sorted(rest_client.CONTRACT_HEADERS - {"content-type"})]
    order.extend(["denied"] if denied else ["body", "names", "identity"])
    ledger.require(differences == [key for key in order if key in differences]
                   and not ("body" in differences and {"names", "identity"}.intersection(differences)),
                   "unexpected tag comparison")


def route_gaps(links):
    """Keep failures on individual role cases visible when summarizing a route."""
    gaps = {}
    for row in links:
        if row["differences"]:
            cases = gaps.setdefault(row["route"], {}).setdefault(row["phase"], {})
            cases.setdefault(row["case_id"], []).append(row["step"])
    return gaps


def resource_cases(data, mode, routes, domain, fixture, state, schedule, project):
    """A resource write schedule ends with the reads repeated after restart."""
    ledger.require(type(data["format_version"]) is int and data["format_version"] == 1
                   and data["mode"] == mode and data["routes"] == list(routes)
                   and re.fullmatch(r"17\.[0-9]+", data["postgres"]) and type(data["unchanged"]) is bool,
                   "unexpected resource capture")
    cases, links = {}, []
    for phase in ("initial", "reloaded"):
        batch = data[phase]
        ledger.require(isinstance(batch, list), "missing resource requests")
        for index, (req, row) in enumerate(zip(schedule(phase == "reloaded"), batch, strict=True)):
            ledger.require(ledger.encode(row) == ledger.encode(project(req, row)),
                           "changed resource selector or projection")
            route, role = req["id"], req["role"]
            key = f"t02.{routes[route]}.{role}"
            owner = domain[route] if isinstance(domain, dict) else domain
            case = cases.setdefault(key, dict(case_id=key, domain=owner, config=fixture, role=role,
                                              data_state=state, client="rest-v4", driver="contract",
                                              legs=list(ledger.LEGS), steps=[]))
            step = phase+"."+req["step"]
            read = route.startswith("GET ") or req.get("read") is True
            kind = "readback" if phase == "reloaded" else "read" if read else "write"
            case["steps"].append(dict(id=step, kind=kind))
            links.append(dict(case_id=key, phase=phase, index=index, step=step, route=route,
                              expected=req["expected"], status=row["status"], differences=row["differences"]))
    if data["unchanged"]:
        ledger.require(ledger.encode(data["initial"][-len(data["reloaded"]):]) == ledger.encode(data["reloaded"]),
                       "changed resource replay")
    failed = any(row["differences"] for row in links) or not data["unchanged"]
    ledger.require(data["outcome"] == ("difference" if failed else "local_match"), "changed resource verdict")
    return list(cases.values()), links


def replay(data, source, binary, driver, *, unsigned=False, file_head=False, commit_statuses=False,
           markdown_uploads=False, group_uploads=False, trigger_scope=False, badge_scope=False, label_scope=False,
           milestone_scope=False, board_scope=False, schedule_scope=False, integration_scope=False,
           hierarchy_scope=False, member_scope=False, location_scope=False,
           variable_scope=False, snippet_scope=False, note_scope=False, template_scope=False, work_scope=False, validation_scope=False,
           rule_scope=False, audience_scope=False, time_scope=False, delivery_scope=False, award_scope=False, thread_scope=False, protection_scope=False, subscription_scope=False, nuget_scope=False, terraform_scope=False, pypi_scope=False, helm_scope=False, composer_scope=False, conan_scope=False, maven_scope=False, archive_scope=False, artifact_scope=False, report_scope=False, queue_scope=False, attempt_scope=False, cleanup_scope=False, npm_scope=False, approval_scope=False, write_scope=False, action_scope=False, draft_scope=False, index_scope=False):
    ledger.require(sum((unsigned, file_head, commit_statuses, markdown_uploads, group_uploads, badge_scope,
                        trigger_scope,
                        label_scope, milestone_scope, board_scope, schedule_scope, integration_scope, variable_scope, snippet_scope,
                        hierarchy_scope, member_scope, location_scope,
                        note_scope, template_scope, work_scope, validation_scope, rule_scope, audience_scope, time_scope, delivery_scope, award_scope, thread_scope, protection_scope, subscription_scope, nuget_scope, terraform_scope, pypi_scope, helm_scope, composer_scope, conan_scope, maven_scope, archive_scope, artifact_scope, report_scope, queue_scope, attempt_scope, cleanup_scope, npm_scope, approval_scope, write_scope, action_scope, draft_scope, index_scope)) <= 1,
                   "mixed T02 plans")
    pins = selector_inventory.pins("rest", data)
    ledger.require(pins == dict(driver_sha=driver, source_sha_declared=source, binary_sha256=binary),
                   "different T02 build")
    ledger.fields(data, "mode stage outcome routes ce_sha paired behavioral_passes blocked_legs source_sha_declared "
                  "binary_sha256 driver_sha driver_dirty postgres commit initial reloaded unchanged format_version "
                  "request_plan_sha256".split())
    ledger.hexadecimal(data["commit"], 40)
    if location_scope:
        ledger.require(data["request_plan_sha256"] == locations.digest() == TRANSFER_LOCATIONS, "wrong transfer plan")
        return resource_cases(data, locations.MODE, locations.ROUTES, "W02", locations.FIXTURE,
                              locations.STATE, locations.requests, locations.replay)
    if member_scope:
        ledger.require(data["request_plan_sha256"] == group_members.digest() == GROUP_MEMBERS, "wrong membership plan")
        return resource_cases(data, group_members.MODE, group_members.ROUTES, "W02", group_members.FIXTURE,
                              group_members.STATE, group_members.requests, group_members.replay)
    if hierarchy_scope:
        ledger.require(data["request_plan_sha256"] == hierarchy.digest() == HIERARCHY, "wrong hierarchy plan")
        return resource_cases(data, hierarchy.MODE, hierarchy.ROUTES, "W02", hierarchy.FIXTURE,
                              hierarchy.STATE, hierarchy.requests, hierarchy.replay)
    if (milestone_scope or board_scope or schedule_scope or integration_scope or variable_scope or snippet_scope
            or note_scope or template_scope or work_scope or validation_scope or rule_scope or audience_scope or time_scope or delivery_scope or award_scope or thread_scope or protection_scope or subscription_scope or nuget_scope or terraform_scope or pypi_scope or helm_scope or composer_scope or conan_scope or maven_scope or archive_scope or artifact_scope or report_scope or queue_scope or attempt_scope or cleanup_scope or npm_scope or approval_scope or write_scope or action_scope or draft_scope or index_scope):
        if delivery_scope:
            ledger.require(data["request_plan_sha256"] == delivery.digest() == DELIVERY, "wrong delivery plan")
            return resource_cases(data, delivery.MODE, delivery.ROUTES, delivery.DOMAINS, delivery.FIXTURE,
                                  delivery.STATE, delivery.requests, lambda req, r: delivery.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"], r["schema_ok"]))
        elif action_scope:
            ledger.require(data["request_plan_sha256"] == actions.digest() == ACTIONS, "wrong action plan")
            return resource_cases(data, actions.MODE, actions.ROUTES, "W05", actions.FIXTURE,
                                  actions.STATE, actions.requests, lambda req, r: actions.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["refs_ok"], r["alternate_ok"], r["settled_ok"]))
        elif write_scope:
            ledger.require(data["request_plan_sha256"] == writes.digest() == WRITES, "wrong write plan")
            return resource_cases(data, writes.MODE, writes.ROUTES, "W03", writes.FIXTURE,
                                  writes.STATE, writes.requests, lambda req, r: writes.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["refs_ok"], r["alternate_ok"], r["sections"]))
        elif nuget_scope:
            ledger.require(data["request_plan_sha256"] == nuget.digest() == NUGET, "wrong nuget plan")
            return resource_cases(data, nuget.MODE, nuget.ROUTES, "W08", nuget.FIXTURE,
                                  nuget.STATE, nuget.requests, lambda req, r: nuget.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["conditional_ok"]))
        elif terraform_scope:
            ledger.require(data["request_plan_sha256"] == modules.digest() == TERRAFORM, "wrong Terraform plan")
            return resource_cases(data, modules.MODE, modules.ROUTES, "W08", modules.FIXTURE,
                                  modules.STATE, modules.requests, lambda req, r: modules.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["versions_ok"]))
        elif pypi_scope:
            ledger.require(data["request_plan_sha256"] == pypi.digest() == PYPI, "wrong PyPI plan")
            return resource_cases(data, pypi.MODE, pypi.ROUTES, "W08", pypi.FIXTURE,
                                  pypi.STATE, pypi.requests, lambda req, r: pypi.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["conditional_ok"]))
        elif helm_scope:
            ledger.require(data["request_plan_sha256"] == helm.digest() == HELM, "wrong Helm plan")
            return resource_cases(data, helm.MODE, helm.ROUTES, "W08", helm.FIXTURE,
                                  helm.STATE, helm.requests, lambda req, r: helm.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["order_ok"]))
        elif composer_scope:
            ledger.require(data["request_plan_sha256"] == composer.digest() == COMPOSER, "wrong Composer plan")
            return resource_cases(data, composer.MODE, composer.ROUTES, "W08", composer.FIXTURE,
                                  composer.STATE, composer.requests, lambda req, r: composer.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["state_ok"],
                                      r["integrity_ok"], r["source_ok"], r["layout_ok"]))
        elif conan_scope:
            ledger.require(data["request_plan_sha256"] == conan.digest() == CONAN, "wrong Conan plan")
            return resource_cases(data, conan.MODE, conan.ROUTES, "W08", conan.FIXTURE,
                                  conan.STATE, conan.requests, lambda req, r: conan.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["file_ok"], r["ready_ok"]))
        elif cleanup_scope:
            ledger.require(data["request_plan_sha256"] == cleanup.digest() == CLEANUP, "wrong cleanup plan")
            return resource_cases(data, cleanup.MODE, cleanup.ROUTES, "W07R", cleanup.FIXTURE,
                                  cleanup.STATE, cleanup.requests, lambda req, r: cleanup.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["selection_ok"], r["persisted_ok"], r["envelope_ok"]))
        elif attempt_scope:
            ledger.require(data["request_plan_sha256"] == attempts.digest() == ATTEMPTS, "wrong job action plan")
            return resource_cases(data, attempts.MODE, attempts.ROUTES, attempts.DOMAINS, attempts.FIXTURE,
                                  attempts.STATE, attempts.requests, lambda req, r: attempts.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["selection_ok"], r["history_ok"], r["actor_ok"]))
        elif queue_scope:
            ledger.require(data["request_plan_sha256"] == queues.digest() == QUEUES, "wrong resource group plan")
            return resource_cases(data, queues.MODE, queues.ROUTES, queues.DOMAINS, queues.FIXTURE,
                                  queues.STATE, queues.requests, lambda req, r: queues.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["selection_ok"], r["state_ok"], r["persisted_ok"],
                                      r["navigation_ok"]))
        elif report_scope:
            ledger.require(data["request_plan_sha256"] == reports.digest() == REPORTS, "wrong pipeline report plan")
            return resource_cases(data, reports.MODE, reports.ROUTES, "W07", reports.FIXTURE,
                                  reports.STATE, reports.requests, lambda req, r: reports.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["selection_ok"], r["consistency_ok"]))
        elif artifact_scope:
            ledger.require(data["request_plan_sha256"] == artifacts.digest() == ARTIFACTS, "wrong job artifact plan")
            return resource_cases(data, artifacts.MODE, artifacts.ROUTES, "W07R", artifacts.FIXTURE,
                                  artifacts.STATE, artifacts.requests, lambda req, r: artifacts.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["etag_ok"], r["filename_ok"], r["transfer_ok"]))
        elif archive_scope:
            ledger.require(data["request_plan_sha256"] == archive.digest() == ARCHIVE, "wrong archive plan")
            return resource_cases(data, archive.MODE, archive.ROUTES, "W03", archive.FIXTURE,
                                  archive.STATE, archive.requests, lambda req, r: archive.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["commit_ok"], r["filename_ok"], r["cache_ok"],
                                      r["etag_ok"], r["variant_ok"], r["transfer_ok"], r["condition_ok"]))
        elif maven_scope:
            ledger.require(data["request_plan_sha256"] == maven.digest() == MAVEN, "wrong Maven plan")
            result = resource_cases(data, maven.MODE, maven.ROUTES, "W08", maven.FIXTURE,
                                    maven.STATE, maven.requests, lambda req, r: maven.project(
                                        req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                        r["schema_ok"], r["protocol_ok"], r["alternate_ok"], r["resolution_ok"],
                                        r["assembly_ok"]))
            for phase in ("initial", "reloaded"):
                maven.check_assembly(data[phase])
            return result
        elif npm_scope:
            ledger.require(data["request_plan_sha256"] == npm.digest() == NPM, "wrong npm plan")
            return resource_cases(data, npm.MODE, npm.ROUTES, "W08", npm.FIXTURE,
                                  npm.STATE, npm.requests, lambda req, r: npm.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["exact_ok"], r["alternate_ok"]))
        elif approval_scope:
            ledger.require(data["request_plan_sha256"] == approvals.digest() == APPROVALS, "wrong approval plan")
            return resource_cases(data, approvals.MODE, approvals.ROUTES, "W05", approvals.FIXTURE,
                                  approvals.STATE, approvals.requests, lambda req, r: approvals.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["refs_ok"], r["alternate_ok"]))
        elif protection_scope:
            ledger.require(data["request_plan_sha256"] == protections.digest() == PROTECTIONS, "wrong protection plan")
            return resource_cases(data, protections.MODE, protections.ROUTES, "W03", protections.FIXTURE,
                                  protections.STATE, protections.requests, lambda req, r: protections.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["refs_ok"], r["alternate_ok"]))
        elif draft_scope:
            ledger.require(data["request_plan_sha256"] == drafts.digest() == DRAFTS, "wrong draft plan")
            return resource_cases(data, drafts.MODE, drafts.ROUTES, drafts.DOMAINS, drafts.FIXTURE,
                                  drafts.STATE, drafts.requests, lambda req, r: drafts.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["alternate_ok"], r["threads_ok"]))
        elif index_scope:
            ledger.require(data["request_plan_sha256"] == indexes.digest() == INDEXES, "wrong index plan")
            return resource_cases(data, indexes.MODE, indexes.ROUTES, indexes.DOMAINS, indexes.FIXTURE,
                                  indexes.STATE, indexes.requests, lambda req, r: indexes.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["alternate_ok"]))
        elif subscription_scope:
            ledger.require(data["request_plan_sha256"] == subscriptions.digest() == SUBSCRIPTIONS, "wrong subscription plan")
            return resource_cases(data, subscriptions.MODE, subscriptions.ROUTES, subscriptions.DOMAINS, subscriptions.FIXTURE,
                                  subscriptions.STATE, subscriptions.requests, lambda req, r: subscriptions.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["alternate_ok"]))
        elif thread_scope:
            ledger.require(data["request_plan_sha256"] == threads.digest() == DISCUSSIONS, "wrong discussion plan")
            return resource_cases(data, threads.MODE, threads.ROUTES, threads.DOMAINS, threads.FIXTURE,
                                  threads.STATE, threads.requests, lambda req, r: threads.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["alternate_ok"]))
        elif award_scope:
            ledger.require(data["request_plan_sha256"] == reactions.digest() == ISSUABLE_AWARDS, "wrong award plan")
            return resource_cases(data, reactions.MODE, reactions.ROUTES, reactions.DOMAINS, reactions.FIXTURE,
                                  reactions.STATE, reactions.requests, lambda req, r: reactions.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["alternate_ok"]))
        elif time_scope:
            ledger.require(data["request_plan_sha256"] == times.digest() == ISSUABLE_TIME, "wrong time plan")
            return resource_cases(data, times.MODE, times.ROUTES, times.DOMAINS, times.FIXTURE,
                                  times.STATE, times.requests, lambda req, r: times.project(
                                      req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                      r["schema_ok"], r["parent_ok"]))
        elif audience_scope:
            module, pin, domains = audiences, AUDIENCES, audiences.DOMAINS
        elif rule_scope:
            module, pin, domains = rules, REGISTRY_RULES, rules.DOMAINS
        elif validation_scope:
            module, pin, domains = validation, VALIDATION, validation.DOMAINS
        elif work_scope:
            module, pin, domains = items, WORK_ITEMS, items.DOMAINS
        elif template_scope:
            module, pin, domains = templates, TEMPLATES, templates.DOMAINS
        elif note_scope:
            module, pin, domains = conversations, SNIPPET_NOTES, "W06"
        elif snippet_scope:
            module, pin, domains = snippets, SNIPPETS, "W06"
        elif variable_scope:
            module, pin, domains = variables, VARIABLES, variables.DOMAINS
        elif integration_scope:
            module, pin, domains = integrations, INTEGRATIONS, integrations.DOMAINS
        elif schedule_scope:
            module, pin, domains = schedules, SCHEDULES, "W07"
        elif board_scope:
            module, pin, domains = boards, BOARDS, "W04"
        else:
            module, pin, domains = milestones, MILESTONES, milestones.DOMAINS
        ledger.require(data["request_plan_sha256"] == module.digest() == pin, "wrong resource plan")
        return resource_cases(data, module.MODE, module.ROUTES, domains, module.FIXTURE,
                              module.STATE, module.requests, lambda req, r: module.project(
                                  req, r["status"], r["media_ok"], r["headers"], r["body_ok"], r["schema_ok"]))
    if trigger_scope:
        ledger.require(data["request_plan_sha256"] == triggers.digest() == TRIGGERS, "wrong trigger job plan")
        return resource_cases(data, triggers.MODE, triggers.ROUTES, "W07R", triggers.FIXTURE,
                              triggers.STATE, triggers.requests, lambda req, r: triggers.project(
                                  req, r["status"], r["media_ok"], r["headers"], r["body_ok"],
                                  r["schema_ok"], r["selection_ok"], r["fields_ok"], r["navigation_ok"], r["error_ok"]))
    if badge_scope or label_scope:
        resource, pin, domain = (badges, BADGES, "W02") if badge_scope else (labels, LABELS, "W04")
        ledger.require(data["request_plan_sha256"] == resource.digest() == pin, "wrong resource plan")
        return resource_cases(data, resource.MODE, resource.ROUTES, domain, resource.FIXTURE, resource.STATE,
                              resource.requests, lambda req, r: resource.project(
                                  req, r["status"], r["media_ok"], r["headers"], r["body_ok"]))
    if markdown_uploads or group_uploads:
        pin = GROUP_UPLOADS if group_uploads else UPLOADS
        ledger.require(data["request_plan_sha256"] == uploads.digest(group=group_uploads) == pin, "wrong upload plan")
        if group_uploads:
            mode, routes, fixture = uploads.GROUP_MODE, uploads.GROUP_ROUTES, uploads.GROUP_FIXTURE
        else:
            mode, routes, fixture = uploads.MODE, uploads.ROUTES, uploads.FIXTURE
        return resource_cases(data, mode, {k: "markdown."+v for k, v in routes.items()}, "W06", fixture, uploads.STATE,
                              lambda reloaded: uploads.requests(reloaded, group=group_uploads),
                              lambda req, r: uploads.project(req, r["status"], r["media_ok"], r["body_ok"]))
    if commit_statuses:
        mode, routes, state = statuses.MODE, [statuses.ROUTE], statuses.STATE
        planned = list(statuses.requests(1, data["commit"], 1))
        check, size = statuses.attempt, 34
        ledger.require(data["request_plan_sha256"] == statuses.digest() == STATUSES, "wrong status plan")
    elif file_head:
        mode, routes, state = heads.MODE, list(heads.ROUTES), heads.STATE
        planned = list(heads.requests(1, data["commit"]))
        check, size = heads.attempt, 28
        ledger.require(data["request_plan_sha256"] == heads.digest() == FILE_HEAD, "wrong file HEAD plan")
    elif unsigned:
        check, size = refs.attempt, 30
        mode, routes, state = refs.MODE, list(refs.ROUTES), refs.STATE
        planned = list(refs.requests(1, data["commit"]))
        ledger.require(data["request_plan_sha256"] == refs.digest() == UNSIGNED, "wrong signature plan")
    else:
        check, size = attempt, 24
        mode, routes, state = "single_engine_tag_pages", [rest_tags.ROUTE], "lightweight-tags"
        planned = list(rest_tags.requests(1))
        ledger.require(data["request_plan_sha256"] == rest_tags.digest() == PLAN, "wrong tag plan")
    ledger.require(type(data["format_version"]) is int and data["format_version"] == 1
                   and data["mode"] == mode and data["routes"] == routes
                   and re.fullmatch(r"17\.[0-9]+", data["postgres"]) and type(data["unchanged"]) is bool,
                   "unexpected T02 capture")
    fixture = statuses.FIXTURE if commit_statuses else heads.FIXTURE if file_head else FIXTURE
    links, cases = [], {}
    for phase in BATCHES:
        batch = data[phase]
        ledger.require(isinstance(batch, list) and len(batch) == len(planned) == size,
                       "missing T02 calls")
        for index, (request, row) in enumerate(zip(planned, batch, strict=True)):
            check(row, request)
            slug = SLUGS[row["id"]]
            name = f"t02.{slug}.{row['route']}.{row['role']}"
            case = cases.setdefault(name, dict(case_id=name, domain="W03", config=fixture, role=row["role"],
                                               data_state=state, client="rest-v4", driver="contract",
                                               legs=list(ledger.LEGS), steps=[]))
            step = phase + "." + row["step"]
            case["steps"].append(dict(id=step, kind="read" if phase == "initial" else "readback"))
            links.append(dict(case_id=name, step=step, phase=phase, index=index,
                              status=row["status"], differences=row["differences"]))
            if commit_statuses:
                links[-1].update(route=row["id"], expected=request["expected"], body_ok=row["body_ok"])
            elif file_head:
                links[-1].update(route=row["id"], expected=request["expected"], metadata=row["metadata"])
            elif unsigned:
                links[-1].update(route=row["id"], expected=request["expected"], observed=row["envelope"])
    if data["unchanged"]:
        ledger.require(ledger.encode(data["initial"]) == ledger.encode(data["reloaded"]), "changed T02 replay")
    failed = any(row["differences"] for row in links) or not data["unchanged"]
    ledger.require(data["outcome"] == ("difference" if failed else "local_match"), "changed T02 verdict")
    return list(cases.values()), links


def bind(row, cases, route=rest_tags.ROUTE):
    resource = route in uploads.ALIASES or any(route in m.ROUTES for m in (badges, labels, milestones, boards, hierarchy, group_members, locations, schedules, integrations, variables, snippets, conversations, templates, items, validation, rules, audiences, times, delivery, reactions, threads, protections, subscriptions, nuget, modules, pypi, helm, composer, conan, maven, archive, artifacts, reports, queues, attempts, cleanup, npm, approvals, drafts, indexes, actions, writes))
    ledger.require(route in SLUGS or resource, "unknown route")
    domain, roles = "W03", list(ROLES)
    if resource or route in triggers.ROUTES:
        if route in triggers.ROUTES:
            fixture, state, domain = triggers.FIXTURE, triggers.STATE, "W07R"
            plan = triggers.requests(False)
            slug = triggers.ROUTES[route]
        elif route in delivery.ROUTES:
            fixture, state, domain = delivery.FIXTURE, delivery.STATE, delivery.DOMAINS[route]
            plan = delivery.requests(False)
            slug = delivery.ROUTES[route]
        elif route in actions.ROUTES:
            fixture, state, domain = actions.FIXTURE, actions.STATE, "W05"
            plan = actions.requests(False)
            slug = actions.ROUTES[route]
        elif route in writes.ROUTES:
            fixture, state, domain = writes.FIXTURE, writes.STATE, "W03"
            plan = writes.requests(False)
            slug = writes.ROUTES[route]
        elif route in nuget.ROUTES:
            fixture, state, domain = nuget.FIXTURE, nuget.STATE, "W08"
            plan = nuget.requests(False)
            slug = nuget.ROUTES[route]
        elif route in modules.ROUTES:
            fixture, state, domain = modules.FIXTURE, modules.STATE, "W08"
            plan = modules.requests(False)
            slug = modules.ROUTES[route]
        elif route in pypi.ROUTES:
            fixture, state, domain = pypi.FIXTURE, pypi.STATE, "W08"
            plan = pypi.requests(False)
            slug = pypi.ROUTES[route]
        elif route in helm.ROUTES:
            fixture, state, domain = helm.FIXTURE, helm.STATE, "W08"
            plan = helm.requests(False)
            slug = helm.ROUTES[route]
        elif route in composer.ROUTES:
            fixture, state, domain = composer.FIXTURE, composer.STATE, "W08"
            plan = composer.requests(False)
            slug = composer.ROUTES[route]
        elif route in conan.ROUTES:
            fixture, state, domain = conan.FIXTURE, conan.STATE, "W08"
            plan = conan.requests(False)
            slug = conan.ROUTES[route]
        elif route in cleanup.ROUTES:
            fixture, state, domain = cleanup.FIXTURE, cleanup.STATE, "W07R"
            plan = cleanup.requests(False)
            slug = cleanup.ROUTES[route]
        elif route in attempts.ROUTES:
            fixture, state, domain = attempts.FIXTURE, attempts.STATE, attempts.DOMAINS[route]
            plan = attempts.requests(False)
            slug = attempts.ROUTES[route]
        elif route in queues.ROUTES:
            fixture, state, domain = queues.FIXTURE, queues.STATE, queues.DOMAINS[route]
            plan = queues.requests(False)
            slug = queues.ROUTES[route]
        elif route in reports.ROUTES:
            fixture, state, domain = reports.FIXTURE, reports.STATE, "W07"
            plan = reports.requests(False)
            slug = reports.ROUTES[route]
        elif route in artifacts.ROUTES:
            fixture, state, domain = artifacts.FIXTURE, artifacts.STATE, "W07R"
            plan = artifacts.requests(False)
            slug = artifacts.ROUTES[route]
        elif route in archive.ROUTES:
            fixture, state, domain = archive.FIXTURE, archive.STATE, "W03"
            plan = archive.requests(False)
            slug = archive.ROUTES[route]
        elif route in maven.ROUTES:
            fixture, state, domain = maven.FIXTURE, maven.STATE, "W08"
            plan = maven.requests(False)
            slug = maven.ROUTES[route]
        elif route in npm.ROUTES:
            fixture, state, domain = npm.FIXTURE, npm.STATE, "W08"
            plan = npm.requests(False)
            slug = npm.ROUTES[route]
        elif route in approvals.ROUTES:
            fixture, state, domain = approvals.FIXTURE, approvals.STATE, "W05"
            plan = approvals.requests(False)
            slug = approvals.ROUTES[route]
        elif route in protections.ROUTES:
            fixture, state, domain = protections.FIXTURE, protections.STATE, "W03"
            plan = protections.requests(False)
            slug = protections.ROUTES[route]
        elif route in drafts.ROUTES:
            fixture, state, domain = drafts.FIXTURE, drafts.STATE, drafts.DOMAINS[route]
            plan = drafts.requests(False)
            slug = drafts.ROUTES[route]
        elif route in indexes.ROUTES:
            fixture, state, domain = indexes.FIXTURE, indexes.STATE, indexes.DOMAINS[route]
            plan = indexes.requests(False)
            slug = indexes.ROUTES[route]
        elif route in subscriptions.ROUTES:
            fixture, state, domain = subscriptions.FIXTURE, subscriptions.STATE, subscriptions.DOMAINS[route]
            plan = subscriptions.requests(False)
            slug = subscriptions.ROUTES[route]
        elif route in threads.ROUTES:
            fixture, state, domain = threads.FIXTURE, threads.STATE, threads.DOMAINS[route]
            plan = threads.requests(False)
            slug = threads.ROUTES[route]
        elif route in reactions.ROUTES:
            fixture, state, domain = reactions.FIXTURE, reactions.STATE, reactions.DOMAINS[route]
            plan = reactions.requests(False)
            slug = reactions.ROUTES[route]
        elif route in times.ROUTES:
            fixture, state, domain = times.FIXTURE, times.STATE, times.DOMAINS[route]
            plan = times.requests(False)
            slug = times.ROUTES[route]
        elif route in audiences.ROUTES:
            fixture, state, domain = audiences.FIXTURE, audiences.STATE, audiences.DOMAINS[route]
            plan = audiences.requests(False)
            slug = audiences.ROUTES[route]
        elif route in rules.ROUTES:
            fixture, state, domain = rules.FIXTURE, rules.STATE, rules.DOMAINS[route]
            plan = rules.requests(False)
            slug = rules.ROUTES[route]
        elif route in validation.ROUTES:
            fixture, state, domain = validation.FIXTURE, validation.STATE, validation.DOMAINS[route]
            plan = validation.requests(False)
            slug = validation.ROUTES[route]
        elif route in items.ROUTES:
            fixture, state, domain = items.FIXTURE, items.STATE, items.DOMAINS[route]
            plan = items.requests(False)
            slug = items.ROUTES[route]
        elif route in templates.ROUTES:
            fixture, state, domain = templates.FIXTURE, templates.STATE, templates.DOMAINS[route]
            plan = templates.requests(False)
            slug = templates.ROUTES[route]
        elif route in conversations.ROUTES:
            fixture, state, domain = conversations.FIXTURE, conversations.STATE, "W06"
            plan = conversations.requests(False)
            slug = conversations.ROUTES[route]
        elif route in snippets.ROUTES:
            fixture, state, domain = snippets.FIXTURE, snippets.STATE, "W06"
            plan = snippets.requests(False)
            slug = snippets.ROUTES[route]
        elif route in variables.ROUTES:
            fixture, state, domain = variables.FIXTURE, variables.STATE, variables.DOMAINS[route]
            plan = variables.requests(False)
            slug = variables.ROUTES[route]
        elif route in integrations.ROUTES:
            fixture, state, domain = integrations.FIXTURE, integrations.STATE, integrations.DOMAINS[route]
            plan = integrations.requests(False)
            slug = integrations.ROUTES[route]
        elif route in schedules.ROUTES:
            fixture, state, domain = schedules.FIXTURE, schedules.STATE, "W07"
            plan = schedules.requests(False)
            slug = schedules.ROUTES[route]
        elif route in milestones.ROUTES:
            fixture, state, domain = milestones.FIXTURE, milestones.STATE, milestones.DOMAINS[route]
            plan = milestones.requests(False)
            slug = milestones.ROUTES[route]
        elif route in locations.ROUTES:
            fixture, state, domain = locations.FIXTURE, locations.STATE, "W02"
            plan = locations.requests(False)
            slug = locations.ROUTES[route]
        elif route in group_members.ROUTES:
            fixture, state, domain = group_members.FIXTURE, group_members.STATE, "W02"
            plan = group_members.requests(False)
            slug = group_members.ROUTES[route]
        elif route in hierarchy.ROUTES:
            fixture, state, domain = hierarchy.FIXTURE, hierarchy.STATE, "W02"
            plan = hierarchy.requests(False)
            slug = hierarchy.ROUTES[route]
        elif route in boards.ROUTES:
            fixture, state, domain = boards.FIXTURE, boards.STATE, "W04"
            plan = boards.requests(False)
            slug = boards.ROUTES[route]
        elif route in labels.ROUTES:
            fixture, state, domain = labels.FIXTURE, labels.STATE, "W04"
            plan = labels.requests(False)
            slug = labels.ROUTES[route]
        elif route in badges.ROUTES:
            fixture, state, domain = badges.FIXTURE, badges.STATE, "W02"
            plan = badges.requests(False)
            slug = badges.ROUTES[route]
        else:
            group = route in uploads.GROUP_ROUTES
            fixture = uploads.GROUP_FIXTURE if group else uploads.FIXTURE
            state, domain = uploads.STATE, "W06"
            plan = uploads.requests(False, group=group)
            slug = "markdown."+uploads.ALIASES[route]
        roles = sorted({req["role"] for req in plan if req["id"] == route})
        expected = {f"t02.{slug}.{role}" for role in roles}
        ledger.require(len(cases) == len(expected) and {c["case_id"] for c in cases} == expected
                       and all(c["case_id"] == f"t02.{slug}.{c['role']}" and c["domain"] == domain
                               and c["config"] == fixture and c["data_state"] == state for c in cases),
                       "wrong resource case group")
    elif route == statuses.ROUTE:
        fixture, state = statuses.FIXTURE, statuses.STATE
    elif route in heads.ROUTES:
        fixture, state = heads.FIXTURE, heads.STATE
    else:
        fixture, state = FIXTURE, refs.STATE if route in refs.ROUTES else "lightweight-tags"
    if route in (*refs.ROUTES, *heads.ROUTES, statuses.ROUTE):
        expected = {f"t02.{SLUGS[route]}.{address}.{role}" for role in ROLES for address in ("id", "path")}
        ledger.require(len(cases) == len(expected) and {c["case_id"] for c in cases} == expected
                       and all(c["config"] == fixture and c["data_state"] == state for c in cases),
                       "wrong route case group")
    ledger.require(row["kind"] == "rest" and row["id"] == route and row["domain"] == domain
                   and row["suite"] == "T02" and row["route_catalog"] == rest.CAPTURE
                   and row["disposition"] == "required" and row["exclusion"] is None
                   and row["required_legs"] == list(ledger.LEGS) and row["fixture"] is None
                   and all(row[key] == [] for key in ("clients", "roles", "data_states", "scenario_ids")),
                   "unexpected or previously bound T02 route")
    patch = dict(roles=roles, clients=["rest-v4"], data_states=[state], fixture=fixture,
                 scenario_ids=[case["case_id"] for case in cases])
    inventory.review(row, patch, {})
    return dict(kind="rest", id=route, **patch)


def run(args):
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source)), "private output")
    lock = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    ledger.require(lock["approved"] is False and ledger.encode(lock["behavioral_passes"]) == ledger.encode(0)
                   and not (args.scope / "inventory.jsonl").is_symlink()
                   and lock["inputs"][rest.CAPTURE] == rest.CAPTURE_SHA
                   and lock["inputs"]["e8-plan.tsv"] == inventory.PLAN, "wrong scope")
    for name in ("inventory.py", "ce_sources.py", "owners.py"):
        path = "tests/compat/benchmark/" + name
        ledger.require(ledger.digest(ledger.read_file(ledger.ROOT, path)) == lock["inputs"][path],
                       "different scope compiler")
    rest.check_ce(args.ce_source)
    if args.deployment_windows:
        delivery.check_ce(args.ce_source)
    elif args.merge_actions:
        actions.check_ce(args.ce_source)
    elif args.commit_actions:
        writes.check_ce(args.ce_source)
    elif args.nuget:
        nuget.check_ce(args.ce_source)
    elif args.terraform:
        modules.check_ce(args.ce_source)
    elif args.pypi:
        pypi.check_ce(args.ce_source)
    elif args.helm:
        helm.check_ce(args.ce_source)
    elif args.composer:
        composer.check_ce(args.ce_source)
    elif args.conan:
        conan.check_ce(args.ce_source)
    elif args.artifact_cleanup:
        cleanup.check_ce(args.ce_source)
    elif args.job_transitions:
        attempts.check_ce(args.ce_source)
    elif args.resource_groups:
        queues.check_ce(args.ce_source)
    elif args.pipeline_reports:
        reports.check_ce(args.ce_source)
    elif args.job_artifacts:
        artifacts.check_ce(args.ce_source)
    elif args.archive:
        archive.check_ce(args.ce_source)
    elif args.maven:
        maven.check_ce(args.ce_source)
    elif args.npm:
        npm.check_ce(args.ce_source)
    elif args.approvals:
        approvals.check_ce(args.ce_source)
    elif args.protections:
        protections.check_ce(args.ce_source)
    elif args.drafts:
        drafts.check_ce(args.ce_source)
    elif args.group_issues:
        indexes.check_ce(args.ce_source)
    elif args.subscriptions:
        subscriptions.check_ce(args.ce_source)
    elif args.discussions:
        threads.check_ce(args.ce_source)
    elif args.issuable_awards:
        reactions.check_ce(args.ce_source)
    elif args.issuable_time:
        times.check_ce(args.ce_source)
    elif args.feature_audiences:
        audiences.check_ce(args.ce_source)
    elif args.registry_rules:
        rules.check_ce(args.ce_source)
    elif args.integration_validation:
        validation.check_ce(args.ce_source)
    elif args.work_items:
        items.check_ce(args.ce_source)
    elif args.template_catalog:
        templates.check_ce(args.ce_source)
    elif args.snippet_notes:
        conversations.check_ce(args.ce_source)
    elif args.snippet_files:
        snippets.check_ce(args.ce_source)
    elif args.ci_variables:
        variables.check_ce(args.ce_source)
    elif args.task_integrations:
        integrations.check_ce(args.ce_source)
    elif args.schedules:
        schedules.check_ce(args.ce_source)
    elif args.transfer_locations:
        locations.check_ce(args.ce_source)
    elif args.group_members:
        group_members.check_ce(args.ce_source)
    elif args.group_hierarchy:
        hierarchy.check_ce(args.ce_source)
    elif args.boards:
        boards.check_ce(args.ce_source)
    elif args.milestones:
        milestones.check_ce(args.ce_source)
    elif args.labels:
        labels.check_ce(args.ce_source)
    elif args.trigger_jobs:
        triggers.check_ce(args.ce_source)
    elif args.badges:
        badges.check_ce(args.ce_source)
    elif args.markdown_uploads or args.group_uploads:
        uploads.check_ce(args.ce_source, group=args.group_uploads)
    elif args.commit_statuses:
        statuses.check_ce(args.ce_source)
    elif args.file_head:
        heads.check_ce(args.ce_source)
    elif args.unsigned_refs:
        refs.check_ce(args.ce_source)
    else:
        rest_tags.check_ce(args.ce_source)
    reviews = ledger.read_file(args.reviews.parent, args.reviews.name)
    ledger.require(ledger.digest(reviews) == lock["inputs"]["reviews.jsonl"], "wrong prior reviews")
    prior = coverage_audit.pinned(args.profile.parent, args.profile.name, args.profile_receipt)
    data = coverage_audit.pinned(args.capture.parent, args.capture.name, args.receipt)
    cases, links = replay(data, args.source_sha, args.binary_sha256, args.driver_sha,
                          unsigned=args.unsigned_refs, file_head=args.file_head, commit_statuses=args.commit_statuses,
                          markdown_uploads=args.markdown_uploads, group_uploads=args.group_uploads, trigger_scope=args.trigger_jobs, badge_scope=args.badges,
                          label_scope=args.labels, milestone_scope=args.milestones, board_scope=args.boards,
                          hierarchy_scope=args.group_hierarchy, member_scope=args.group_members, location_scope=args.transfer_locations,
                          schedule_scope=args.schedules, integration_scope=args.task_integrations,
                          variable_scope=args.ci_variables, snippet_scope=args.snippet_files, note_scope=args.snippet_notes,
                          template_scope=args.template_catalog, work_scope=args.work_items, validation_scope=args.integration_validation,
                          rule_scope=args.registry_rules, audience_scope=args.feature_audiences, time_scope=args.issuable_time,
                          delivery_scope=args.deployment_windows, award_scope=args.issuable_awards,
                          thread_scope=args.discussions, protection_scope=args.protections, subscription_scope=args.subscriptions, nuget_scope=args.nuget, terraform_scope=args.terraform, pypi_scope=args.pypi, helm_scope=args.helm, composer_scope=args.composer, conan_scope=args.conan, maven_scope=args.maven, archive_scope=args.archive, artifact_scope=args.job_artifacts, report_scope=args.pipeline_reports, queue_scope=args.resource_groups, attempt_scope=args.job_transitions, cleanup_scope=args.artifact_cleanup, npm_scope=args.npm, approval_scope=args.approvals, write_scope=args.commit_actions, action_scope=args.merge_actions, draft_scope=args.drafts, index_scope=args.group_issues)
    if args.transfer_locations:
        locations.require_reads(data)
    if args.group_members:
        group_members.require_reads(data)
    if args.group_hierarchy:
        hierarchy.require_reads(data)
    if args.artifact_cleanup:
        cleanup.require_cleanup(data)
    if args.job_transitions:
        attempts.require_attempts(data)
    if args.resource_groups:
        queues.require_queues(data)
    if args.pipeline_reports:
        reports.require_reports(data)
    if args.job_artifacts:
        artifacts.require_downloads(data)
    if args.trigger_jobs:
        triggers.require_jobs(data)
    if args.archive:
        archive.require_downloads(data)
    routes = data["routes"]
    matches = {}

    def records():
        for row in inventory.previous(args.scope):
            if row["kind"] == "rest" and row["id"] in routes:
                ledger.require(row["id"] not in matches, "duplicate T02 route")
                matches[row["id"]] = row
            yield row

    ui_bindings.previous(records(), prior)
    ledger.require(matches.keys() == set(routes), "missing T02 route")
    patches = []
    preserved = {}
    for route in routes:
        if args.boards and boards.existing(matches[route]):
            preserved[route] = matches[route]["scenario_ids"]
            continue
        if route in delivery.ROUTES:
            prefix = delivery.ROUTES[route]
        elif route in actions.ROUTES:
            prefix = actions.ROUTES[route]
        elif route in writes.ROUTES:
            prefix = writes.ROUTES[route]
        elif route in nuget.ROUTES:
            prefix = nuget.ROUTES[route]
        elif route in modules.ROUTES:
            prefix = modules.ROUTES[route]
        elif route in pypi.ROUTES:
            prefix = pypi.ROUTES[route]
        elif route in helm.ROUTES:
            prefix = helm.ROUTES[route]
        elif route in composer.ROUTES:
            prefix = composer.ROUTES[route]
        elif route in conan.ROUTES:
            prefix = conan.ROUTES[route]
        elif route in cleanup.ROUTES:
            prefix = cleanup.ROUTES[route]
        elif route in attempts.ROUTES:
            prefix = attempts.ROUTES[route]
        elif route in queues.ROUTES:
            prefix = queues.ROUTES[route]
        elif route in reports.ROUTES:
            prefix = reports.ROUTES[route]
        elif route in artifacts.ROUTES:
            prefix = artifacts.ROUTES[route]
        elif route in archive.ROUTES:
            prefix = archive.ROUTES[route]
        elif route in maven.ROUTES:
            prefix = maven.ROUTES[route]
        elif route in npm.ROUTES:
            prefix = npm.ROUTES[route]
        elif route in approvals.ROUTES:
            prefix = approvals.ROUTES[route]
        elif route in protections.ROUTES:
            prefix = protections.ROUTES[route]
        elif route in drafts.ROUTES:
            prefix = drafts.ROUTES[route]
        elif route in indexes.ROUTES:
            prefix = indexes.ROUTES[route]
        elif route in subscriptions.ROUTES:
            prefix = subscriptions.ROUTES[route]
        elif route in threads.ROUTES:
            prefix = threads.ROUTES[route]
        elif route in reactions.ROUTES:
            prefix = reactions.ROUTES[route]
        elif route in times.ROUTES:
            prefix = times.ROUTES[route]
        elif route in audiences.ROUTES:
            prefix = audiences.ROUTES[route]
        elif route in rules.ROUTES:
            prefix = rules.ROUTES[route]
        elif route in validation.ROUTES:
            prefix = validation.ROUTES[route]
        elif route in items.ROUTES:
            prefix = items.ROUTES[route]
        elif route in templates.ROUTES:
            prefix = templates.ROUTES[route]
        elif route in conversations.ROUTES:
            prefix = conversations.ROUTES[route]
        elif route in snippets.ROUTES:
            prefix = snippets.ROUTES[route]
        elif route in variables.ROUTES:
            prefix = variables.ROUTES[route]
        elif route in integrations.ROUTES:
            prefix = integrations.ROUTES[route]
        elif route in schedules.ROUTES:
            prefix = schedules.ROUTES[route]
        elif route in milestones.ROUTES:
            prefix = milestones.ROUTES[route]
        elif route in locations.ROUTES:
            prefix = locations.ROUTES[route]
        elif route in group_members.ROUTES:
            prefix = group_members.ROUTES[route]
        elif route in hierarchy.ROUTES:
            prefix = hierarchy.ROUTES[route]
        elif route in boards.ROUTES:
            prefix = boards.ROUTES[route]
        elif route in labels.ROUTES:
            prefix = labels.ROUTES[route]
        elif route in badges.ROUTES:
            prefix = badges.ROUTES[route]
        else:
            prefix = "markdown."+uploads.ALIASES[route] if route in uploads.ALIASES else SLUGS[route]
        group = [case for case in cases if case["case_id"].startswith(f"t02.{prefix}.")]
        patches.append(bind(matches[route], group, route))
    observed = links
    if preserved:
        list(ledger.plan_steps(prior + cases))
        cases, links, extra = boards.partition(cases, links, preserved)
    profile = prior + cases
    list(ledger.plan_steps(profile))
    files = {"profile.json": ledger.encode(profile), "reviews.jsonl": ui_bindings.append(reviews, patches),
             "selectors.jsonl": b"".join(map(ledger.encode, links))}
    if preserved:
        files["additional.json"] = ledger.encode(extra)
    summary = dict(source_sha=args.source_sha, driver_sha=args.driver_sha, binary_sha256=args.binary_sha256,
                   scope_receipt=args.scope_receipt, profile_receipt=args.profile_receipt, capture=args.receipt,
                   ce_sha=ledger.CE, request_plan_sha256=data["request_plan_sha256"], cases=len(profile),
                   new_cases=len(cases), linked_steps=len(links), differing_steps=sum(bool(r["differences"]) for r in observed),
                   differences=Counter(key for row in observed for key in row["differences"]),
                   unchanged=data["unchanged"], outcome=data["outcome"], paired=False, approved=False,
                   behavioral_passes=0, blocked_legs=list(ledger.LEGS),
                   files={name: ledger.digest(raw) for name, raw in files.items()})
    if (args.transfer_locations or args.group_members or args.group_hierarchy or args.deployment_windows or args.protections or args.nuget or args.terraform or args.pypi or args.helm or args.composer or args.conan or args.maven or args.archive or args.job_artifacts or args.pipeline_reports or args.resource_groups or args.job_transitions or args.artifact_cleanup or args.npm or args.approvals or args.commit_actions or args.merge_actions or args.drafts or args.group_issues or args.subscriptions or args.discussions or args.issuable_awards or args.issuable_time or args.feature_audiences or args.registry_rules or args.integration_validation or args.work_items or args.template_catalog or args.snippet_notes or args.snippet_files or args.ci_variables or args.task_integrations or args.schedules or args.boards or args.milestones or args.labels or args.badges or args.unsigned_refs or args.file_head or args.commit_statuses
            or args.markdown_uploads or args.group_uploads):
        summary["routes"] = routes
    elif args.trigger_jobs:
        summary.update(routes=routes, route_gaps=route_gaps(observed), observed_steps=len(observed))
    else:
        summary["route"] = rest_tags.ROUTE
    if args.transfer_locations or args.group_members or args.group_hierarchy or args.deployment_windows or args.protections or args.nuget or args.terraform or args.pypi or args.helm or args.composer or args.conan or args.maven or args.archive or args.job_artifacts or args.pipeline_reports or args.resource_groups or args.job_transitions or args.artifact_cleanup or args.npm or args.approvals or args.commit_actions or args.merge_actions or args.drafts or args.group_issues or args.subscriptions or args.discussions or args.issuable_awards or args.issuable_time or args.feature_audiences or args.registry_rules or args.integration_validation or args.work_items or args.template_catalog or args.snippet_notes or args.snippet_files or args.ci_variables or args.task_integrations or args.schedules:
        summary.update(route_gaps=route_gaps(observed), observed_steps=len(observed))
    if args.boards:
        summary.update(route_gaps=route_gaps(observed), observed_steps=len(observed),
                       additional_steps=len(observed) - len(links), preserved_routes=sorted(preserved))
    files["summary.json"] = ledger.encode(summary)
    ui_bindings.publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for key in ("scope", "ce-source", "capture", "reviews", "profile", "out"):
        cli.add_argument("--" + key, type=Path, required=True)
    for key in ("source-sha", "driver-sha", "binary-sha256", "receipt", "scope-receipt", "profile-receipt"):
        cli.add_argument("--" + key, required=True)
    plan = cli.add_mutually_exclusive_group()
    plan.add_argument("--deployment-windows", action="store_true")
    plan.add_argument("--merge-actions", action="store_true")
    plan.add_argument("--commit-actions", action="store_true")
    plan.add_argument("--nuget", action="store_true")
    plan.add_argument("--terraform", action="store_true")
    plan.add_argument("--pypi", action="store_true")
    plan.add_argument("--helm", action="store_true")
    plan.add_argument("--composer", action="store_true")
    plan.add_argument("--conan", action="store_true")
    plan.add_argument("--artifact-cleanup", action="store_true")
    plan.add_argument("--job-transitions", action="store_true")
    plan.add_argument("--resource-groups", action="store_true")
    plan.add_argument("--pipeline-reports", action="store_true")
    plan.add_argument("--job-artifacts", action="store_true")
    plan.add_argument("--archive", action="store_true")
    plan.add_argument("--maven", action="store_true")
    plan.add_argument("--npm", action="store_true")
    plan.add_argument("--approvals", action="store_true")
    plan.add_argument("--protections", action="store_true")
    plan.add_argument("--drafts", action="store_true")
    plan.add_argument("--group-issues", action="store_true")
    plan.add_argument("--subscriptions", action="store_true")
    plan.add_argument("--discussions", action="store_true")
    plan.add_argument("--issuable-awards", action="store_true")
    plan.add_argument("--issuable-time", action="store_true")
    plan.add_argument("--feature-audiences", action="store_true")
    plan.add_argument("--registry-rules", action="store_true")
    plan.add_argument("--integration-validation", action="store_true")
    plan.add_argument("--work-items", action="store_true")
    plan.add_argument("--template-catalog", action="store_true")
    plan.add_argument("--snippet-notes", action="store_true")
    plan.add_argument("--snippet-files", action="store_true")
    plan.add_argument("--ci-variables", action="store_true")
    plan.add_argument("--task-integrations", action="store_true")
    plan.add_argument("--schedules", action="store_true")
    plan.add_argument("--transfer-locations", action="store_true")
    plan.add_argument("--group-members", action="store_true")
    plan.add_argument("--group-hierarchy", action="store_true")
    plan.add_argument("--boards", action="store_true")
    plan.add_argument("--milestones", action="store_true")
    plan.add_argument("--labels", action="store_true")
    plan.add_argument("--trigger-jobs", action="store_true")
    plan.add_argument("--badges", action="store_true")
    plan.add_argument("--group-uploads", action="store_true")
    plan.add_argument("--markdown-uploads", action="store_true")
    plan.add_argument("--unsigned-refs", action="store_true")
    plan.add_argument("--commit-statuses", action="store_true")
    plan.add_argument("--file-head", action="store_true")
    args = cli.parse_args()
    try:
        print(ledger.encode(run(args)).decode().strip())
    except (KeyError, OSError, TypeError, ValueError, AttributeError, IndexError, subprocess.SubprocessError):
        print("Invalid T02 diagnostic, source plan or review package", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
