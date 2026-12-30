"""Compile a pinned, offline CE scope. No rows from this compiler count as passes."""

import argparse
import csv
import hashlib
import io
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

import ce_sources as ce
from owners import EXPECTED, GAP_ANCHORS, GAPS, LEGS, contract, domain, normalize

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = "tests/fixtures/ce-19.6.2"
HEADER = ["family", "contract", "scenario", "roles", "expected", "client", "applicability"]
PLAN = "6ad46144110e758722b3244676aa53a4ba72f5dfead125a1be380d15479ba57e"
VERSION = 1


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def dumps(value):
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode()


def assignments(data, wanted):
    reader = csv.DictReader(io.StringIO(data.decode("utf-8")), delimiter="\t")
    if reader.fieldnames != HEADER:
        raise ValueError("unexpected E8 inventory header")
    rows = {}
    for entry in reader:
        if None in entry or not all(entry.values()) or entry["applicability"] != "required":
            raise ValueError("incomplete E8 contract")
        family = entry["family"]
        key = ("web_state" if family == "web" else family, entry["contract"])
        if key in rows:
            raise ValueError(f"duplicate E8 assignment {key}")
        if any(
            (entry[k] == "unassigned") != (entry["scenario"] == "unassigned") for k in HEADER[3:6]
        ):
            raise ValueError(f"incomplete E8 assignment {key}")
        rows[key] = entry
    if rows.keys() != wanted:
        raise ValueError(f"E8 keys changed {sorted(rows.keys() ^ wanted)[:4]}")
    return rows


def catalogs(inputs):
    def read(path):
        data = (ROOT / path).read_bytes()
        inputs[path] = hashlib.sha256(data).hexdigest()
        return data

    def load(name):
        return json.loads(read(f"{FIXTURES}/{name}.json"), object_pairs_hook=unique)

    base = load("ce-19.6.2-contract-ids")
    api = load("ce-19.6.2-registered-routes")
    pages = load("ce-page-entries")
    if (api["version"], api["release"], pages["ce_revision"], pages["version"]) != (
        ce.VERSION,
        "CE",
        ce.PIN,
        ce.VERSION,
    ):
        raise ValueError("fixture revision changed")
    web = {}
    for record in csv.DictReader(
        io.StringIO(read(f"{FIXTURES}/ce-web-routes.tsv").decode()), delimiter="\t"
    ):
        name = f"{record['family']}/{record['state']}"
        if name in web:
            raise ValueError(f"duplicate web state {name}")
        web[name] = record
    base["rest"] = [" ".join(pair) for pair in api["routes"]]
    base["web_state"] = list(web)
    base["page_entry"] = pages["entries"]
    base["gap"] = json.loads(read("tools/e8/coverage.json"), object_pairs_hook=unique)["missing"]
    if set(base) != set(EXPECTED) or set(base["gap"]) != set(GAPS):
        raise ValueError("unexpected catalog or changed capability gaps")
    for kind, keys in base.items():
        if not len(set(keys)) == len(keys) == EXPECTED[kind][0]:
            raise ValueError(f"duplicate or missing {kind} contracts")
    if len(set(map(normalize, base["rest"]))) != len(base["rest"]):
        raise ValueError("ambiguous parameterized REST paths")
    return base, web


def web_anchor(row, entries):
    entry = row["action"] if row["entry"] == "=" else row["entry"]
    path = f"app/assets/javascripts/pages/{entry}/index.js"
    template = f"app/views/{row['template']}.html.haml"
    return next((p for p in (path, template, "config/routes.rb") if p in entries), None)


