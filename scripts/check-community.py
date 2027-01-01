"""Check contributor entry points and local Markdown links without network access."""

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = (
    "README.md",
    "README.ru.md",
    "CHANGELOG.md",
    "CLEANUP_PLAN.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    "SUPPORT.md",
    "ACCESSIBILITY.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
)
GUIDES = {
    "deploy": "README.md",
    "docs": "compatibility.md",
    "qa": "native-qa.md",
    "qa/gitlab_e2e": "README.md",
    "tests/compat": "README.md",
    "tests/visual": "README.md",
    "tools/frontend": "README.md",
}
FORMS = ("bug", "compatibility", "feature", "config")
SKILLS = (
    "antislop",
    "antislop-code",
    "antislop-human",
    "antislop-ui",
    "gitcrab-contribute",
    "gitcrab-rust-change",
    "gitcrab-ce-ui",
    "gitcrab-ce-compare",
    "gitcrab-release-check",
)
LINK = re.compile(r"\]\(([^\s)]+)")


def check_document(name):
    source = ROOT / name
    if source.is_symlink() or not source.is_file():
        yield f"{name}:1: missing regular file"
        return
    fence = None
    for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        prefix = line.lstrip()[:3]
        if prefix == fence:
            fence = None
        elif fence:
            continue
        elif prefix in ("```", "~~~"):
            fence = prefix
        else:
            for url in LINK.findall(line):
                path = url.split("#")[0].split("?")[0]
                if not path or re.match(r"[a-zA-Z][\w+.-]*:|//", path):
                    continue
                target = (source.parent / unquote(path)).resolve()
                if target.is_relative_to(ROOT / "tools/ce"):
                    yield f"{name}:{line_no}: link into optional submodule {url}"
                elif not target.is_relative_to(ROOT) or not target.exists():
                    yield f"{name}:{line_no}: broken or out-of-tree link {url}"


def check_skill(name):
    directory = Path(".agents/skills") / name
    alias = Path(".claude/skills") / name
    source = directory / "SKILL.md"
    if (ROOT / directory).resolve() != ROOT / directory:
        yield f"{directory}:1: expected a project directory"
        return
    if not (ROOT / alias).is_symlink() or (ROOT / alias).resolve() != ROOT / directory:
        yield f"{alias}:1: expected a link to {directory}"
    yield from check_document(source)
    if not (ROOT / source).is_file() or (ROOT / source).is_symlink():
        return
    # Project skills use plain, single-line name and description fields.
    parts = (ROOT / source).read_text(encoding="utf-8").split("---\n", 2)
    if len(parts) != 3 or parts[0] or not parts[2].strip():
        yield f"{source}:1: expected front matter and instructions"
        return
    fields = parts[1].splitlines()
    if [v for v in fields if v.startswith("name:")] != [f"name: {name}"]:
        yield f"{source}:2: name must match {name}"
    if not any(v.startswith("description: ") and v[13:].strip() for v in fields):
        yield f"{source}:3: missing description"


def problems():
    for name in DOCUMENTS:
        yield from check_document(name)
    for folder, entry in GUIDES.items():
        directory = ROOT / folder
        if not directory.is_dir() or directory.resolve() != directory:
            yield f"{folder}:1: expected a project directory"
            continue
        for guide in sorted({directory / entry, *directory.glob("*.md")}):
            yield from check_document(guide.relative_to(ROOT))
    for name in FORMS:
        path = Path(f".github/ISSUE_TEMPLATE/{name}.yml")
        if (ROOT / path).is_symlink() or not (ROOT / path).is_file():
            yield f"{path}:1: missing issue template"
    for location in (".agents/skills", ".claude/skills"):
        directory = ROOT / location
        if directory.resolve() != directory:
            yield f"{location}:1: expected a directory inside the checkout"
            continue
        for entry in sorted(directory.glob("*")):
            if entry.name not in SKILLS and (entry.is_symlink() or entry.is_dir()):
                yield f"{location}/{entry.name}:1: unexpected skill directory"
    for name in SKILLS:
        yield from check_skill(name)


if __name__ == "__main__":
    errors = list(problems())
    if errors:
        sys.exit("\n".join(errors))
    print("Verified contributor documents, local links, issue templates and agent skills.")
