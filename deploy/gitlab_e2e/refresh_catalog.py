"""Reproduce the pinned CE declaration inventory without running examples."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests/fixtures/ce-19.6.2"
DECLARATIONS = Path(__file__).with_name("declarations.json")
PIN = "1d622aeef067af01274e9569ac3760c8c15c7e1d"


def git(path, *args):
    return subprocess.check_output(["git", "-C", path, *args], text=True, timeout=30).strip()


def collect(root: Path) -> dict[str, bytes]:
    tools = REPO / "tools/ce"
    source = root / "source"
    for path, pin in ((source, PIN), (tools, git(REPO, "rev-parse", "HEAD:tools/ce"))):
        if git(path, "rev-parse", "HEAD") != pin or git(path, "status", "--porcelain"):
            raise ValueError(f"Expected clean pinned checkout for {path.name}")
    qa = source / "qa"
    bodies = {}
    with tempfile.TemporaryDirectory(dir=root) as work:
        env = {
            "PATH": f"{root / 'ruby/bin'}:{os.environ['PATH']}", "HOME": work, "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0", "QA_RSPEC_DRY_RUN": "true", "QA_CREATE_UNIQUE_TEST_USERS": "false",
            "QA_NO_ADMIN_ENV": "true", "WEBDRIVER_HEADLESS": "true", "BUNDLE_GEMFILE": str(qa / "Gemfile"),
            "BUNDLE_PATH": str(root / "gems"), "BUNDLE_FROZEN": "true",
        }
        for suite in ("api", "browser_ui"):
            output = Path(work) / f"{suite}.metadata.json"
            subprocess.run(
                [root / "ruby/bin/bundle", "exec", "ruby", "bin/qa", "Test::Instance::All",
                 "http://127.0.0.1:4141", "--test-metadata-only", "--", f"qa/specs/features/{suite}",
                 "--seed", "20261", "--require", tools / "qa/qa_metadata.rb",
                 "--format", "GitRustQAMetadata", "--out", output],
                env=env, cwd=qa, check=True, timeout=300, capture_output=True,
            )
            bodies[suite] = output.read_bytes()
    return bodies


def refresh(root: Path, *, check: bool) -> None:
    sources = json.loads((FIXTURES / "ce-qa-19.6.2.json").read_bytes())["declaration_sources"]
    ids = json.loads((FIXTURES / "ce-19.6.2-contract-ids.json").read_bytes())["qa"]
    rows = []
    for suite, body in collect(root).items():
        if sha256(body).hexdigest() != sources[suite]["extended_metadata_sha256"]:
            raise ValueError(f"Unexpected {suite} metadata SHA-256")
        rows.extend(json.loads(body))
    rows.sort(key=lambda row: row["id"])
    if len(ids) != 368 or len(set(ids)) != 368 or [row["id"] for row in rows] != ids:
        raise ValueError("Expected all 368 pinned RSpec IDs exactly once")
    fields = ("id", "full_description", "line", "declared_tags")
    lines = [json.dumps({k: row[k] for k in fields}, ensure_ascii=False, separators=(",", ":")) for row in rows]
    data = ("[\n  " + ",\n  ".join(lines) + "\n]\n").encode()
    if check:
        if data != DECLARATIONS.read_bytes():
            raise ValueError("The declaration inventory is stale")
    else:
        DECLARATIONS.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="directory prepared by prepare-gitlab-qa.sh")
    parser.add_argument("--check", action="store_true", help="compare without rewriting declarations.json")
    args = parser.parse_args()
    try:
        refresh(args.root.resolve(), check=args.check)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print("Verified 368 original RSpec declarations. No examples were executed.")


if __name__ == "__main__":
    main()
