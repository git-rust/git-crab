"""Enumerate the locked QA suite with native RSpec in an offline temporary archive."""

import argparse
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

import ledger
import rspec_controls as controls
import rspec_users as users


FIXTURES = ledger.ROOT / "tests/fixtures/ce-19.6.2"
FAMILIES = ("api", "browser_ui")
SELECTIONS = ("ready", "pending", "skipped", "filtered")
SPEC = r"\./qa/specs/features/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.rb"
INPUTS = (
    "qa",
    "gems/gitlab-utils",
    "config/bundler_setup.rb",
    "lib/gitlab_edition.rb",
    "config/initializers/0_inject_enterprise_edition_module.rb",
    ".ruby-version",
    "VERSION",
)
RUBY = "3.4.10"
BUNDLER = "4.0.19"
GEMS = "3703431370af81f39061f31222a4093259b5e6b4019cb8c7d2bd835d7974e78b"


def pinned():
    ids = ledger.decode((FIXTURES / "ce-19.6.2-contract-ids.json").read_bytes())["qa"]
    lock = ledger.decode((FIXTURES / "ce-qa-19.6.2.json").read_bytes())
    ledger.require(
        len(ids) == len(set(ids)) == lock["counts"]["declared"] == 368
        and ledger.digest(("\n".join(sorted(ids)) + "\n").encode())
        == lock["declaration_ids_sha256"],
        "QA declaration drift",
    )
    return set(ids)


def read_plan(directory):
    scope = ledger.decode(ledger.read_file(directory, "scope.lock.json"))
    ledger.require(
        scope["ce_sha"] == ledger.CE
        and scope["ce_version"] == "19.6.2"
        and type(scope["format_version"]) is int
        and scope["format_version"] == 1
        and scope["approved"] is (not scope["blockers"]),
        "wrong CE scope",
    )
    ledger.hexadecimal(scope["gitcrab_sha"], 40)
    qa = {}
    checksum = hashlib.sha256()
    counts = Counter()
    with (directory / "inventory.jsonl").open("rb") as stream:
        for line in stream:
            checksum.update(line)
            row = ledger.decode(line)
            counts[row["kind"]] += 1
            if row["kind"] != "qa":
                continue
            key = row["id"]
            ledger.require(
                key not in qa
                and row["disposition"] == "required"
                and row["exclusion"] is None
                and row["ce_source"] == "qa/" + key[2:].split("[")[0] + "#L1",
                "unexpected QA disposition",
            )
            qa[key] = row
    ledger.require(
        checksum.hexdigest() == scope["plan_sha256"]
        and dict(counts) == scope["counts"]
        and qa.keys() == pinned(),
        "incomplete F01 inventory",
    )
    return scope, qa


def source_family(name):
    ledger.require(isinstance(name, str) and re.fullmatch(SPEC + r"\[[1-9]\d*(?::[1-9]\d*)*\]", name),
                   "invalid QA ID")
    family = name.split("/")[4]
    ledger.require(family in FAMILIES, "unknown QA family")
    return family


class ZeroSelection(ValueError):
    def __init__(self, examples):
        super().__init__("zero runnable examples selected")
        self.examples = examples


def resolve(rows, expected):
    return runnable(catalog(rows, expected))


def runnable(examples):
    if not any(row["selection"] == "ready" for row in examples):
        raise ZeroSelection(examples)
    return examples


def catalog(rows, expected):
    ledger.require(rows, "zero examples collected")
    ledger.require(
        len(rows) == len(expected) and {r["id"] for r in rows} == expected,
        "missing, duplicate or unrecognized example",
    )
    resolved = []
    for row in sorted(rows, key=lambda item: item["id"]):
        name = row["id"]
        family = source_family(name)
        ledger.require(
            re.fullmatch(SPEC, row["file"])
            and type(row["line"]) is int
            and row["line"] > 0
            and isinstance(row["included"], list)
            and all(re.fullmatch(SPEC + r":[1-9][0-9]*", site) for site in row["included"])
            and name.split("[")[0] in [row["file"], *(site.split(":")[0] for site in row["included"])]
            and row["selection"] in SELECTIONS
            and row["title"],
            "invalid RSpec metadata",
        )
        definition = "qa/" + row["file"][2:] + "#L" + str(row["line"])
        entry = dict(
            id=name,
            family=family,
            definition=definition,
            included=["qa/" + site[2:].replace(":", "#L") for site in row["included"]],
            expectation=row["title"],
            category=row["category"],
            tags=row["tags"],
            flags=row["flags"],
            selection=row["selection"],
            result="not_run",
            translated_case=None,
        )
        if name in users.MAPPING:
            ledger.require(
                row["file"] == users.SOURCE and row["line"] == users.MAPPING[name][1],
                "Users API source drift",
            )
            entry["translated_case"] = users.case(name)["case_id"]
        resolved.append(entry)
    return resolved


