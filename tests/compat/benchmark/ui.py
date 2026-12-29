"""T04. Join CE page entrypoints to versioned web states and local browser diagnostics."""

import argparse
from collections import Counter
import hashlib
from pathlib import Path
import sys

import ce_sources as ce
import inventory
import ledger
import ui_topic as topic

SIZES = {"desktop": (1440, 900), "mobile": (390, 844)}
CLIENTS = [
    dict(
        browser="chromium",
        viewport=size,
        width=w,
        height=h,
        locale=locale,
        timezone="UTC",
        reduced_motion="reduce",
        scale=1,
    )
    for locale in ("en-US", "ru-RU")
    for size, (w, h) in SIZES.items()
]
ADAPTERS = {
    "repository/text": ["README.md", "README.ru.md"],
    "wiki/page": ["wiki"],
    "sign-in/form": ["form"],
}
FAMILIES = ("page_entry", "web_state")


def entry(state):
    raw = state["action"] if state["entry"] == "=" else state["entry"]
    return None if raw == "-" else "pages." + raw.replace("/", ".")


def bind(web, pages):
    mapping = {page: [] for page in sorted(pages)}
    ledger.require(len(mapping) == len(pages), "duplicate page")
    for name, row in sorted(web.items()):
        page = entry(row)
        if page is not None:
            ledger.require(page in mapping, "unbound page script")
            mapping[page].append(name)
    return mapping


def validate(record, base, web, tree):
    kind, key = record["kind"], record["id"]
    ledger.require(
        key in base[kind] and record["suite"] == "T04" and record["exclusion"] is None,
        "unexpected UI ID",
    )
    if kind == "web_state":
        source = inventory.web_anchor(web[key], tree)
        ledger.require(
            record["disposition"] == "required"
            and record["required_legs"] == list(ledger.LEGS),
            "web state demoted",
        )
    else:
        source = (
            "app/assets/javascripts/pages/"
            + key.removeprefix("pages.").replace(".", "/")
            + "/index.js"
        )
    ledger.require(
        source in tree
        and record["ce_source"] == source + "#L1"
        and record["ce_blob"] == tree[source],
        "wrong source binding",
    )


def load(directory, repo):
    scope = ledger.decode(ledger.read_file(directory, "scope.lock.json"))
    ledger.require(
        scope["ce_sha"] == ce.PIN
        and scope["ce_version"] == ce.VERSION
        and type(scope["format_version"]) is int
        and scope["format_version"] == 1
        and scope["approved"] is (not scope["blockers"]),
        "wrong CE scope",
    )
    ledger.hexadecimal(scope["gitcrab_sha"], 40)
    inputs = {}
    base, web = inventory.catalogs(inputs)
    ledger.require(inputs.items() <= scope["inputs"].items(), "changed UI fixtures")
    tree = ce.tree(repo)
    selected = {kind: {} for kind in FAMILIES}
    counts = Counter()
    checksum = hashlib.sha256()
    path = directory / "inventory.jsonl"
    ledger.require(path.is_file() and not path.is_symlink(), "missing scope")
    with path.open("rb") as stream:
        for raw in stream:
            checksum.update(raw)
            row = ledger.decode(raw)
            kind = row["kind"]
            counts[kind] += 1
            if kind not in selected:
                continue
            validate(row, base, web, tree)
            ledger.require(row["id"] not in selected[kind], "duplicate UI ID")
            selected[kind][row["id"]] = row
    ledger.require(
        checksum.hexdigest() == scope["plan_sha256"]
        and dict(counts) == scope["counts"],
        "scope drift",
    )
    for kind in selected:
        ledger.require(set(base[kind]) == selected[kind].keys(), "missing UI IDs")
    ledger.require(
        sum("e8_assignment" in row for row in selected["web_state"].values())
        == inventory.EXPECTED["web_state"][1],
        "missing web E8 assignment",
    )
    return scope, selected, web


def catalog(selected, web):
    mapping = bind(web, selected["page_entry"])
    for family in FAMILIES:
        for key, row in sorted(selected[family].items()):
            item = {
                name: row[name]
                for name in (
                    "kind",
                    "id",
                    "domain",
                    "ce_source",
                    "ce_blob",
                    "disposition",
                    "required_legs",
                    "scenario_ids",
                    "fixture",
                    "data_states",
                )
            }
            item["e8_assignment"] = row.get("e8_assignment")
            item["clients"] = CLIENTS
            item["locked_clients"] = row["clients"]
            item["locked_roles"] = row["roles"]
            if family == "page_entry":
                item["web_states"] = mapping[key]
                item["status"] = "linked" if mapping[key] else "needs_route_review"
            else:
                state = web[key]
                item["route"] = state
                item["page_entry"] = entry(state)
                item["status"] = "local_probe" if key in ADAPTERS else "needs_adapter"
                item["variants"] = ADAPTERS.get(key, [])
                item["local_dataset"] = "private-guide-v1" if key in ADAPTERS else None
                item["assertions"] = [
                    "route",
                    "role",
                    "content",
                    "requests",
                    "keyboard",
                    "overflow",
                    "refresh",
                    "readback",
                    "baseline",
                ]
                if item["page_entry"]:
                    item["assertions"].append("page_script")
                if key in ("wiki/page", "repository/text"):
                    item["assertions"].append("visible_unobstructed_anchor")
                if key == topic.STATE:
                    item.update(
                        status="local_probe",
                        local_dataset=topic.DATASET,
                        variants=list(topic.CASES),
                    )
                    item["assertions"].extend(
                        ["pagination", "filter", "anonymous_visibility", "localization"]
                    )
            yield item


