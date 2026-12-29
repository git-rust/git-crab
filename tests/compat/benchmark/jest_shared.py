"""T01. Native registration of the two shared-only Jest matches from FOSS 19.6.2."""
import argparse
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import ce_sources
import inventory
import jest_sources
import ledger

ROOT = "spec/frontend/lib/utils/path_helpers/"
INPUTS = {
    "group_spec.js": "3ada2af7b99acd40b4bd93ae09d0c7a571df50dfaf56a94b9ba396cdff467307",
    "snippets_spec.js": "0388c475277cf45507b4a15359aede63435ab560d9c1321dd835862f168e9f3c",
    "shared.js": "a1e3160527e8c78c9fc6f5708446ae2de2ba05a94b0cf4d30f816cb69495ebe5",
}
# Shared it.each lines in registration order and source rows of each testCases array.
TABLES = {
    "group_spec.js": ((19, 37, 60), (4, 9, 17)),
    "snippets_spec.js": ((19, 37, 80, 90, 103, 125, 143, 153, 166, 187), (4, 9)),
}
NODE = "93956de2e59480474a7b46571da1651180b1a050cdf32641ebec4ce6e478e068"
MODULES = "7b4fde046429b5b74acd8529971d9b735ab20fbfa0c0210e4cfa2c3d7ff63357"
REGISTRATION = "be3a51abeb8ec160a9044d48104df4c7a3aae690821819897adf1a3c0169b7bd"
DRIVER = Path(__file__).with_suffix(".cjs")


def check_inputs(sources):
    ledger.require({key: ledger.digest(value) for key, value in sources.items()} == INPUTS,
                   "unexpected shared helper sources")


def stage_modules(root, dest, expected):
    """Only copy regular files needed by the frozen offline dependency tree."""
    ledger.require(root.is_dir() and not root.is_symlink() and not dest.exists(), "missing packages")
    manifest = {}
    paths = list(root.rglob("*"))
    for source in paths:
        rel = source.relative_to(root)
        if ".bin" in rel.parts or rel.as_posix() == ".yarn-integrity":
            continue
        ledger.require(not source.is_symlink(), "indirect package")
        if source.is_dir():
            continue
        raw = ledger.read_file(source.parent, source.name)
        manifest[rel.as_posix()] = ledger.digest(raw)
        out = dest/rel
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("xb") as file:
            file.write(raw)
    ledger.require(manifest and ledger.digest(ledger.encode(manifest)) == expected, "different Jest dependency tree")


def register(sources, node, modules):
    check_inputs(sources)
    ledger.require(ledger.digest(ledger.read_file(node.parent, node.name)) == NODE, "different Node runtime")
    with TemporaryDirectory(prefix="jest-") as tmp:
        work = Path(tmp)
        stage_modules(modules, work/"node_modules", MODULES)
        # Native Node ESM resolves the original './shared' import literally.
        (work/"shared").write_bytes(sources["shared.js"])
        for spec in TABLES:
            (work/spec).write_bytes(sources[spec])
        (work/"package.json").write_bytes(ledger.encode(dict(type="module", private=True)))
        (work/"collect.cjs").write_bytes(DRIVER.read_bytes())
        raw = subprocess.check_output(
            [node.resolve(), "--no-addons", "--no-global-search-paths", "collect.cjs"], cwd=work, timeout=30,
            env=dict(HOME=str(work), LC_ALL="C", TZ="UTC"), stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    rows = ledger.decode(raw)
    ledger.require(ledger.digest(ledger.encode(rows)) == REGISTRATION, "different native registration")
    return rows


def project(records, selection):
    examples = []
    expected = [(spec, line, row) for spec, (lines, indices) in TABLES.items() for line in lines for row in indices]
    for (spec, line, row), item in zip(expected, records, strict=True):
        ledger.fields(item, ("spec", "line", "title", "mode", "parents"))
        ledger.require(item["spec"] == spec and type(item["line"]) is int and item["line"] == line
                       and item["mode"] == "default", "incorrect table or mode")
        parents = item["parents"]
        ledger.require(isinstance(parents, list) and parents
                       and all(isinstance(s, str) and s for s in [*parents, item["title"]]), "incomplete title")
        key = f"{ROOT}{spec}#L{row}@shared.js#L{line}"
        examples.append(dict(id=key, source=ROOT+spec, row=row, helper=ROOT+"shared.js", line=line,
                             title=item["title"], parents=parents, mode=item["mode"],
                             selected=selection in ("all", spec.removesuffix("_spec.js"))))
    selected = sum(x["selected"] for x in examples)
    return dict(kind="jest_shared", version=1, selection=selection, examples=examples, registered=len(examples),
                selected=selected, filtered=len(examples)-selected, blocked=not selected,
                attempted=0, behavioral_passes=0, blocked_legs=list(ledger.LEGS))


def run(args):
    lock = ledger.read_file(args.scope, "scope.lock.json")
    ledger.require(ledger.digest(lock) == args.scope_receipt, "scope receipt mismatch")
    scope = ledger.decode(lock)
    files = jest_sources.checkout(args.ce_source)
    jest_sources.match(inventory.previous(args.scope), files)
    required = {ROOT+name: files[ROOT+name] for name in INPUTS}
    sources = {path.removeprefix(ROOT): data for path, data in ce_sources.blobs(args.ce_source, required)}
    rows = register(sources, args.node, args.modules)
    report = project(rows, args.select)
    report.update(ce_sha=ledger.CE, gitcrab_sha=scope["gitcrab_sha"], plan_sha256=scope["plan_sha256"],
                  scope_sha256=args.scope_receipt, sources=required, node_sha256=NODE, modules_sha256=MODULES,
                  registration_sha256=REGISTRATION, driver_sha256=ledger.digest(DRIVER.read_bytes()))
    receipt = jest_sources.persist(args.mode, args.out, report)
    print(ledger.encode(dict(registered=report["registered"], selected=report["selected"],
                             filtered=report["filtered"], sha256=receipt, behavioral_passes=0)).decode().strip())
    return 1 if report["blocked"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("write", "verify"))
    parser.add_argument("--scope-receipt", required=True)
    parser.add_argument("--select", choices=("all", "group", "snippets", "none"), default="all")
    for option in ("scope", "ce-source", "node", "modules", "out"):
        parser.add_argument("--"+option, type=Path, required=True)
    args = parser.parse_args()
    try:
        ledger.require(not any(args.out.resolve().is_relative_to(root.resolve())
                               for root in (ledger.ROOT, args.scope, args.ce_source, args.modules)),
                       "private output required")
        return run(args)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        print("Native Jest discovery blocked. Check the source, scope, runtime, packages and report.")
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    raise SystemExit(main())
