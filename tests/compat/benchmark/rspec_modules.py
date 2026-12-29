"""T01. Resolve all 368 pinned CE QA IDs with native RSpec discovery only."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile

import coverage_audit
import ledger
import rspec
import rspec_catalog as catalog
import rspec_controls as controls
import rspec_shared as shared
import rspec_parameters as parameters

GEMS = frozenset("""
activesupport ast binding_of_caller concurrent-ruby debug_inspector diff-lcs i18n parallel parser prism
proc_to_ast racc rainbow rouge rspec rspec-core rspec-expectations rspec-mocks rspec-parameterized
rspec-parameterized-core rspec-parameterized-table_syntax rspec-support tzinfo unparser
""".split())
PRELUDE = ("lib/gitlab_edition.rb", "config/initializers/0_inject_enterprise_edition_module.rb")
HELPERS = catalog.HELPERS + (
    "./qa/runtime/fixtures.rb",
    "./qa/support/data/image.rb",
    "./qa/support/data/github.rb",
    "./qa/support/fips.rb",
    "./qa/service/shellout.rb",
    "./qa/service/praefect_manager.rb",
    "./qa/specs/features/shared_contexts/import/github_import_shared_context.rb",
    "./qa/specs/features/shared_contexts/packages_registry_shared_context.rb",
    "./qa/specs/features/shared_contexts/npm_docker_container_shared_context.rb",
    "./qa/runtime/key/base.rb",
    "./qa/runtime/key/rsa.rb",
    "./qa/runtime/key/ecdsa.rb",
    "./qa/runtime/key/ed25519.rb",
)
SOURCES = "a55e83e50e4890387705a5612d716c6d44bec4d2e944a84daef2e15d771d9934"
CATALOG = "2665ff45edbe2ca92e90ddbe7b69adc958813ac3b86259bfd946037d40d85c87"


def pins(lines, names):
    result = {}
    seen = set()
    for line in lines:
        match = re.fullmatch(r"  ([\w-]+) \(([\d.]+)\) sha256=([a-f0-9]{64})", line)
        if match and match[1] in names:
            name, version, digest = match.groups()
            ledger.require(name not in seen, "duplicate package")
            seen.add(name)
            result[f"{name}-{version}"] = digest
    ledger.require(names == seen, "incomplete dependency lock")
    return result


def packages(cache, expected):
    result = {}
    for key, digest in expected.items():
        name = key+".gem"
        ledger.require((cache/name).is_file() and (cache/name).stat().st_size <= 1024*1024,
                       "missing or oversize QA package")
        raw = ledger.read_file(cache, name)
        ledger.require(ledger.digest(raw) == digest, "changed QA package")
        result[key] = raw
    return result


def check_sources(inputs):
    manifest = {name: ledger.digest(value) for name, value in inputs.items()}
    ledger.require(ledger.digest(ledger.encode(manifest)) == SOURCES, "QA helper or file set drift")


def prepare(repo, cache, plan):
    def git(*args):
        return rspec.command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], repo, None, "pinned CE")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE, "changed CE revision")
    lock = git("cat-file", "blob", ledger.CE+":qa/Gemfile.lock")
    ledger.require(ledger.digest(lock) == rspec.GEMS, "changed QA dependency lock")
    expected = pins(lock.decode().split("\nCHECKSUMS\n", 1)[1].splitlines(), GEMS)
    gems = packages(cache, expected)
    files = catalog.spec_files(git("ls-tree", "--name-only", "-r", ledger.CE, "qa/qa/specs/features/"),
                               rspec.pinned())
    inputs = {}
    for name in (*PRELUDE, *files, *HELPERS):
        path = name if name in PRELUDE else "qa/"+name[2:]
        inputs[name] = git("cat-file", "blob", ledger.CE+":"+path)
    check_sources(inputs)
    blobs = {name: hashlib.sha1(b"blob %d\0" % len(raw)+raw, usedforsecurity=False).hexdigest()
             for name, raw in inputs.items()}
    shared.subset(plan, {name: blobs[name] for name in files}, extended=True)
    subset, _ = catalog.partition({name: inputs[name] for name in (*files, *catalog.HELPERS)}, plan)
    return gems, files, inputs, blobs, subset


def install(root, env, gems):
    # The cache and all 24 gem bytes are checked before invoking any build.
    archives = []
    for key, raw in sorted(gems.items()):
        path = root/(key+".gem")
        path.write_bytes(raw)
        archives.append(str(path))
    home = root/"deps"
    subprocess.run(["ruby", "-S", "gem", "install", "--norc", "--local", "--no-document", "--ignore-dependencies",
                    "--install-dir", str(home), *archives], check=True, timeout=600, cwd=root,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   env=dict(env, GEM_HOME=str(home), GEM_PATH=str(home), MAKEFLAGS="-j2"))
    tree = home/"gems"
    ledger.require({p.name for p in tree.iterdir()} == set(gems), "incomplete QA install")
    libs = [tree/name/"lib" for name in sorted(gems)]
    libs.append(tree/"concurrent-ruby-1.3.6/lib/concurrent-ruby")
    return ["ruby", "--disable-gems", *(f"-I{path}" for path in libs), str(tree/"rspec-core-3.13.0/exe/rspec")]


def locations(row, blobs, lengths):
    declaration = row["id"].split("[")[0]
    sites = [(row["file"], row["line"])]
    for site in row["included"]:
        path, line = site.rsplit(":", 1)
        sites.append((path, int(line)))
    ledger.require(declaration in blobs and all(path in blobs and 0 < number <= lengths.get(path, 0)
                   for path, number in sites), "outside QA source")
    return dict(definition_blob=blobs[row["file"]], declaration_blob=blobs[declaration],
                inclusion_blobs=[blobs[path] for path, _ in sites[1:]])


def check_catalog(rows, subset):
    ledger.require(ledger.digest(ledger.encode(rows)) == CATALOG, "full QA catalog drift")
    prior = [row for row in rows if row["id"] in subset]
    ledger.require(ledger.digest(ledger.encode(prior)) == catalog.DECLARATIONS, "extended QA subset drift")
    rspec.resolve(rows, rspec.pinned())


def check_filter(rows, selected, tag):
    wanted = [r if tag == "all" or tag in r["tags"] else dict(r, selection="filtered") for r in rows]
    ledger.require(ledger.encode(selected) == ledger.encode(wanted), "QA filter drift")


def collect(repo, cache, plan, tag):
    gems, files, inputs, blobs, subset = prepare(repo, cache, plan)
    with tempfile.TemporaryDirectory(prefix="qa-") as work:
        root = Path(work).resolve()
        qa = root/"qa"
        env = dict(PATH=os.environ["PATH"], HOME=str(root), TMPDIR=str(root), LANG="C.UTF-8", LC_ALL="C.UTF-8",
                   TZ="UTC", QA_RSPEC_DRY_RUN="true", FOSS_ONLY="true", FIPS="false")
        ruby = rspec.command(["ruby", "--disable-gems", "-e", "print RUBY_VERSION"], root, env, "ruby").decode()
        ledger.require(re.fullmatch(r"3\.4\.[0-9]+", ruby), "expected Ruby 3.4")
        runner = install(root, env, gems)
        for name, data in inputs.items():
            dest = (root if name in PRELUDE else qa)/name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as out:
                out.write(data)
        controls.missing(qa, env, rspec.command)
        fixture = controls.shared(qa, env, rspec.command, runner=runner)
        preloads = ["rbconfig", "rubygems/version", "rainbow/refinement", "rspec/parameterized",
                    *(str(root/p) for p in PRELUDE), *(str(qa/p) for p in HELPERS)]
        for name in preloads:
            runner.extend(("--require", name))

        def run(label, *tags):
            out = root/(label+".json")
            rspec.command([*runner, "--options", "/dev/null", "--dry-run", "--seed", "20261", "--require",
                           str(controls.EXPORT), "--format", "GitCrabDeclarations", "--out", str(out), *tags, *files],
                          qa, env, "QA registration")
            return ledger.decode(ledger.read_file(root, out.name))

        baseline = run("all")
        check_catalog(baseline, subset)
        selected = baseline if tag == "all" else run("selected", "--tag", tag)
        check_filter(baseline, selected, tag)
    rows = rspec.catalog(selected, plan.keys())
    lengths = {key: len(raw.splitlines()) for key, raw in inputs.items()}
    for row, raw in zip(rows, selected, strict=True):
        ledger.require(row["id"] == raw["id"], "wrong QA order")
        entry = plan[row["id"]]
        row.update(**locations(raw, blobs, lengths), scenario_ids=entry["scenario_ids"],
                   required_legs=entry["required_legs"], e8_assignment=entry.get("e8_assignment"),
                   body_skip_site=catalog.skip_site(row))
    parsed, sources = parameters.extract(repo, plan)
    tables = parameters.reconcile(parsed["files"], sources, plan, rows)
    datasets = {key: entry["dataset"] for key, entry in tables.items() if entry["dataset"] is not None}
    ledger.require(len(tables) == 17 and len(datasets) == 16, "QA dataset drift")
    ready = sum(row["selection"] == "ready" for row in rows)
    return dict(ruby=ruby, rspec_core=shared.CORE_VERSION, seed=20261, gems_sha256=rspec.GEMS,
                table_examples=len(tables), datasets=datasets, table_parser_prism=parsed["prism"],
                packages={name: ledger.digest(raw) for name, raw in gems.items()},
                formatter_sha256=ledger.digest(controls.EXPORT.read_bytes()), source_manifest_sha256=SOURCES,
                catalog_sha256=CATALOG, controls=dict(shared=fixture, missing_dependency="blocked_as_expected"),
                files=len(files), helpers=list(HELPERS), prelude=list(PRELUDE), fips=False, tag=tag, examples=rows,
                families=rspec.totals(rows), collected=len(rows), shared=sum(bool(r["included"]) for r in rows),
                ready=ready, filtered=len(rows)-ready, status="collected" if ready else "blocked")


def run(args):
    ledger.require(not args.out.is_symlink() and not (args.scope/"inventory.jsonl").is_symlink()
                   and not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source, args.gem_cache)), "private output")
    scope = coverage_audit.pinned(args.scope, "scope.lock.json", args.scope_receipt)
    actual, plan = rspec.read_plan(args.scope)
    ledger.require(ledger.encode(scope) == ledger.encode(actual), "scope changed during replay")
    report = collect(args.ce_source, args.gem_cache, plan, args.tag)
    report.update(version=1, mode="rspec_modules", ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"],
                  scope_sha256=args.scope_receipt, scope_approved=scope["approved"], plan_sha256=scope["plan_sha256"],
                  qa_bundle_loaded=False, product_attempts=0, behavioral_passes=0, pair_verified=False,
                  blocked_legs=list(ledger.LEGS))
    if not report["ready"]:
        report["blocker"] = "zero runnable examples selected"
    raw = ledger.encode(report)
    if args.mode == "write":
        with args.out.open("xb") as out:
            out.write(raw)
    ledger.require(ledger.read_file(args.out.parent, args.out.name) == raw, "QA evidence changed")
    print(ledger.encode(dict(collected=report["collected"], ready=report["ready"], shared=report["shared"],
                             sha256=ledger.digest(raw), behavioral_passes=0)).decode().strip())
    return int(report["status"] == "blocked")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    parser.add_argument("--scope-receipt", required=True)
    for name in ("ce-source", "scope", "gem-cache", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--tag", choices=("all", "smoke", "metrics", "no_match"), default="all")
    args = parser.parse_args()
    try:
        return run(args)
    except (ValueError, KeyError, TypeError, IndexError, OSError, subprocess.SubprocessError):
        print("QA discovery blocked. Check the revision, source files, offline gems, build tools and report.")
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