def baseline(base, web, e8, entries, operations, roots):
    paths = {k: x[0] for k, x in operations.items()}
    pages = {
        "pages."
        + path.removeprefix("app/assets/javascripts/pages/")
        .removesuffix("/index.js")
        .replace("/", "."): path
        for path in entries
        if path.startswith("app/assets/javascripts/pages/") and path.endswith("/index.js")
    }
    for kind, keys in (
        ("graphql_operations", operations),
        ("graphql_roots", roots),
        ("page_entry", pages),
    ):
        if set(base[kind]) != keys.keys():
            raise ValueError(f"CE source mismatch for {kind}")
    for kind, keys in base.items():
        assigned = 0
        for key in sorted(keys):
            evidence = "source"
            if kind == "gap":
                suite, area = GAPS[key]
                row = contract(kind, key, GAP_ANCHORS[key] + "#L1", area, suite, "capability")
                evidence = "capability entry point"
            else:
                area, hint = domain(kind, key, paths)
                if kind == "graphql_roots":
                    anchor = roots[key]
                elif kind == "graphql_operations":
                    path, line, client = operations[key]
                    anchor = f"{path}#L{line}"
                elif kind == "page_entry":
                    anchor = pages[key] + "#L1"
                elif kind == "web_state":
                    anchor = web_anchor(web[key], entries) + "#L1"
                    evidence = "web inventory"
                elif kind == "qa":
                    anchor = "qa/" + key.removeprefix("./").split("[")[0] + "#L1"
                else:
                    # The CE route capture identifies the exact method and template.
                    # Dispatching to the same API mount does not prove a handler exists.
                    anchor = "lib/api/api.rb#L4"
                    evidence = "CE route capture"
                row = contract(kind, key, anchor, area, hint=hint)
                if kind == "graphql_operations":
                    row["document_mentions_client"] = client
                if kind == "web_state":
                    row["candidate_source"] = web[key]["handler"]
            row["evidence"] = evidence
            row["ce_blob"] = entries[row["ce_source"].split("#")[0]]
            assignment = e8.get((kind, key))
            if assignment and assignment["scenario"] != "unassigned":
                row["e8_assignment"] = {k: assignment[k] for k in HEADER[2:6]}
                assigned += 1
            if kind == "rest":
                row["matrix_id"] = normalize(key)
                row["route_catalog"] = f"{FIXTURES}/ce-19.6.2-registered-routes.json"
            yield row
        if assigned != (EXPECTED[kind][1] or 0):
            raise ValueError(f"E8 assignments changed for {kind}")


def blockers(row):
    failed = []
    if row["routing_hint"] == "unclassified":
        failed.append("unclassified")
    if row.get("flag", {}).get("review") == "unknown_flag" and "flag_review" not in row:
        failed.append("unknown_flag")
    if row["disposition"] == "needs_review":
        failed.append("needs_disposition")
    if row["disposition"] == "required":
        if not row["scenario_ids"]:
            failed.append("missing_case")
        if not all(row[k] for k in ("fixture", "roles", "clients", "data_states", "required_legs")):
            failed.append("incomplete_fixture")
    return failed


RESOURCE_PAIRS = {row["id"]: (row, pair) for row, pair in ce.resource_pairs()}
PAIR_ROUTES = {name for _, pair in RESOURCE_PAIRS.values() for _, name in pair}


class ResourceLinks:
    """Validate both registered siblings independently of inventory row order."""
    def __init__(self):
        self.files = {}
        self.routes = {}
        self.sources = []
        self.uses = Counter()
        self.shapes = Counter()

    def observe(self, row):
        kind, name = key(row)
        if kind == "ce_api" and name in ce.RESOURCE_LOOPS:
            self.files[name] = row
        elif kind == "rest":
            self.shapes[normalize(name)] += 1
            if name in PAIR_ROUTES:
                self.routes[name] = row
        elif kind == "ce_api_route" and row["disposition"] == "linked":
            self.uses.update(map(tuple, link_targets(row)))
            if "targets" in row:
                self.sources.append(row)

    def valid(self, source):
        path = source["ce_source"].partition("#")[0]
        origin = self.files.get(path)
        if not origin or origin.get("ce_blob") != ce.RESOURCE_LOOPS[path][0] or origin["domain"] != source["domain"]:
            return False
        for family, name in link_targets(source):
            target = self.routes.get(name)
            shape = normalize(name)
            if (not target or self.uses[family, name] != 1 or self.shapes[shape] != 1
                    or target["disposition"] != "required" or target["suite"] != "T02"
                    or target["domain"] != source["domain"] or target.get("matrix_id") != shape
                    or target.get("ce_source") != "lib/api/api.rb#L4" or target.get("ce_blob") != ce.MOUNT_BLOB
                    or target.get("route_catalog") != f"{FIXTURES}/ce-19.6.2-registered-routes.json"
                    or target["required_legs"] != LEGS or target["exclusion"] is not None):
                return False
        return True