def reconcile(collected, *, translated=(), attempted=(), skipped=()):
    """Partition identities independently by translation and execution for this adapter."""
    catalog = {name: source_family(name) for name in collected}
    ledger.require(catalog and len(catalog) == len(collected), "empty or duplicate QA collection")

    def subset(keys):
        names = set(keys)
        ledger.require(len(keys) == len(names) and names <= catalog.keys(),
                       "unknown or repeated QA example")
        return names

    mapped, tried, excluded = subset(translated), subset(attempted), subset(skipped)
    ledger.require(tried.isdisjoint(excluded), "skipped QA example counted as attempted")
    result = {}
    for family in FAMILIES:
        names = {name for name, kind in catalog.items() if kind == family}
        result[family] = dict(
            collected=len(names), translated=len(names & mapped), unassigned=len(names - mapped),
            attempted=len(names & tried), skipped=len(names & excluded),
            not_run=len(names - tried - excluded),
        )
    return result


def totals(rows):
    ledger.require(all(row["result"] == "not_run" and row["family"] == source_family(row["id"])
                       and row["selection"] in SELECTIONS for row in rows), "invalid discovery result")
    result = reconcile(
        [row["id"] for row in rows],
        translated=[row["id"] for row in rows if row["translated_case"] is not None],
        skipped=[row["id"] for row in rows if row["selection"] != "ready"],
    )
    for family in FAMILIES:
        selected = [row for row in rows if row["family"] == family]
        result[family].update(
            e8_assigned=sum(bool(row.get("e8_assignment")) for row in selected),
            selection=dict(Counter(row["selection"] for row in selected)),
        )
    return result


def sources(counts, families=None):
    """Keep the F01 file inventory separate from native example counts."""
    inventory = {kind: dict(files=counts[kind], status="not_collected", examples=None)
                 for kind in ("ce_spec", "ce_jest", "ce_qa_file")}
    qa = inventory["ce_qa_file"]
    if families is None:
        qa["status"] = "blocked"
        return inventory
    ledger.fields(families, FAMILIES)
    declared = Counter(map(source_family, pinned()))
    fields = ("collected", "attempted", "translated", "skipped", "not_run", "unassigned")
    for family, row in families.items():
        ledger.require(
            all(type(row[key]) is int and row[key] >= 0 for key in fields)
            and declared[family] == row["collected"] == row["translated"] + row["unassigned"]
            == row["attempted"] + row["skipped"] + row["not_run"]
            and row["attempted"] == 0,
            "inconsistent QA discovery totals",
        )
    examples = {key: sum(row[key] for row in families.values()) for key in fields}
    ledger.require(examples["collected"] == counts["qa"], "QA source count drift")
    qa.update(status="collected", examples=examples)
    return inventory


def command(args, cwd, env, stage):
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"{stage} unavailable or failed") from error


