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
import rspec_users as users


FIXTURES = ledger.ROOT / "tests/fixtures/ce-19.6.2"
FAMILIES = ("api", "browser_ui")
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


def resolve(rows, expected):
    ledger.require(rows, "zero examples collected or selected")
    ledger.require(
        len(rows) == len(expected) and {r["id"] for r in rows} == expected,
        "missing, duplicate or unrecognized example",
    )
    resolved = []
    for row in sorted(rows, key=lambda item: item["id"]):
        name = row["id"]
        family = name.split("/")[4]
        ledger.require(
            family in FAMILIES
            and re.fullmatch(SPEC, row["file"])
            and type(row["line"]) is int
            and row["line"] > 0
            and all(re.fullmatch(SPEC + r":[1-9][0-9]*", site) for site in row["included"])
            and row["selection"] in ("ready", "pending", "skipped", "filtered")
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
    ledger.require(
        any(entry["selection"] == "ready" for entry in resolved), "zero runnable examples selected"
    )
    return resolved


def totals(rows):
    result = {}
    for family in FAMILIES:
        selected = [row for row in rows if row["family"] == family]
        translated = sum(row["translated_case"] is not None for row in selected)
        result[family] = dict(
            collected=len(selected),
            attempted=0,
            translated=translated,
            e8_assigned=sum(bool(row.get("e8_assignment")) for row in selected),
            skipped=sum(row["selection"] != "ready" for row in selected),
            unassigned=len(selected) - translated,
            selection=dict(Counter(row["selection"] for row in selected)),
        )
    return result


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
        return command(["git", "--no-lazy-fetch", *args], source, None, "pinned Git source")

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
            command(["ruby", "-e", "print RUBY_VERSION"], qa, env, "ruby").decode() == RUBY,
            "Ruby drift",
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
        out = root / "examples.json"
        args = [
            "bundle",
            "exec",
            "rspec",
            "--dry-run",
            "--seed",
            "20261",
            "--require",
            str(Path(__file__).with_name("rspec_export.rb").resolve()),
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
        rows = resolve(ledger.decode(out.read_bytes()), plan.keys())
        for row in rows:
            upstream = plan[row["id"]]
            definition, line = row["definition"].split("#L")
            ledger.require(
                definition in entries
                and int(line) <= len((root / definition).read_bytes().splitlines()),
                "missing RSpec source",
            )
            row.update(
                definition_blob=entries[definition],
                declaration_blob=upstream["ce_blob"],
                e8_assignment=upstream.get("e8_assignment"),
                scenario_ids=upstream["scenario_ids"],
                required_legs=upstream["required_legs"],
            )
        return rows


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
        rows = discover(args.ce_source, plan, args.tag)
        report.update(status="collected", families=totals(rows), examples=rows)
    except ValueError as error:
        report.update(status="blocked", blocker=str(error))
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
