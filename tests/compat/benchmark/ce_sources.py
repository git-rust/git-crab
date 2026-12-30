"""Read data from the pinned Git object database, never executing CE code."""

import re
import subprocess
from collections import Counter

from owners import contract, domain, source_component

PIN = "1d622aeef067af01274e9569ac3760c8c15c7e1d"
VERSION = "19.6.2"
SCHEMA = "public/-/graphql/introspection_result.json"
CONFIG = "config/gitlab.yml.example"
FAMILIES = {
    "app/models/": "model",
    "app/validators/": "validator",
    "app/services/": "service",
    "app/controllers/": "controller",
    "app/policies/": "policy",
    "app/workers/": "worker",
    "app/mailers/": "mailer",
    "app/graphql/": "graphql",
    "lib/api/": "api",
    "app/assets/javascripts/": "frontend",
    "app/views/": "view",
    "app/": "app",
    "lib/gitlab/ci/": "ci",
    "lib/tasks/": "cli",
    "bin/": "cli",
    "lib/": "library",
    "db/migrate/": "migration",
    "db/post_migrate/": "post_migration",
    "db/gitlab_schemas/": "schema",
    "config/feature_flags/": "feature",
    "config/routes": "routes",
    "config/authz/": "authorization",
    "spec/fixtures/api/schemas/": "schema",
    "spec/frontend/": "jest",
    "spec/": "spec",
    "qa/qa/specs/": "qa_file",
}
STRUCTURES = (
    "db/structure.sql",
    "db/ci_structure.sql",
    "db/mr_diff_structure.sql",
    "db/sec_structure.sql",
)
FLAGS = {"beta", "development", "experiment", "gitlab_com_derisk", "ops", "wip", "worker"}
RUBY = {
    "method": r"def\s+([^\s(;]+)",
    "relation": r"((?:has_many|has_one|belongs_to|has_and_belongs_to_many)\w*[!?]?)",
    "validation": r"(validate\w*[!?]?)",
    "policy_rule": r"(?:condition|rule|enable|prevent)\b(.*)",
    "api_route": (r"(?:get|put|post|patch|delete|head)\s+"
                  r"(?:['\"][^'\"]+['\"]|(?:[a-z_]+:[^#]*\s+)?do(?=\s*(?:#.*)?$))"),
}
LEXICAL = {k: re.compile(v) for k, v in RUBY.items()}
SQL = re.compile(r"^CREATE (?:UNIQUE )?(TABLE|VIEW|INDEX|SEQUENCE|FUNCTION|TRIGGER|TYPE) (\S+)")
GRAPH = re.compile(r"^\s*(?:mutation|query|subscription)\s+(\w+)", re.MULTILINE)


def family(path):
    if path in STRUCTURES:
        return "structure"
    if path == CONFIG:
        return "service_config"
    if path.startswith("config/feature_flags/") and not path.endswith(".yml"):
        return "feature_support"
    if path == SCHEMA:
        return "schema"
    return next((area for prefix, area in FAMILIES.items() if path.startswith(prefix)), None)


def flag(data):
    fields = dict(re.findall(rb"^(type|name|default_enabled):\s*([\w-]+)", data, re.MULTILINE))
    mode = fields.get(b"type", b"").decode()
    default = fields.get(b"default_enabled")
    known = mode in FLAGS and default in (b"true", b"false") and b"name" in fields
    return {
        "name": fields.get(b"name", b"").decode(),
        "type": mode,
        "default": {b"true": True, b"false": False}.get(default),
        "review": "declared" if known else "unknown_flag",
        "type_line": next(
            (n for n, s in enumerate(data.splitlines(), 1) if s.startswith(b"type:")), None
        ),
    }


