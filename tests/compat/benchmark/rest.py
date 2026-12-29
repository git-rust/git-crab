"""T02 static REST v4 register and private repository contract replay. No HTTP client."""

import argparse
from collections import Counter, defaultdict
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

import ce_sources
import inventory
import ledger
import rest_branches as branches
import rest_requests as plan

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rest_contract_catalog as catalog
import route_inventory as routes

CAPTURE = inventory.FIXTURES + "/ce-19.6.2-registered-routes.json"
CAPTURE_SHA = "ea2df148f4020cf13a2ca06acf2e98932114d237af368902dedc29e72ddfdece"
DB_CASES = "tests/compat/db_swap/rest-cases.json"


def git_blob(repo, rev, path):
    return subprocess.check_output([*ce_sources.git(repo), "show", rev + ":" + path])


def check_ce(checkout):
    """Check the repository reads, fixture schemas and source of the F01 anchor."""
    entries = ce_sources.tree(checkout)
    anchors = {
        "api": {255: "mount ::API::Branches", 274: "mount ::API::Commits"},
        "branches": {81: "get ':id/repository/branches', urgency: :low do",
                     115: "resource ':id/repository/branches/:branch', requirements: BRANCH_ENDPOINT_REQUIREMENTS do",
                     126: "head do", 138: "get '/', urgency: :low do"},
        "commits": {294: "get ':id/repository/commits', urgency: :low do"},
    }
    commit_routes = {454: ("", " do"), 478: ("/diff", ", urgency: :low do"), 502: ("/comments", " do"),
                     527: ("/sequence", " do"), 679: ("/refs", ", urgency: :low do"), 811: ("/merge_requests", ",")}
    for line, (suffix, tail) in commit_routes.items():
        anchors["commits"][line] = (f"get ':id/repository/commits/:sha{suffix}', "
                                    f"requirements: ::API::COMMIT_ENDPOINT_REQUIREMENTS{tail}")
    for name, lines in anchors.items():
        source = git_blob(checkout, ledger.CE, f"lib/api/{name}.rb").decode().splitlines()
        if any(source[line - 1].strip() != text for line, text in lines.items()):
            raise ValueError("unexpected CE repository route")
    for name, spec in branches.schemas().items():
        path = "spec/fixtures/api/schemas/public_api/v4/" + name
        actual = ledger.decode(git_blob(checkout, ledger.CE, path))
        for obj in (actual, spec):
            if "required" in obj:
                obj["required"].sort()
        if ledger.encode(actual) != ledger.encode(spec):
            raise ValueError("unexpected repository schema")
    return entries["lib/api/api.rb"]


def rust_routes(revision, capture):
    """Read the exact F01 candidate even if this worktree is sparse or newer."""
    ledger.hexadecimal(revision, 40)
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        cmd = [*ce_sources.git(inventory.ROOT), "archive", "--format=tar", revision, "src"]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
                for file in archive:
                    if file.isfile() and file.name.endswith((".rs", "/integrations/catalog.json")):
                        archive.extract(file, tree, filter="data")
            proc.stdout.read()
        if proc.returncode:
            raise ValueError("unavailable GitCrab revision")
        registered, forge, common, _ = routes.route_sets(capture, tree)
        slugs = ledger.decode((tree / "src/v4/integrations/catalog.json").read_bytes())
        return registered, forge, common, slugs


def locked_rows(directory, scope):
    # Recheck the digest while collecting the rows used here.
    digest = hashlib.sha256()
    rows = {}
    with (directory / "inventory.jsonl").open("rb") as stream:
        for line in stream:
            digest.update(line)
            row = ledger.decode(line)
            if row["kind"] == "rest":
                if row["id"] in rows:
                    raise ValueError("duplicate locked route")
                rows[row["id"]] = row
    if digest.hexdigest() != scope["plan_sha256"]:
        raise ValueError("changed inventory")
    return rows