def link_targets(row):
    """A shared source needs all siblings. It cannot count as an independent case."""
    if row.get("kind") == "ce_api_route" and row.get("id") in RESOURCE_PAIRS:
        original, expected = RESOURCE_PAIRS[row["id"]]
        if row != dict(original, disposition="linked", targets=expected, routing_hint="reviewed"):
            raise ValueError("expected complete group and project routes for the pinned declaration")
        return row["targets"]
    group = "targets" in row
    if group and ("target" in row or row["kind"] != "ce_qa_file" or row["suite"] != "T01"):
        raise ValueError("unexpected QA group")
    targets = row["targets"] if group else [row.get("target")]
    if not isinstance(targets, list) or not all(
        isinstance(pair, list) and len(pair) == 2 and all(isinstance(s, str) and s for s in pair)
        for pair in targets
    ):
        raise ValueError("expected target [kind,id]")
    if group and (len(targets) < 2 or any(k != "qa" for k, _ in targets)
                  or targets != sorted(targets) or len({name for _, name in targets}) != len(targets)):
        raise ValueError("invalid QA group")
    return targets


def route_uses(rows):
    return Counter(tuple(pair) for row in rows if "target" in row or "targets" in row for pair in link_targets(row))


def qa_link_matches(source, examples):
    """Compare against every required sibling, including for a single target."""
    path = source["id"]
    expected = [["qa", row["id"]] for row in sorted(examples, key=lambda row: row["id"])]
    return (link_targets(source) == expected and source["ce_source"] == path + "#L1"
            and source["suite"] == "T01" and bool(source.get("ce_blob"))
            and all(row["disposition"] == "required" and row["suite"] == "T01"
                    and row["id"].partition("[")[0] == "./" + path.removeprefix("qa/")
                    and row["ce_blob"] == source["ce_blob"] and row["domain"] == source["domain"]
                    and row["ce_source"] == source["ce_source"] and row["required_legs"] == LEGS
                    and row["exclusion"] is None for row in examples))


def review(row, updates, entries):
    allowed = {
        "domain",
        "candidate_source",
        "flag_review",
        "implementation",
        "scenario_ids",
        "fixture",
        "clients",
        "roles",
        "data_states",
        "severity",
        "exclusion",
        "disposition",
        "review",
        "reason",
        "target",
        "targets",
    }
    if set(updates) - allowed:
        raise ValueError("invalid review fields")
    if "domain" in updates:
        if not re.fullmatch("W(?:0[1-9]|1[01]|07R|08O)|D0[1-7]", updates["domain"]):
            raise ValueError("invalid reviewed domain")
        updates = {**updates, "routing_hint": "reviewed"}
    for key in ("scenario_ids", "clients", "roles", "data_states"):
        if key in updates:
            vals = updates[key]
            if (
                not isinstance(vals, list)
                or not all(isinstance(v, str) and v.strip() for v in vals)
                or len(set(vals)) != len(vals)
            ):
                raise ValueError(f"invalid {key}")
    for key in ("fixture", "candidate_source"):
        if key in updates and not (isinstance(updates[key], str) and updates[key].strip()):
            raise ValueError(f"invalid {key}")
    if updates.get("implementation", "needs_review") not in {
        "needs_review",
        "absent",
        "partial",
        "needs_tests",
    }:
        raise ValueError("inventory cannot grant parity")
    if updates.get("severity", "P0") not in {"P0", "P1", "P2"}:
        raise ValueError("unknown severity")
    state = updates.get("disposition", row["disposition"])
    if "disposition" in updates and (
        row["disposition"] != "needs_review" or state not in {"required", "linked", "support"}
    ):
        raise ValueError("cannot demote a required contract")
    if state == "support" and "disposition" in updates:
        if not (
            isinstance(updates.get("reason"), str)
            and updates["reason"].strip()
            and re.fullmatch("#[1-9][0-9]*", updates.get("review", ""))
        ):
            raise ValueError("support disposition needs a reason and review")
    elif {"reason", "review"} & updates.keys():
        raise ValueError("orphan review metadata")
    if state != "linked" and {"target", "targets"} & updates.keys():
        raise ValueError("unexpected link")
    if state != "required" and updates.keys() & {
        "scenario_ids",
        "clients",
        "fixture",
        "roles",
        "data_states",
    }:
        raise ValueError("non-executable row cannot specify cases")
    if "disposition" in updates:
        updates = {**updates, "required_legs": LEGS if state == "required" else []}
        # A scenario binding cannot resolve an unclassified owner.
        if state != "required":
            updates["routing_hint"] = "reviewed"
    if state == "linked":
        link_targets(row | updates)
    if "flag_review" in updates:
        note = updates["flag_review"]
        flag = row.get("flag", {})
        path = row["ce_source"].split("#")[0]
        if (
            flag.get("review") != "unknown_flag"
            or not flag.get("type_line")
            or not isinstance(note, dict)
            or set(note) != {"review", "evidence", "reason", "ce_blob"}
            or not isinstance(note["reason"], str)
            or not note["reason"].strip()
            or not re.fullmatch("#[1-9][0-9]*", note["review"])
            or note["ce_blob"] != row["ce_blob"]
            or entries[path] != note["ce_blob"]
            or note["evidence"] != f"{path}#L{flag['type_line']}"
        ):
            raise ValueError(
                "unresolved feature flag needs a review of its pinned type declaration"
            )
    if "exclusion" in updates:
        x = updates["exclusion"]
        if (
            "disposition" in updates
            or not isinstance(x, dict)
            or not isinstance(x.get("evidence"), str)
            or set(x) != {"reason", "evidence", "review"}
            or x["reason"] != "EE-only"
        ):
            raise ValueError("only reviewed EE-only exclusions")
        path, _, line = x["evidence"].partition("#L")
        if (
            path not in entries
            or not re.fullmatch("[1-9][0-9]*", line)
            or not re.fullmatch("#[1-9][0-9]*", x["review"])
        ):
            raise ValueError("exclusion needs CE source and review issue")
        updates = {
            **updates,
            "disposition": "excluded",
            "required_legs": [],
            "routing_hint": "reviewed",
        }
    return row | updates