def failures(row, route, size):
    issues = []
    width, height = SIZES[size]
    if (row.get("width"), row.get("height")) != (width, height):
        issues.append("viewport")
    if row.get("scroll_width") != width:
        issues.append("overflow")
    for field in ("failed", "errors", "blocked", "visible_loaders"):
        if type(row.get(field)) is not int or row[field] != 0:
            issues.append(field)
    for k, v in {
        "status": 200,
        "role": route["role"],
        "page_id": route["action"].replace("/", ":"),
    }.items():
        if row.get(k) != v:
            issues.append(k)
    for k in (
        "target_visible",
        "keyboard",
        "route_matches",
        "readback",
        "content",
        "entry_loaded",
    ):
        if row.get(k) is not True:
            issues.append(k)
    if route["action"] in ("projects/blob/show", "projects/wikis/show"):
        if row.get("fragment") is not True:
            issues.append("fragment")
        anchor = row.get("anchor", {})
        if not (0 <= anchor.get("top", -1) < anchor.get("bottom", -1) <= height):
            issues.append("clipped-anchor")
        if anchor.get("uncovered") is not True:
            issues.append("occluded")
    return issues


def expected(web):
    return {
        (key, role, variant, c["viewport"], c["locale"])
        for c in CLIENTS
        for key, variants in ADAPTERS.items()
        for role in (
            [web[key]["role"], "owner"] if key == "wiki/page" else [web[key]["role"]]
        )
        for variant in variants
    }


def evaluate(data, web, scope):
    required = expected(web)
    seen = set()
    for row in data["observations"]:
        key = tuple(row[k] for k in ("id", "role", "variant", "viewport", "locale"))
        ledger.require(
            key in required and key not in seen, "unexpected or repeated UI observation"
        )
        seen.add(key)
        route = web[row["id"]]
        row.update(
            kind="web_state",
            leg="A",
            side="candidate",
            plan_sha256=scope["plan_sha256"],
            page_entry=entry(route),
            state="diagnostic",
            baseline="missing",
            masks=[],
            client="chromium",
            dataset="private-guide-v1",
        )
        row["issues"] = []
        if row.get("status") != 200:
            row["issues"].append("http-status")
        if "incomplete" in row:
            row["issues"].append("browser-incomplete")
        if row.get("role") != route["role"]:
            row["issues"].append("additional-role")
        for step in ("opened", "refreshed"):
            if step not in row:
                row["issues"].append(step + ":missing")
                continue
            snapshot = row[step]
            view = row | snapshot
            view["entry_loaded"] = entry(route) in snapshot["scripts"]
            if step == "refreshed":
                view["status"] = row.get("refresh_status")
            row["issues"] += [
                step + ":" + name for name in failures(view, route, row["viewport"])
            ]
    ledger.require(seen == required, "missing UI observations")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--ce-source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local", action="store_true")
    mode.add_argument(
        "--local-topics",
        action="store_true",
        help="probe the anonymous project topic directory",
    )
    args = parser.parse_args()
    ledger.require(
        not args.out.resolve().is_relative_to(inventory.ROOT),
        "captures must stay outside the checkout",
    )
    scope, selected, web = load(args.scope, args.ce_source)
    rows = list(catalog(selected, web))
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    raw = b"".join(ledger.encode(row) for row in rows)
    (args.out / "ui.jsonl").write_bytes(raw)
    report = dict(
        ce_sha=ce.PIN,
        ce_version=ce.VERSION,
        plan_sha256=scope["plan_sha256"],
        scope_approved=scope["approved"],
        scope_gitcrab_sha=scope["gitcrab_sha"],
        catalog_sha256=ledger.digest(raw),
        status=Counter(row["status"] for row in rows),
        observed_web_states={},
        without_page_script=sum(entry(s) is None for s in web.values()),
        paired=0,
        behavioral_passes=0,
        clients=CLIENTS,
        blocked_legs=list(ledger.LEGS),
        reference="missing",
        local="not_requested",
    )
    path = args.out / "ui.json"
    if args.local or args.local_topics:
        report["local"] = "incomplete"
        path.write_bytes(ledger.encode(report))
        from ui_browser import run

        if args.local_topics:
            report["topic_source"] = topic.sources(args.ce_source, web[topic.STATE])
            data = run(args.out, CLIENTS, topic_source=report["topic_source"])
            failed = topic.evaluate(data, CLIENTS, scope["plan_sha256"])
            report.update(
                local=data,
                component_votes=0,
                outcome="difference" if failed else "local_match",
                ce_copy_differences=Counter(
                    key
                    for row in data["observations"]
                    for step in ("opened", "refreshed")
                    for key in row[step].get("ce_copy_differences", [])
                ),
            )
        else:
            report["local"] = evaluate(run(args.out, CLIENTS), web, scope)
        report["observed_web_states"] = Counter(
            row["id"] for row in report["local"]["observations"]
        )
    path.write_bytes(ledger.encode(report))
    print(report["status"])
    return int(report.get("outcome") == "difference")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("UI diagnostic incomplete", type(exc).__name__, file=sys.stderr)
        sys.exit(2 if "--local-topics" in sys.argv else 1)