def reconcile(scope, rows, capture, assignments, mount):
    if (scope["ce_sha"] != ledger.CE or scope["ce_version"] != ce_sources.VERSION
            or scope["format_version"] != 1 or scope["inputs"][CAPTURE] != CAPTURE_SHA
            or scope["inputs"]["e8-plan.tsv"] != inventory.PLAN or ledger.digest(capture) != CAPTURE_SHA):
        raise ValueError("wrong REST scope")
    registry = ledger.decode(capture)
    exact = {" ".join(pair) for pair in registry["routes"]}
    if len(exact) != 1544 or rows.keys() != exact:
        raise ValueError("REST scope differs from registration")
    for route, row in rows.items():
        e8 = assignments["rest", route]
        expected = {key: e8[key] for key in inventory.HEADER[2:6]} if e8["scenario"] != "unassigned" else None
        if (row["matrix_id"] != inventory.normalize(route) or row["route_catalog"] != CAPTURE
                or row["ce_blob"] != mount or row["ce_source"] != "lib/api/api.rb#L4" or row["suite"] != "T02"
                or row.get("e8_assignment") != expected or row["disposition"] != "required"
                or row["required_legs"] != list(ledger.LEGS)):
            raise ValueError("REST binding mismatch")
    if scope["assigned_e8"]["rest"] != sum(bool(row.get("e8_assignment")) for row in rows.values()):
        raise ValueError("incorrect E8 assignment count")
    return registry


def index(directory, checkout, e8):
    scope = ledger.check_inventory(directory, plan.profile())
    locked = locked_rows(directory, scope)
    base, _ = inventory.catalogs({})
    wanted = {(kind, k) for kind, keys in base.items() if inventory.EXPECTED[kind][1] is not None for k in keys}
    if ledger.digest(e8) != inventory.PLAN:
        raise ValueError("unexpected E8 export")
    capture = reconcile(scope, locked, (inventory.ROOT / CAPTURE).read_bytes(),
                        inventory.assignments(e8, wanted), check_ce(checkout))
    registered, forge, common, slugs = rust_routes(scope["gitcrab_sha"], capture)
    references = catalog.upstream_evidence(checkout, registered)
    aliases = defaultdict(list)
    for form, names in catalog.route_aliases(registered).items():
        for key in names:
            if key != form:
                aliases[key].append(" ".join(form))
    cases = defaultdict(list)
    matrix = git_blob(inventory.ROOT, scope["gitcrab_sha"], DB_CASES)
    for case, route in ledger.decode(matrix).items():
        if tuple(route.split(" ", 1)) not in registered:
            raise ValueError("unknown DB Swap route")
        cases[route].append(case)
    rows = []
    for key, row in sorted(locked.items()):
        signature = tuple(row["matrix_id"].split(" ", 1))
        if registered.get(signature) != {key.split(" ", 1)[1]}:
            raise ValueError("ambiguous REST template")
        indirect = routes.candidate(signature, forge, slugs) if signature not in common else None
        rows.append(dict(kind="rest", id=key, matrix_id=row["matrix_id"], domain=row["domain"],
                         ce_blob=row["ce_blob"], ce_examples=references.get(signature, []),
                         aliases=sorted(aliases[signature]), e8=row.get("e8_assignment"),
                         db_swap=sorted(cases[row["matrix_id"]]), indirect=indirect,
                         rust="mounted" if signature in common else "dispatcher" if indirect else "not_found",
                         required_legs=row["required_legs"], scenario_ids=row["scenario_ids"],
                         adapter="rest_branches" if key in plan.ROUTES else None))
    return scope, locked, rows, ledger.digest(matrix)


def bound(row):
    route = row["id"]
    return (route in plan.ROUTES and row["exclusion"] is None
            and all(row.get(k) == v for k, v in plan.review(route).items()))