def key(row):
    return row["kind"], row["id"]


def diff(before, after):
    changes = {k: [] for k in ("added", "removed", "remapped", "excluded")}
    old = {}
    for v in before:
        if key(v) in old:
            raise ValueError(f"duplicate previous key {key(v)}")
        old[key(v)] = hashlib.sha256(dumps(v)).digest()
    for v in after:
        name = key(v)
        stamp = old.pop(name, None)
        if stamp is None:
            changes["added"].append(list(name))
        elif stamp != hashlib.sha256(dumps(v)).digest():
            field = "excluded" if v["exclusion"] else "remapped"
            changes[field].append(list(name))
    changes["removed"] = [list(k) for k in sorted(old)]
    return changes


def previous(path):
    lock = json.loads((path / "scope.lock.json").read_bytes(), object_pairs_hook=unique)
    if (
        type(lock.get("format_version")) is not int
        or lock["format_version"] != VERSION
        or lock.get("ce_sha") != ce.PIN
        or lock.get("ce_version") != ce.VERSION
        or not re.fullmatch("[0-9a-f]{40}", lock.get("gitcrab_sha", ""))
    ):
        raise ValueError("previous scope version or reference changed")
    with (path / "inventory.jsonl").open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != lock["plan_sha256"]:
            raise ValueError("previous scope version or digest changed")
        src.seek(0)
        for line in src:
            yield json.loads(line, object_pairs_hook=unique)