def declaration_key(kind, match):
    if kind in {"policy_rule", "api_route"}:
        return match[0].strip()
    if kind not in {"validation", "relation"}:
        return match[1]
    # Consume the full Ruby name before considering its first argument.
    # Keyword labels and computed arguments are still unresolved lexical hints.
    name = match[1]
    tail = match.string[match.end():]
    if tail.startswith(":") and not tail.startswith("::"):
        return name + ":"
    args = tail.lstrip().removeprefix("(").lstrip()
    if symbol := re.match(r":([a-zA-Z_]\w*[!?]?)(?=\s|,|\)|$)", args):
        return symbol[1]
    if literal := re.match(r"""(['"])([a-zA-Z_]\w*[!?]?)\1(?=\s|,|\)|$)""", args):
        return literal[2]
    if name == "validates":
        if option := re.match(r"([a-zA-Z_]\w*):(?=\s|$)", args):
            return name + " " + option[1] + ":"
    if name == "validates_with":
        if constant := re.match(r"(?:::)?[A-Z]\w*(?:::[A-Z]\w*)*(?=\s|,|\)|$)", args):
            return constant[0]
    return name


def declarations(path, data):
    if path in STRUCTURES:
        for i, line in enumerate(data.decode().splitlines(), 1):
            if match := SQL.match(line):
                yield "ddl", " ".join(match.groups()), i
        return
    if path == CONFIG:
        for i, line in enumerate(data.decode().splitlines(), 1):
            if line.startswith("development:"):
                break
            if (match := re.match(r"^  (\w+):", line)) and match[1] not in {
                "gitlab",
                "shared",
                "extra",
                "shutdown",
                "repositories",
                "encrypted_settings",
                "git",
                "webpack",
            }:
                yield "optional_service", match[1], i
        return
    if not path.endswith(".rb") or path.startswith(("qa/", "spec/")):
        return
    for i, line in enumerate(data.decode(errors="replace").splitlines(), 1):
        for kind, pattern in LEXICAL.items():
            if kind == "policy_rule" and not path.startswith("app/policies/"):
                continue
            if kind == "api_route" and not path.startswith("lib/api/"):
                continue
            if match := pattern.match(line.lstrip()):
                yield kind, declaration_key(kind, match), i
                break


def git(repo):
    return ["git", "-C", str(repo), "--no-lazy-fetch"]


def tree(repo):
    def read(*args):
        return subprocess.check_output([*git(repo), *args], text=True).strip()

    if read("rev-parse", "HEAD") != PIN or read("show", PIN + ":VERSION") != VERSION:
        raise ValueError("unexpected GitLab version or revision")
    entries = {}
    for line in read("ls-tree", "-r", PIN).splitlines():
        details, path = line.split("\t", 1)
        if details.split()[1] == "blob" and family(path):
            entries[path] = details.split()[2]
    required = {"app/models/project.rb", "lib/api/api.rb", CONFIG, SCHEMA, *STRUCTURES}
    if not required <= entries.keys():
        raise ValueError("missing CE source files")
    return entries


