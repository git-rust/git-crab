"""Offline RSpec Core discovery for a reviewed subset of CE QA examples."""

import argparse
from collections import Counter
import hashlib
import io
import os
from pathlib import Path
import re
import tarfile
import tempfile

import coverage_audit
import ledger
import rspec
import rspec_catalog as catalog
import rspec_controls as controls

CORE_VERSION = "3.13.0"
GEMS = ("rspec-support", "rspec-core")
PREFIX = "./qa/specs/features/"
# These exact files define their shared examples in place. Loading them does
# not require the QA application or a replacement for any of its modules.
SPECS = (
    "api/4_verify/prevent_duplicate_mr_pipelines_spec.rb",
    "browser_ui/10_software_supply_chain_security/login/login_via_oauth_and_oidc_with_gitlab_as_idp_spec.rb",
    "browser_ui/1_manage/integrations/pipeline_status_emails_spec.rb",
    "browser_ui/3_create/repository/license_detection_spec.rb",
    "browser_ui/3_create/repository/protected_tags_spec.rb",
    "browser_ui/3_create/snippet/add_file_to_snippet_spec.rb",
    "browser_ui/3_create/snippet/delete_file_from_snippet_spec.rb",
    "browser_ui/4_verify/ci_job_artifacts/job_artifacts_access_keyword_spec.rb",
    "browser_ui/8_monitor/alert_management/email_notification_for_alert_spec.rb",
    "browser_ui/9_tenant_scale/project/create_project_spec.rb",
    "browser_ui/9_tenant_scale/project/dashboard_images_spec.rb",
    "browser_ui/9_tenant_scale/project/invite_group_to_project_spec.rb",
    "browser_ui/9_tenant_scale/project/project_owner_permissions_spec.rb",
)
FILES = tuple(PREFIX + name for name in SPECS)
DECLARATIONS = "c51fe111589becfdc29ee820157bbe7ce79a0be8d1da25f1803453cddaa13756"


def packages(lock, cache):
    ledger.require(ledger.digest(lock) == rspec.GEMS, "changed QA dependency lock")
    checksums = lock.decode().split("\nCHECKSUMS\n", 1)[1].split("\nBUNDLED WITH\n", 1)[0].splitlines()
    result = {}
    for gem in GEMS:
        key = f"  {gem} ({CORE_VERSION}) sha256="
        hashes = [line.removeprefix(key) for line in checksums if line.startswith(key)]
        name = f"{gem}-{CORE_VERSION}.gem"
        ledger.require(len(hashes) == 1, "missing or repeated QA dependency pin")
        path = cache / name
        ledger.require(not path.is_symlink() and path.is_file() and path.stat().st_size <= 512 * 1024,
                       f"missing or invalid offline package {name}")
        raw = ledger.read_file(cache, name)
        ledger.require(ledger.digest(raw) == hashes[0], f"changed offline package {name}")
        result[gem] = raw
    return result


def unpack(root, gems):
    # Only the two authenticated distribution archives reach this step.
    for name, raw in gems.items():
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as package:
            with package.extractfile("data.tar.gz") as payload, tarfile.open(fileobj=payload, mode="r:gz") as archive:
                for entry in archive:
                    if entry.name.startswith("lib/") or entry.name == "exe/rspec":
                        ledger.require(entry.isfile() or entry.isdir(), "unexpected RSpec archive member")
                        archive.extract(entry, root / name, filter="data")
    return ["ruby", "--disable-gems", *(f"-I{root / name / 'lib'}" for name in GEMS),
            str(root / "rspec-core/exe/rspec")]


