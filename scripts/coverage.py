#!/usr/bin/env python3
"""Measure Linux Rust line coverage, including killed child servers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    "forge-server": "Cargo.toml",
    "forge-ce-web": "tools/ce/interop/ce-web/Cargo.toml",
    "forge-gitaly": "tools/ce/interop/gitaly/Cargo.toml",
    "forge-ce-work-items": "tools/ce/interop/ce-work-items/Cargo.toml",
}
SOURCES = tuple((Path(manifest).parent / "src").as_posix() + "/" for manifest in PACKAGES.values())
PAIRED = "migration_rehearsal::rollback::replay_confirmed_writes_after_a_crash"


def read_lcov(lines):
    files = {}
    current = None
    for line in lines:
        if line.startswith("SF:"):
            # The gateway includes shared modules through tools/ce/benchmark/server.
            path = (ROOT / line[3:].strip()).resolve()
            current = None
            if path.is_relative_to(ROOT):
                name = path.relative_to(ROOT).as_posix()
                if name.startswith(SOURCES) and name.endswith(".rs"):
                    current = files.setdefault(name, {})
        elif current is not None and line.startswith("DA:"):
            number, count = map(int, line[3:].split(",")[:2])
            current[number] = max(count, current.get(number, 0))
    return {path: counts for path, counts in files.items() if counts}


def line_totals(files):
    return (sum(n > 0 for lines in files.values() for n in lines.values()),
            sum(len(lines) for lines in files.values()))


def report(output, files):
    hit, total = line_totals(files)
    if not total:
        raise ValueError("No production coverage records")
    rate = {"line-rate": f"{hit / total:.8f}", "branch-rate": "0", "complexity": "0"}
    xml = ET.Element("coverage", rate | {
        "version": "1", "timestamp": str(int(time.time())),
        "lines-covered": str(hit), "lines-valid": str(total),
        "branches-covered": "0", "branches-valid": "0",
    })
    ET.SubElement(ET.SubElement(xml, "sources"), "source").text = "."
    package = ET.SubElement(ET.SubElement(xml, "packages"), "package", rate, name="GitCrab")
    classes = ET.SubElement(package, "classes")
    with (output / "rust.lcov").open("w") as lcov:
        for path, counts in sorted(files.items()):
            covered = sum(n > 0 for n in counts.values())
            klass = ET.SubElement(classes, "class", name=path, filename=path, attrib={
                "line-rate": f"{covered / len(counts):.8f}", "branch-rate": "0", "complexity": "0",
            })
            ET.SubElement(klass, "methods")
            lines = ET.SubElement(klass, "lines")
            print(f"SF:{path}", file=lcov)
            for number, count in sorted(counts.items()):
                ET.SubElement(lines, "line", number=str(number), hits=str(count))
                print(f"DA:{number},{count}", file=lcov)
            print(f"LF:{len(counts)}\nLH:{covered}\nend_of_record", file=lcov)
    ET.ElementTree(xml).write(output / "cobertura.xml", encoding="utf-8", xml_declaration=True)
    return f"{hit:,} / {total:,} lines ({hit / total:.2%}) in {len(files)} files"


def output_of(*args):
    return subprocess.check_output(args, text=True).strip()


def coverage_revisions():
    def head(root):
        top, revision = output_of("git", "-C", root, "rev-parse", "--show-toplevel", "HEAD").splitlines()
        if Path(top).resolve() != root or not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("Invalid coverage checkout")
        return revision

    server = head(ROOT)
    compat = head(ROOT / "tools/ce")
    link = output_of("git", "-C", ROOT, "ls-tree", server, "--", "tools/ce")
    if link != f"160000 commit {compat}\ttools/ce":
        raise ValueError("tools/ce revision does not match the server gitlink")
    return server, compat


def binary_summary(binary, production):
    if (str(binary) not in production or binary.is_symlink()
            or not binary.is_file() or not os.access(binary, os.X_OK)):
        raise ValueError(f"Expected production executable {binary.name}")
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return f"- Instrumented `{binary.name}` SHA-256 `{digest}`"


def objects(command, package, harness=None):
    artifacts = set()
    for line in output_of(*command, "--message-format=json-render-diagnostics").splitlines():
        item = json.loads(line)
        if item["reason"] != "compiler-artifact" or item["target"]["kind"] == ["custom-build"]:
            continue
        if Path(item["manifest_path"]).resolve() != ROOT / PACKAGES[package]:
            continue
        if item["executable"]:
            artifacts.add(item["executable"])
            if harness and item["target"]["kind"] == ["test"] and item["target"]["name"] == "server":
                shutil.copy2(item["executable"], harness)
        artifacts.update(f for f in item["filenames"] if f.endswith(".so"))
    if not artifacts:
        raise ValueError(f"No objects for {package}")
    return artifacts


def run_manual_bridge():
    start = time.monotonic()
    # Inherit FORGE_BIN and LLVM_PROFILE_FILE, and keep assertions enabled
    # even if the user's environment sets PYTHONOPTIMIZE.
    result = subprocess.run([sys.executable, "-E", "tests/compat/ci_manual_bridge_access.py"],
                            capture_output=True)
    try:
        report = json.loads(result.stdout) if not result.returncode else None
    except ValueError:
        report = None
    if (not isinstance(report, dict) or report.get("revocation_checked") is not True
            or report.get("target_pipelines") != 2):
        raise RuntimeError("Cross-project manual bridge scenario failed or incomplete")
    return ("- Cross-project manual bridge role matrix, revocation and two downstream links "
            f"passed in {time.monotonic() - start:.1f} seconds")


def run_tests(label, command):
    print(f"Testing {label}", flush=True)
    # Keep test output and disposable fixture data out of public logs.
    result = subprocess.run(command, capture_output=True, text=True, errors="replace")
    matches = re.findall(r"^test result: ok\. (\d+) passed; 0 failed; (\d+) ignored;", result.stdout, re.M)
    passed = sum(int(n) for n, _ in matches)
    ignored = sum(int(n) for _, n in matches)
    if result.returncode or not passed:
        names = re.findall(r"^test ([\w:]+) \.\.\. FAILED$", result.stdout, re.M)
        sites = re.findall(r"^thread [^\n]*? panicked at ((?:src|tests)/[\w/.-]+\.rs:\d+:\d+):$",
                           result.stdout, re.M)
        raise RuntimeError(f"{label} failed or ran no tests. Failed tests {names}. Locations {sites}")
    return f"- {label} passed {passed}, ignored {ignored}"


# Inspect production objects before merging in unit-test hits.
CHILD_PROBES = {
    "src/health.rs": "let mut cache = app.probe.checks.lock()",
    "tools/ce/interop/ce-web/src/main.rs": "let listener = tokio::net::TcpListener::bind(options.listen)",
    "tools/ce/interop/ce-web/src/pipeline_inputs.rs": 'id.split_once("/jobs/")',
    "tools/ce/interop/ce-web/src/pipeline_inputs/job.rs": "fetch_archive(gateway, self.job_archive_request(id)?)",
}


def child_hits(files):
    summary = []
    for path, marker in CHILD_PROBES.items():
        lines = (ROOT / path).read_text().splitlines()
        matches = [i for i, line in enumerate(lines, 1) if marker in line]
        if len(matches) != 1:
            raise ValueError(f"Expected one child coverage probe in {path}")
        number = matches[0]
        hits = files.get(path, {}).get(number, 0)
        if not hits:
            raise ValueError(f"No child process hits in {path}:{number}")
        summary.append(f"- `{path}:{number}` recorded {hits} hits")
    return summary


def measure(temp, output, prepare=False):
    start = time.time()
    server_revision, compat_revision = coverage_revisions()
    # Cargo only applies this wrapper to workspace members, excluding dependencies.
    wrapper = temp / "instrument"
    # dash drops Cargo's CARGO_BIN_EXE_forge-server variable because of the hyphen.
    wrapper.write_text('#!/usr/bin/env bash\nexec "$@" -C instrument-coverage -C llvm-args=-runtime-counter-relocation\n')
    wrapper.chmod(0o700)
    profiles = temp / "profiles"
    profiles.mkdir()
    # The integration harness embeds the absolute path of the server binary.
    # On hosted runners the checkout path is the same in every job.
    target = ROOT / "target" if prepare else temp.resolve() / "target"
    os.environ.update(RUSTC_WORKSPACE_WRAPPER=str(wrapper), CARGO_TARGET_DIR=str(target),
                      CARGO_PROFILE_DEV_DEBUG="0", CARGO_INCREMENTAL="0",
                      LLVM_PROFILE_FILE=str(profiles / "%8m%c.profraw"))
    production, tests = set(), set()
    summary = [f"## Rust coverage for {server_revision}", "",
               output_of("rustc", "--version"), output_of("postgres", "--version"), "",
               f"- tools/ce revision `{compat_revision}`"]
    for package, manifest in PACKAGES.items():
        args = ["--locked", "--all-features", "-p", package, "--manifest-path", manifest]
        production.update(objects(["cargo", "build", *args], package))
        harness = target / "debug/server-tests" if prepare and package == "forge-server" else None
        tests.update(objects(["cargo", "test", "--no-run", *args], package, harness))
        if package == "forge-server":
            summary.append(run_tests("Server unit", ["cargo", "test", *args, "--lib", "--bins"]))
            summary.append(run_tests("CLI", ["cargo", "test", *args, "--test", "server"]))
        else:
            summary.append(run_tests(package, ["cargo", "test", *args]))
    if not prepare:
        summary.append(run_tests("PostgreSQL", ["cargo", "test", "--locked", "-p", "forge-server", "--test", "server",
                                                "--", "--ignored", "--skip", PAIRED]))
    server = target / "debug/forge-server"
    gateway = target / "debug/forge-ce-web"
    summary.extend(binary_summary(binary, production) for binary in (server, gateway))
    os.environ["FORGE_BIN"] = str(server)
    summary.append(run_manual_bridge())
    if subprocess.run([sys.executable, "tests/smoke.py"], capture_output=True).returncode:
        raise RuntimeError("Git and PostgreSQL smoke failed")
    if subprocess.run([sys.executable, "tests/ce_web_gateway.py", gateway], capture_output=True).returncode:
        raise RuntimeError("CE web gateway loopback test failed")
    summary.extend(["- Git and PostgreSQL smoke passed", "- CE web gateway and job artifacts passed",
                    "- Paired CE crash replay, external Runner and browser checks excluded", ""])
    if prepare:
        # Keep each object once, including executables emitted by both Cargo commands.
        # The report job must use the exact instrumented objects, never a rebuild.
        names = {}
        for index, binary in enumerate(sorted(production | tests)):
            names[binary] = str(index)
            shutil.copyfile(binary, temp / str(index))
        listing = output_of(target / "debug/server-tests", "--ignored", "--skip", PAIRED,
                            "--list", "--format", "terse")
        (temp / "objects.json").write_text(json.dumps({
            "expected": [line.removesuffix(": test") for line in listing.splitlines()],
            "production": [names[path] for path in production],
            "tests": [names[path] for path in tests],
            "summary": summary, "start": start,
        }))
        return
    finish(temp, output, production, tests, summary, start)


def merge_shards(temp, output, count):
    data = json.loads((temp / "objects.json").read_text())
    passed = []
    for index in range(count):
        folder = temp / "profiles" / f"postgres-{index}"
        tests = (folder / "passed").read_text().splitlines()
        if not tests or not any(p.stat().st_size for p in folder.glob("*.profraw")):
            raise ValueError(f"Incomplete PostgreSQL coverage for shard {index}")
        passed.extend(tests)
    if sorted(passed) != sorted(data["expected"]):
        raise ValueError("PostgreSQL shards did not run the expected tests exactly once")
    summary = data["summary"] + [f"- PostgreSQL passed {len(passed)} across {count} shards"]
    finish(temp, output, {str(temp / name) for name in data["production"]},
           {str(temp / name) for name in data["tests"]}, summary, data["start"])


def finish(temp, output, production, tests, summary, start):
    host = re.search(r"^host: (.+)$", output_of("rustc", "-vV"), re.M)[1]
    llvm = Path(output_of("rustc", "--print", "sysroot")) / "lib/rustlib" / host / "bin"
    raw = sorted((temp / "profiles").rglob("*.profraw"))
    if not raw:
        raise ValueError("No LLVM profiles")
    inputs = temp / "inputs"
    inputs.write_text("".join(f"{p}\n" for p in raw))
    merged = temp / "rust.profdata"
    subprocess.run([llvm / "llvm-profdata", "merge", "-sparse", "-f", inputs, "-o", merged], check=True)

    def export(binaries):
        first, *rest = sorted(binaries)
        return read_lcov(output_of(llvm / "llvm-cov", "export", "-format=lcov", "-skip-branches", "-skip-functions",
                                   f"-instr-profile={merged}", first,
                                   *(f"-object={p}" for p in rest)).splitlines())

    files = export(production)
    summary.extend(child_hits(files))
    combined = export(production | tests)
    for source in SOURCES:
        if not any(path.startswith(source) for path in files):
            raise ValueError(f"Missing production files for {source}")
    for path, counts in files.items():
        for number in counts:
            counts[number] = max(counts[number], combined.get(path, {}).get(number, 0))
    output.mkdir(parents=True, exist_ok=True)
    summary += [report(output, files), "", f"Child readiness and gateway coverage verified. {len(raw)} profiles merged.",
                f"Elapsed time {time.time() - start:.0f} seconds."]
    (output / "summary.md").write_text("\n".join(summary) + "\n")
    print("\n".join(summary))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="Stage instrumented binaries for CI")
    mode.add_argument("--merge", type=int, metavar="SHARDS", help="Include CI PostgreSQL profiles")
    options = parser.parse_args()
    destination = options.output.resolve()
    os.chdir(ROOT)
    if options.prepare:
        destination.mkdir()
        measure(destination, None, prepare=True)
    elif options.merge is not None:
        if options.merge < 1:
            parser.error("Expected at least one shard")
        merge_shards(destination, destination / "report", options.merge)
    else:
        with tempfile.TemporaryDirectory(prefix="gitcrab-coverage-") as work:
            measure(Path(work), destination)