def capture(directory, run, request, out):
    """Run the reviewed diagnostic profile through a lab-owned, role-aware transport."""
    workload = plan.profile()
    scope = ledger.check_inventory(directory, workload)
    ledger.validate_run(run, scope, workload)
    rows = locked_rows(directory, scope)
    if (rows.keys() != set(inventory.catalogs({})[0]["rest"]) or scope["inputs"][CAPTURE] != CAPTURE_SHA):
        raise ValueError("unexpected T02 inventory")
    for route in plan.ROUTES:
        row = rows[route]
        if (not bound(row) or row["matrix_id"] != inventory.normalize(route)
                or row["route_catalog"] != CAPTURE or row["required_legs"] != list(ledger.LEGS)
                or row["disposition"] != "required" or row["suite"] != "T02"):
            raise ValueError("unapproved T02 binding")
    if out.exists() or out.is_symlink():
        raise ValueError("destination already exists")
    return ledger.seal(out, run, scope, workload, branches.collect(run["run_id"], request))


def summary(scope, rows, digest, mapped, result=None):
    ids = {row["id"] for row in rows}
    matched = set()
    if result is not None:
        cases = {item["case_id"]: item for item in result["cases"]}
        if (mapped != plan.ROUTES.keys() or not mapped <= ids or cases.keys() != plan.CASES.keys()
                or len(cases) != len(result["cases"])
                or any(case["leg"] != "A" or case["attempt"] != 1 for case in cases.values())):
            raise ValueError("incomplete T02 review or case set")
        matched = {route for route in mapped if all(cases[name]["status"] == "match"
                                                   for name in plan.review(route)["scenario_ids"])}
    phases = {}
    for leg in ledger.LEGS:
        assigned = mapped if leg == "A" else set()
        covered = assigned & matched
        phases[leg] = {"unassigned": sorted(ids - assigned), "slice_matches": sorted(covered),
                       "uncovered": sorted(ids - covered)}
    return dict(ce_sha=scope["ce_sha"], gitcrab_sha=scope["gitcrab_sha"], plan_sha256=scope["plan_sha256"],
                scope_approved=scope["approved"], capture_sha256=CAPTURE_SHA, db_cases_sha256=digest,
                routes=len(rows), examples=sum(bool(r["ce_examples"]) for r in rows),
                registrations=Counter(r["rust"] for r in rows), e8_routes=sum(bool(r["e8"]) for r in rows),
                db_swap_routes=sum(bool(r["db_swap"]) for r in rows), phases=phases,
                branch_diagnostic=result, behavioral_passes=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "ce-source", "e8", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--bundle", type=Path)
    for name in ("receipt", "reference-origin", "candidate-origin", "commit"):
        parser.add_argument("--" + name)
    args = parser.parse_args()
    if any(args.out.resolve().is_relative_to(root.resolve()) for root in
           (args.scope, args.ce_source, inventory.ROOT, args.bundle) if root):
        parser.error("output must be outside source and input directories")
    evidence = (args.bundle, args.receipt, args.reference_origin, args.candidate_origin, args.commit)
    if any(v is not None for v in evidence) and not all(evidence):
        parser.error("incomplete branch replay arguments")
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    scope, locked, rows, digest = index(args.scope, args.ce_source, args.e8.read_bytes())
    result = None
    if args.bundle:
        origins = dict(reference=args.reference_origin, candidate=args.candidate_origin)
        result = branches.evaluate(args.bundle, args.receipt, scope, origins, args.commit)
        result.update(receipt=args.receipt, commit=args.commit)
    mapped = {route for route in plan.ROUTES if bound(locked[route])}
    report = summary(scope, rows, digest, mapped, result)
    args.out.mkdir(mode=0o700)
    (args.out / "rest.jsonl").write_bytes(b"".join(ledger.encode(r) for r in rows))
    (args.out / "review.jsonl").write_bytes(b"".join(ledger.encode(plan.review(key)) for key in plan.ROUTES))
    (args.out / "profile.json").write_bytes(ledger.encode(plan.profile()))
    (args.out / "status.json").write_bytes(ledger.encode(report))
    print("REST routes:", len(rows), "static:", dict(report["registrations"]), "behavioral passes: 0")
    return int(result is not None and not result["slice_match"])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, tarfile.TarError) as err:
        print(f"T02 unavailable ({type(err).__name__})", file=sys.stderr)
        sys.exit(2)