def subset(plan, blobs, *, extended=False):
    pinned = rspec.pinned()
    files = {key.split("[")[0] for key in pinned} if extended else set(FILES)
    ledger.require(blobs.keys() == files, "incomplete T01 source set")
    selected = {}
    for key, row in plan.items():
        file = key.split("[")[0]
        if file not in files:
            continue
        ledger.require(row["suite"] == "T01" and row["kind"] == "qa" and row["id"] == key
                       and row["ce_blob"] == blobs[file] and row["ce_source"] == "qa/" + file[2:] + "#L1"
                       and row["required_legs"] == list(ledger.LEGS)
                       and row["disposition"] == "required" and row["exclusion"] is None,
                       "wrong T01 example binding")
        selected[key] = row
    expected = {key for key in pinned if key.split("[")[0] in files}
    ledger.require(selected.keys() == expected and len(selected) == (368 if extended else 47),
                   "incomplete T01 example selection")
    return selected


def materialize(qa, repo, cache, plan, *, extended):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], repo, None, "pinned CE")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE, "changed CE revision")
    gems = packages(git("cat-file", "blob", ledger.CE + ":qa/Gemfile.lock"), cache)
    inputs, blobs = {}, {}
    specs = FILES
    if extended:
        tree = git("ls-tree", "--name-only", "-r", ledger.CE, "qa/qa/specs/features/")
        specs = catalog.spec_files(tree, rspec.pinned())
    helpers = catalog.HELPERS if extended else ()
    for name in (*specs, *helpers):
        ledger.require(re.fullmatch(r"\./qa/[A-Za-z0-9_/]+\.rb", name), "unexpected QA path")
        path = "qa/" + name[2:]
        raw = git("cat-file", "blob", ledger.CE + ":" + path)
        blobs[name] = hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()
        inputs[name] = raw
    selected = subset(plan, {name: blobs[name] for name in specs}, extended=extended)
    outside = {}
    if extended:
        selected, outside = catalog.partition(inputs, selected)
    files = sorted({key.split("[")[0] for key in selected})
    for name in (*files, *helpers):
        raw = inputs[name]
        path = qa / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as target:
            target.write(raw)
    return gems, selected, files, outside


def reconcile(all_rows, sampled, selected, tag, *, extended=False):
    pin = catalog.DECLARATIONS if extended else DECLARATIONS
    ledger.require(ledger.digest(ledger.encode(all_rows)) == pin, "shared example catalog drift")
    baseline = rspec.resolve(all_rows, selected.keys())
    wanted = [row if tag == "all" or tag in row["tags"] else dict(row, selection="filtered") for row in all_rows]
    ledger.require(ledger.encode(sampled) == ledger.encode(wanted), "shared example filter drift")
    rows = rspec.catalog(sampled, selected.keys())
    for row in rows:
        binding = selected[row["id"]]
        if extended:
            row["body_skip_site"] = catalog.skip_site(row)
        row.update(definition_blob=binding["ce_blob"], declaration_blob=binding["ce_blob"],
                   scenario_ids=binding["scenario_ids"], required_legs=binding["required_legs"],
                   e8_assignment=binding.get("e8_assignment"))
    return rows, dict(collected=len(baseline), shared=sum(bool(r["included"]) for r in rows),
                      ready=sum(r["selection"] == "ready" for r in rows),
                      filtered=sum(r["selection"] == "filtered" for r in rows))