def blobs(repo, entries):
    with subprocess.Popen(
        [*git(repo), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as proc:
        for path, oid in entries.items():
            proc.stdin.write((oid + "\n").encode())
            proc.stdin.flush()
            info = proc.stdout.readline().decode().split()
            if len(info) != 3 or info[:2] != [oid, "blob"]:
                raise ValueError(f"unavailable pinned CE object for {path}")
            data = proc.stdout.read(int(info[2]))
            if proc.stdout.read(1) != b"\n":
                raise ValueError(f"truncated CE object for {path}")
            yield path, data
        proc.stdin.close()
        if proc.wait() != 0:
            raise ValueError("failed to read CE sources")


def source_suite(kind, path):
    # A Ruby method or validation belongs to the same driver as its enclosing file.
    area = family(path) or kind
    if area in ("spec", "jest", "qa_file"):
        return "T01"
    if (
        area == "graphql"
        or path in (SCHEMA, "app/controllers/graphql_controller.rb")
        or path.startswith("lib/gitlab/graphql/")
    ):
        return "T03"
    if area in ("frontend", "view"):
        return "T04"
    if area in ("api", "api_route", "controller", "routes", "schema"):
        return "T02"
    return "T05"


def source_row(kind, key, path, line):
    if kind in ("structure", "ddl", "migration", "post_migration") or path.startswith("db/"):
        owner, hint = "D02", "database"
    else:
        owner, hint = domain("source", path.split("/")[-1] if kind == "feature" else key, {})
        if hint == "unclassified":
            owner, hint = source_component(path)
    suite = source_suite(kind, path)
    row = contract("ce_" + kind, key, f"{path}#L{line}", owner, suite, hint)
    if path.rsplit("/", 1)[-1] in (".gitkeep", ".keep", ".gitignore", ".gitattributes"):
        row.update(disposition="support", routing_hint="repository_metadata", severity="P2")
    return row


def discover(repo, entries, operations, roots):
    for path, data in blobs(repo, entries):
        kind = family(path)
        row = source_row(kind, path, path, 1)
        row["ce_blob"] = entries[path]
        if kind == "feature" and path.endswith(".yml"):
            row["flag"] = flag(data)
        yield row
        if path == SCHEMA:
            parent = None
            for n, line in enumerate(data.decode().splitlines(), 1):
                if line.startswith('          "name": "'):
                    parent = line.split('"')[3]
                if line.startswith('              "name": "') and parent in (
                    "Query",
                    "Mutation",
                    "Subscription",
                ):
                    name = parent + "." + line.split('"')[3]
                    if name in roots:
                        raise ValueError("duplicate CE root " + name)
                    roots[name] = f"{path}#L{n}"
        if path.endswith(".graphql") and path.startswith(
            ("app/assets/javascripts/", "app/graphql/queries/")
        ):
            text = data.decode()
            for match in GRAPH.finditer(text):
                if match[1] in operations:
                    raise ValueError("duplicate CE operation " + match[1])
                operations[match[1]] = (
                    path,
                    text.count("\n", 0, match.start(1)) + 1,
                    "@client" in text,
                )
        seen = Counter()
        for category, symbol, line in declarations(path, data):
            seen[category, symbol] += 1
            key = f"{path}#{symbol}@{seen[category, symbol]}"
            yield source_row(category, key, path, line)


# CE 19.6.2 mounts these declarations once per resource in the same literal loop.
# The values pin the complete Ruby source, class, loop and pluralized resource lines.
RESOURCE_LOOPS = {
    "lib/api/access_requests.rb": ("66dc1f5e7cd0bccc3ee21193e9ec5fb1a44b192c", "API::AccessRequests", 13, 24, {
        36: 'get ":id/access_requests"',
        58: 'post ":id/access_requests"',
        93: "put ':id/access_requests/:user_id/approve'",
        117: 'delete ":id/access_requests/:user_id"',
    }),
    "lib/api/badges.rb": ("e0b577cd682b8a1d951ffad7280b58a82a05130b", "API::Badges", 24, 32, {
        49: 'get ":id/badges"',
        74: 'get ":id/badges/render"',
        106: 'get ":id/badges/:badge_id"',
        128: 'post ":id/badges"',
        155: 'put ":id/badges/:badge_id"',
        183: 'delete ":id/badges/:badge_id"',
    }),
    "lib/api/invitations.rb": ("3f9b70c0c654bb40ef834c310af807e223c95f78", "API::Invitations", 31, 35, {
        80: 'post ":id/invitations"',
        109: 'get ":id/invitations"',
    }),
    "lib/api/resource_access_tokens.rb": (
        "e721e26f7224c88de801a9f3f1a94fc496f8fd85", "API::ResourceAccessTokens", 16, 17, {
            29: 'get ":id/access_tokens"',
            60: 'get ":id/access_tokens/:token_id"',
            87: "delete ':id/access_tokens/:token_id'",
            137: "post ':id/access_tokens'",
            174: "post ':id/access_tokens/:token_id/rotate'",
        }),
}
MOUNT_BLOB = "5c5c1f7186427626661064714f2dfada51dbcf64"


def resource_pairs():
    for path, (_, _, _, _, declarations) in RESOURCE_LOOPS.items():
        for line, symbol in declarations.items():
            verb, literal = symbol.split(" ", 1)
            source = source_row("api_route", f"{path}#{symbol}@1", path, line)
            targets = [["rest", f"{verb.upper()} /{resource}/{literal[1:-1]}"] for resource in ("groups", "projects")]
            yield source, targets
