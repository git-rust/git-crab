"""Fail closed when the native QA runner loses examples or ignores a missing dependency."""

from pathlib import Path
import subprocess

import ledger


FIXTURE = Path(__file__).with_name("rspec_fixture.rb")
EXPORT = Path(__file__).with_name("rspec_export.rb").resolve()
EXPECTED = {
    "project access owner reads one project": ("1:1:1", 4, "ready"),
    "project access guest reads one project": ("1:2:1", 4, "ready"),
    "project access needs provisioning": ("1:3", 14, "skipped"),
    "project access awaits review": ("1:4", 15, "pending"),
}


def missing(qa, env, command):
    script = Path(__file__).with_name("rspec_missing.rb").resolve()
    try:
        command(["ruby", "--disable-gems", str(script)], qa, env, "missing dependency control")
    except ValueError as error:
        cause = error.__cause__
        if isinstance(cause, subprocess.CalledProcessError) and cause.returncode == 43:
            return
        raise
    raise ValueError("missing dependency did not block the runner")


def check(unfiltered, tagged, empty):
    def index(rows, mode):
        error = "shared RSpec example or selection drift"
        ledger.require(isinstance(rows, list) and len(rows) == len(EXPECTED), error)
        examples = {}
        for row in rows:
            ledger.require(isinstance(row, dict) and row.get("title") in EXPECTED, error)
            suffix, line, selection = EXPECTED[row["title"]]
            shared = selection == "ready"
            selected = "filtered" if mode == "empty" or (mode == "tagged" and not shared) else selection
            name = row.get("id")
            ledger.require(
                name == f"./rspec_fixture.rb[{suffix}]"
                and name not in examples and row.get("file") == "./rspec_fixture.rb"
                and type(row.get("line")) is int and row["line"] == line
                and row.get("included") == (["./rspec_fixture.rb:10"] if shared else [])
                and row.get("selection") == selected, error,
            )
            examples[name] = dict(id=name, title=row["title"], line=line, included=row["included"],
                                  selection=selected)
        return examples

    before, after, none = index(unfiltered, "all"), index(tagged, "tagged"), index(empty, "empty")
    return [dict(before[name], tagged=after[name]["selection"], empty=none[name]["selection"])
            for name in sorted(before)]


def shared(qa, env, command, *, runner=("bundle", "exec", "rspec")):
    fixture = FIXTURE.read_bytes()
    with (qa / FIXTURE.name).open("xb") as target:
        target.write(fixture)
    runs = []
    for mode, tags in (("all", []), ("selected", ["--tag", "selected"]), ("empty", ["--tag", "no_match"])):
        out = qa.parent / f"fixture-{mode}.json"
        command(
            [*runner, "--options", "/dev/null", "--dry-run", "--seed", "20261",
             "--require", str(EXPORT), "--format", "GitCrabDeclarations", "--out", str(out),
             *tags, "./" + FIXTURE.name],
            qa, env, f"shared RSpec fixture ({mode})",
        )
        runs.append(ledger.decode(ledger.read_file(out.parent, out.name)))
    return dict(fixture_sha256=ledger.digest(fixture), examples=check(*runs))