def collect(repo, cache, plan, tag, *, extended):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        qa = root / "qa"
        gems, selected, files, outside = materialize(qa, repo, cache, plan, extended=extended)
        env = dict(PATH=os.environ["PATH"], HOME=str(root), TMPDIR=str(root),
                   LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="UTC", QA_RSPEC_DRY_RUN="true")
        ruby = rspec.command(["ruby", "--disable-gems", "-e", "print RUBY_VERSION"], qa, env, "ruby").decode()
        ledger.require(re.fullmatch(r"3\.4\.[0-9]+", ruby), "expected Ruby 3.4 for RSpec Core")
        runner = unpack(root, gems)
        controls.missing(qa, env, rspec.command)
        fixture = controls.shared(qa, env, rspec.command, runner=runner)

        if extended:
            runner.extend(("--require", "rbconfig"))
            for name in catalog.HELPERS:
                runner.extend(("--require", str(qa / name)))

        def run(label, *tags):
            out = root / (label + ".json")
            rspec.command([*runner, "--options", "/dev/null", "--dry-run", "--seed", "20261",
                           "--require", str(controls.EXPORT), "--format", "GitCrabDeclarations",
                           "--out", str(out), *tags, *files], qa, env, "native shared discovery")
            return ledger.decode(ledger.read_file(root, out.name))

        all_rows = run("all")
        if extended:
            overlap = [row for row in all_rows if row["id"].split("[")[0] in FILES]
            ledger.require(ledger.digest(ledger.encode(overlap)) == DECLARATIONS, "shared subset drift")
        sampled = all_rows if tag == "all" else run("tagged", "--tag", tag)
        rows, counts = reconcile(all_rows, sampled, selected, tag, extended=extended)
        extra = {}
        if extended:
            extra = dict(unloaded=outside, files=len(files), helpers=list(catalog.HELPERS),
                         source_manifest_sha256=catalog.SOURCES, dependencies_sha256=catalog.BLOCKERS)
        return dict(ruby=ruby, rspec_core=CORE_VERSION, seed=20261, gems_sha256=rspec.GEMS,
                    packages={key: ledger.digest(value) for key, value in gems.items()},
                    formatter_sha256=ledger.digest(controls.EXPORT.read_bytes()),
                    catalog_sha256=ledger.digest(ledger.encode(all_rows)),
                    controls=dict(shared=fixture, missing_dependency="blocked_as_expected"),
                    tag=tag, examples=rows, counts=counts, families=rspec.totals(rows),
                    status="collected" if counts["ready"] else "blocked", **extra)


def run(args):
    ledger.require(not args.out.is_symlink() and not (args.scope / "inventory.jsonl").is_symlink()
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source, args.gem_cache)), "private output")
    scope = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    actual, plan = rspec.read_plan(args.scope)
    ledger.require(ledger.encode(scope) == ledger.encode(actual), "scope changed during replay")
    extended = args.catalog == "extended"
    report = collect(args.ce_source, args.gem_cache, plan, args.tag, extended=extended)
    missing = plan.keys() - {row["id"] for row in report["examples"]}
    if extended:
        ledger.require(missing == report["unloaded"].keys(), "missing or overlapping QA dispositions")
    outside = Counter(map(rspec.source_family, missing))
    mode = "rspec_core_extended_discovery" if extended else "rspec_core_shared_discovery"
    report.update(version=1, mode=mode, ce_sha=ledger.CE,
                  gitcrab_sha=scope["gitcrab_sha"], scope_sha256=args.scope_receipt, scope_approved=scope["approved"],
                  plan_sha256=scope["plan_sha256"], not_collected=dict(outside), qa_bundle_loaded=False,
                  product_attempts=0, behavioral_passes=0, pair_verified=False, blocked_legs=list(ledger.LEGS))
    if report["status"] == "blocked":
        report["blocker"] = "zero runnable examples selected"
    raw = ledger.encode(report)
    if args.mode == "write":
        with args.out.open("xb") as out:
            out.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "shared example report changed")
    summary = dict(status=report["status"], counts=report["counts"], receipt=ledger.digest(raw))
    if extended:
        summary["not_collected"] = report["not_collected"]
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "scope", "gem-cache", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--scope-receipt", required=True)
    parser.add_argument("--catalog", choices=("shared", "extended"), default="shared")
    parser.add_argument("--tag", choices=("smoke", "no_match", "all", "metrics"), default="smoke")
    args = parser.parse_args()
    if args.catalog == "shared" and args.tag in ("metrics", "all"):
        parser.error("--tag metrics or all requires --catalog extended")
    try:
        summary = run(args)
    except ValueError as error:
        parser.error(str(error))
    except (OSError, KeyError, TypeError, IndexError, tarfile.TarError):
        parser.error("blocked native shared example discovery")
    print(ledger.encode(summary).decode().strip())
    return int(summary["status"] == "blocked")


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