def discover(source, plan, tag=None):
    def git(*args):
        return command(["git", "--no-lazy-fetch", "--no-replace-objects", *args], source, None, "pinned Git source")

    ledger.require(git("rev-parse", "HEAD").decode().strip() == ledger.CE, "unexpected CE revision")
    entries = {
        line.split("\t")[1]: line.split()[2]
        for line in git("ls-tree", "-r", ledger.CE, "qa/qa/specs/features/").decode().splitlines()
    }
    ledger.require(
        all(entries.get(row["ce_source"].split("#")[0]) == row["ce_blob"] for row in plan.values()),
        "QA source changed",
    )
    with tempfile.TemporaryDirectory() as path:
        root = Path(path).resolve()
        allow = ("PATH", "GEM_HOME", "GEM_PATH", "BUNDLE_PATH", "RUBYLIB", "LD_LIBRARY_PATH")
        env = {k: os.environ[k] for k in allow if k in os.environ}
        env.update(
            HOME=str(root),
            TMPDIR=str(root),
            LANG="C.UTF-8",
            LC_ALL="C.UTF-8",
            TZ="UTC",
            BUNDLE_FROZEN="true",
            BUNDLE_WITHOUT="development:ci",
            BUNDLE_AUTO_INSTALL="false",
            BUNDLE_DISABLE_VERSION_CHECK="true",
            QA_RSPEC_DRY_RUN="true",
        )
        ledger.require(
            command(["ruby", "--disable-gems", "-e", "print RUBY_VERSION"], root, env, "ruby").decode() == RUBY,
            "Ruby drift",
        )
        source_data = git("archive", "--format=tar", ledger.CE, *INPUTS)
        with tarfile.open(fileobj=io.BytesIO(source_data), mode="r:") as archive:
            archive.extractall(root, filter="data")
        qa = root / "qa"
        ledger.require(
            (root / "VERSION").read_text().strip() == "19.6.2"
            and (root / ".ruby-version").read_text().strip() == RUBY
            and ledger.digest((qa / "Gemfile.lock").read_bytes()) == GEMS,
            "unexpected QA dependencies",
        )
        ledger.require(
            command(["bundle", "--version"], qa, env, "bundle")
            .decode()
            .strip()
            .removeprefix("Bundler version ")
            == BUNDLER,
            "Bundler drift",
        )
        command(["bundle", "check"], qa, env, "locked QA gems")
        controls.missing(qa, env, command)
        shared = controls.shared(qa, env, command)
        out = root / "examples.json"
        args = [
            "bundle",
            "exec",
            "rspec",
            "--dry-run",
            "--seed",
            "20261",
            "--require",
            str(controls.EXPORT),
            "--format",
            "GitCrabDeclarations",
            "--out",
            str(out),
        ]
        if tag is not None:
            ledger.require(re.fullmatch(r"[a-z][a-z0-9_]*", tag), "invalid tag")
            args.extend(["--tag", tag])
        command(
            [*args, *("qa/specs/features/" + family for family in FAMILIES)],
            qa,
            env,
            "RSpec collection",
        )
        rows = catalog(ledger.decode(ledger.read_file(root, out.name)), plan.keys())
        for row in rows:
            upstream = plan[row["id"]]
            definition = row["definition"].split("#L")[0]
            for site in [row["definition"], *row["included"]]:
                path, line = site.split("#L")
                ledger.require(
                    path in entries and int(line) <= len((root / path).read_bytes().splitlines()),
                    "missing RSpec source",
                )
            row.update(
                definition_blob=entries[definition],
                declaration_blob=upstream["ce_blob"],
                e8_assignment=upstream.get("e8_assignment"),
                scenario_ids=upstream["scenario_ids"],
                required_legs=upstream["required_legs"],
            )
        return runnable(rows), dict(shared=shared, missing_dependency="blocked_as_expected")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tag")
    args = parser.parse_args()
    ledger.require(not args.out.resolve().is_relative_to(ledger.ROOT), "keep evidence outside checkout")
    scope, plan = read_plan(args.scope)
    report = dict(
        version=1,
        ce_sha=ledger.CE,
        gitcrab_sha=scope["gitcrab_sha"],
        scope_approved=scope["approved"],
        plan_sha256=scope["plan_sha256"],
        scope_sha256=ledger.digest(ledger.encode(scope)),
        ruby=RUBY,
        bundler=BUNDLER,
        gems_sha256=GEMS,
        tag=args.tag,
        seed=20261,
        behavioral_passes=0,
    )
    try:
        rows, checks = discover(args.ce_source, plan, args.tag)
        families = totals(rows)
        report.update(status="collected", controls=checks, families=families, examples=rows,
                      sources=sources(scope["counts"], families))
    except ZeroSelection as error:
        families = totals(error.examples)
        report.update(status="blocked", blocker=str(error), families=families, examples=error.examples,
                      sources=sources(scope["counts"], families))
    except ValueError as error:
        report.update(status="blocked", blocker=str(error), sources=sources(scope["counts"]))
    with args.out.open("xb") as stream:
        stream.write(ledger.encode(report))
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "examples"}, sort_keys=True
        )
    )
    return 0 if report["status"] == "collected" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