def freeze(target, rows, revision, inputs):
    target.mkdir(mode=0o700)
    counts, failures = Counter(), Counter()
    assigned = Counter()
    dispositions = Counter()
    required = set()
    links = Counter()
    resources = ResourceLinks()
    documents = []
    operations = defaultdict(list)
    qa_files, examples = [], defaultdict(list)
    digest = hashlib.sha256()
    seen = set()
    with (target / "inventory.jsonl").open("xb") as stream:
        for row in rows:
            if key(row) in seen:
                raise ValueError(f"duplicate inventory row {key(row)}")
            seen.add(key(row))
            counts[row["kind"]] += 1
            resources.observe(row)
            state = row["disposition"]
            dispositions[state] += 1
            if row["kind"] == "qa":
                examples[row["ce_source"].partition("#")[0]].append(row)
            if state == "required":
                required.add(key(row))
                if row["kind"] == "graphql_operations":
                    path = row["ce_source"].partition("#")[0]
                    operations[path].append(row)
            elif state == "linked":
                if row["kind"] == "ce_qa_file":
                    qa_files.append(row)
                elif (
                    row["kind"] in {"ce_frontend", "ce_graphql"}
                    and row["id"].endswith(".graphql")
                    and row["target"][0] == "graphql_operations"
                ):
                    documents.append(row)
                elif row["kind"] != "ce_api_route" or "targets" not in row:
                    links.update(map(tuple, link_targets(row)))
            failures.update(blockers(row))
            if "e8_assignment" in row:
                assigned[row["kind"]] += 1
            data = dumps(row)
            digest.update(data)
            stream.write(data)
    for target_key, amount in links.items():
        if target_key not in required:
            failures["broken_link"] += amount
    for source in resources.sources:
        if not resources.valid(source):
            failures["broken_link"] += 1
    for source in qa_files:
        if not qa_link_matches(source, examples[source["id"]]):
            failures["broken_link"] += 1
    for source in documents:
        declared = operations[source["id"]]
        if (
            len(declared) != 1
            or key(declared[0]) != tuple(source["target"])
            or declared[0]["domain"] != source["domain"]
            or declared[0].get("document_mentions_client") is not False
            or not source.get("ce_blob")
            or declared[0].get("ce_blob") != source["ce_blob"]
        ):
            failures["broken_link"] += 1
    if not seen:
        raise ValueError("empty inventory")
    lock = {
        "format_version": VERSION,
        "ce_version": ce.VERSION,
        "ce_sha": ce.PIN,
        "gitcrab_sha": revision,
        "plan_sha256": digest.hexdigest(),
        "inputs": inputs,
        "counts": dict(counts),
        "dispositions": dict(dispositions),
        "assigned_e8": dict(assigned),
        "blockers": dict(failures),
        "approved": not failures,
        "behavioral_passes": 0,
    }
    (target / "scope.lock.json").write_bytes(dumps(lock))
    return lock


def compile_scope(args):
    inputs = {}
    for name in ("inventory.py", "ce_sources.py", "owners.py"):
        source = Path(__file__).with_name(name)
        inputs[source.relative_to(ROOT).as_posix()] = hashlib.sha256(
            source.read_bytes()
        ).hexdigest()
    base, web = catalogs(inputs)
    raw = args.e8.read_bytes()
    wanted = {
        (kind, k) for kind, keys in base.items() if EXPECTED[kind][1] is not None for k in keys
    }
    e8 = assignments(raw, wanted)
    inputs["e8-plan.tsv"] = hashlib.sha256(raw).hexdigest()
    if inputs["e8-plan.tsv"] != PLAN:
        raise ValueError("E8 export changed, review before repinning")
    revision = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()
    entries = ce.tree(args.ce_source)
    reviews = {}
    if args.reviews:
        raw = args.reviews.read_bytes()
        inputs["reviews.jsonl"] = hashlib.sha256(raw).hexdigest()
        for line in raw.splitlines():
            item = json.loads(line, object_pairs_hook=unique)
            name = (item.pop("kind"), item.pop("id"))
            if name in reviews:
                raise ValueError(f"duplicate review {name}")
            reviews[name] = item
    operations, roots = {}, {}

    def rows():
        for group in (
            ce.discover(args.ce_source, entries, operations, roots),
            baseline(base, web, e8, entries, operations, roots),
        ):
            for row in group:
                yield review(row, reviews.pop(key(row)), entries) if key(row) in reviews else row
        if reviews:
            raise ValueError(f"unknown review {next(iter(reviews))}")

    if args.previous and next(previous(args.previous), None) is None:
        raise ValueError("empty previous inventory")
    lock = freeze(args.out, rows(), revision, inputs)
    if args.previous:
        delta = diff(previous(args.previous), previous(args.out))
        (args.out / "diff.json").write_bytes(dumps(delta))
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--e8", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--reviews", type=Path)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(ROOT) or args.out.resolve().is_relative_to(
        args.ce_source.resolve()
    ):
        parser.error("output must be outside either source tree")
    try:
        lock = compile_scope(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    print(dumps(lock).decode().strip())
    return 0 if lock["approved"] else 1


if __name__ == "__main__":
    sys.exit(main())
