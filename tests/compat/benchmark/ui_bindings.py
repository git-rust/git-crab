"""Propose F01 schedules for T04 captures and separate unique source links."""

import argparse
from collections import Counter
import os
from pathlib import Path
import subprocess

import inventory
import ledger
import publication
import rest_requests
import ui
import ui_binding_evidence as evidence
import ui_topic as topic


DOMAINS = {"sign-in/form": "W01", "repository/text": "W03", "wiki/page": "W06", topic.STATE: "W06"}


def proposal(row, **patch):
    inventory.review(row, patch, {})
    return dict(kind=row["kind"], id=row["id"], **patch)


def propose(states, web, guide, topics, reserved):
    proposals, cases, proof = [], [], []
    for key, domain in DOMAINS.items():
        state = states[key]
        spec = web[key]
        ledger.require(state["id"] == key and state["kind"] == "web_state" and state["domain"] == domain
                       and state["disposition"] == "required" and state["exclusion"] is None
                       and state["required_legs"] == list(ledger.LEGS) and state["suite"] == "T04"
                       and state["candidate_source"] == spec["handler"]
                       and not any(state[k] for k in ("fixture", "roles", "clients", "data_states", "scenario_ids")),
                       "web state changed or already assigned")
        capture = "topics" if key == topic.STATE else "guide"
        data = topics if key == topic.STATE else guide
        variants = list(topic.CASES) if key == topic.STATE else ui.ADAPTERS[key]
        dataset = topic.DATASET if key == topic.STATE else "private-guide-v1"
        role = spec["role"]
        rows = [r for r in data["observations"] if r["id"] == key and r["role"] == role]
        expected = {(v, c["viewport"], c["locale"]) for v in variants for c in ui.CLIENTS}
        ids, clients = [], set()
        for row in sorted(rows, key=lambda r: (r["variant"], r["viewport"], r["locale"])):
            axes = row["variant"], row["viewport"], row["locale"]
            ledger.require(axes in expected and row["dataset"] == dataset and row["client"] == "chromium",
                           "unexpected browser case")
            expected.remove(axes)
            name = ".".join(("t04", capture, *axes))
            ledger.require(name not in reserved, "browser case collision")
            client = ".".join(("chromium", *axes[1:]))
            clients.add(client)
            ids.append(name)
            cases.append(dict(case_id=name, driver="browser", domain=domain, config=dataset, client=client,
                              role=role, data_state=row["variant"], legs=list(ledger.LEGS),
                              steps=[dict(id="opened", kind="read"), dict(id="refreshed", kind="readback")]))
            snapshots = {step: row[step]["rgb_sha256"] for step in evidence.VIEWS if step in row}
            proof.append(dict(case_id=name, id=key, capture=capture, plan_sha256=row["plan_sha256"],
                              variant=row["variant"], viewport=row["viewport"], locale=row["locale"],
                              role=role, ce_source=state["ce_source"], ce_blob=state["ce_blob"],
                              status=row["opened"]["status"] if key == topic.STATE else row["status"],
                              issues=row["issues"], snapshots=snapshots, baseline="missing",
                              ce_copy_differences={s: row[s].get("ce_copy_differences", []) for s in snapshots}))
        ledger.require(not expected, "missing browser case")
        proposals.append(proposal(state, scenario_ids=ids, clients=sorted(clients), data_states=variants,
                                  fixture=dataset, roles=[role]))
    list(ledger.plan_steps(cases))
    return proposals, cases, proof


def links(selected, frontend, web):
    """Only direct same-owner sources with exactly one catalog consumer."""
    patches, proof = [], []
    for page, keys in ui.bind(web, selected["page_entry"]).items():
        if len(keys) != 1:
            continue
        key = keys[0]
        state = selected["web_state"][key]
        entry = selected["page_entry"][page]
        path = entry["ce_source"].split("#")[0]
        ledger.require(state["disposition"] == "required" and state["exclusion"] is None
                       and state["required_legs"] == list(ledger.LEGS) and state["suite"] == "T04",
                       "wrong target")
        for kind, name, row in (("page_entry", page, entry), ("ce_frontend", path, frontend[path])):
            ledger.require(row["kind"] == kind and row["id"] == name and row["suite"] == "T04"
                           and row["ce_source"] == state["ce_source"] and row["ce_blob"] == state["ce_blob"],
                           "source and target disagree")
            if (row["disposition"] != "needs_review" or row["exclusion"] is not None
                    or row["domain"] != state["domain"] or row["scenario_ids"]):
                continue
            patch = proposal(row, disposition="linked", target=["web_state", key])
            patches.append(patch)
            proof.append(dict(patch, domain=row["domain"], ce_source=row["ce_source"], ce_blob=row["ce_blob"],
                              source_only=True))
    return patches, proof


def previous(rows, profile):
    list(ledger.plan_steps(profile))
    known = {case["case_id"]: case for case in profile}
    # T02 uses a response projection as config, and the fixture as data_state.
    rest = {case["case_id"]: case for case in rest_requests.profile()}
    reserved, frontend = set(), {}
    for row in rows:
        if row["kind"] == "ce_frontend":
            ledger.require(row["id"] not in frontend, "duplicate source")
            frontend[row["id"]] = row
        for name in row["scenario_ids"]:
            ledger.require(name in known, "missing profile case")
            case = known[name]
            exact_rest = (row["kind"] == "rest" and rest.get(name) == case
                          and row["id"] == rest_requests.CASES[name][0] and row["fixture"] == case["data_state"])
            ledger.require(row["disposition"] == "required" and row["exclusion"] is None
                           and row["required_legs"] == case["legs"] == list(ledger.LEGS)
                           and row["domain"] == case["domain"] and (case["config"] == row["fixture"] or exact_rest)
                           and all(case[k] in row[k + "s"] for k in ("data_state", "role", "client")),
                           "existing binding disagrees with profile")
            reserved.add(name)
    ledger.require(reserved == set(known), "unbound prior case")
    return reserved, frontend


def append(raw, patches):
    ledger.require(raw.endswith(b"\n"), "unterminated prior reviews")
    keys = [inventory.key(ledger.decode(line)) for line in raw.splitlines()]
    keys.extend(map(inventory.key, patches))
    ledger.require(len(set(keys)) == len(keys), "conflicting reviews")
    return raw + b"".join(map(ledger.encode, patches))


def publish(out, files, mode):
    if mode == "write":
        out.mkdir(mode=0o700)
        for name, data in files.items():
            with (out / name).open("xb") as stream:
                stream.write(data)
    publication.check(out, files)


def run(args):
    roots = (ledger.ROOT, args.ce_source, args.scope, args.guide_scope, args.topics_scope, args.guide, args.topics)
    ledger.require(not args.out.is_symlink() and (args.mode == "verify" or not args.out.exists())
                   and not any(args.out.resolve().is_relative_to(root.resolve()) for root in roots),
                   "invalid output directory")
    ledger.hexadecimal(args.binary_sha256)
    lock, selected, web = evidence.scope(args.scope, args.scope_receipt, args.ce_source)
    reviews = evidence.pinned(args.reviews.parent, args.reviews.name, lock["inputs"]["reviews.jsonl"])
    profile = ledger.decode(evidence.pinned(args.profile.parent, args.profile.name, args.profile_receipt))
    reserved, frontend = previous(inventory.previous(args.scope), profile)
    captures, provenance = {}, {}
    for name in ("guide", "topics"):
        receipt = getattr(args, name + "_scope_receipt")
        old, source, _ = evidence.scope(getattr(args, name + "_scope"), receipt, args.ce_source)
        data, info = evidence.replay(getattr(args, name), getattr(args, name + "_receipt"), (old, source),
                                     selected, web, args.binary_sha256, args.ce_source, topics=name == "topics")
        captures[name] = data
        provenance[name] = dict(info, scope_receipt=receipt)
    ledger.require(captures["guide"]["runtime"] == captures["topics"]["runtime"], "different browser runtime")
    handlers = {k: evidence.candidate(args.source_sha, web[k]["handler"]) for k in DOMAINS}
    patches, cases, proof = propose(selected["web_state"], web, captures["guide"], captures["topics"], reserved)
    sources, anchors = links(selected, frontend, web)
    files = {"reviews.jsonl": append(reviews, patches + sources), "profile.json": ledger.encode(profile + cases),
             "bindings.jsonl": b"".join(map(ledger.encode, proof)),
             "source-links.jsonl": b"".join(map(ledger.encode, anchors))}
    summary = dict(ce_sha=ledger.CE, source_sha=args.source_sha, binary_sha256=args.binary_sha256, handlers=handlers,
                   captures=provenance, plan_sha256=lock["plan_sha256"], scope_receipt=args.scope_receipt,
                   prior_profile=args.profile_receipt, prior_reviews=ledger.digest(reviews), prior_cases=len(profile),
                   cases=len(cases), states=len(patches), source_links=Counter(r["kind"] for r in sources),
                   local_differences=sum(bool(r["issues"]) for r in proof),
                   ce_copy_differences=Counter(k for r in proof for keys in r["ce_copy_differences"].values()
                                               for k in keys),
                   approved=False, behavioral_passes=0, component_votes=0, paired=0, blocked_legs=list(ledger.LEGS),
                   files={k: ledger.digest(v) for k, v in files.items()})
    files["summary.json"] = ledger.encode(summary)
    publish(args.out, files, args.mode)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("mode", choices=("write", "verify"))
    for name in ("ce-source", "out", "reviews"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("scope", "profile", "guide", "topics", "guide-scope", "topics-scope"):
        cli.add_argument("--" + name, type=Path, required=True)
        cli.add_argument("--" + name + "-receipt", required=True)
    cli.add_argument("--binary-sha256", required=True)
    cli.add_argument("--source-sha", required=True)
    args = cli.parse_args()
    os.environ.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    try:
        summary = run(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, ImportError, RuntimeError,
            subprocess.SubprocessError):
        cli.error("blocked T04 replay, check scope, source, browser inputs and receipts")
    keys = ("cases", "prior_cases", "states", "source_links", "local_differences", "ce_copy_differences",
            "paired", "behavioral_passes", "component_votes")
    print(ledger.encode({key: summary[key] for key in keys}).decode().strip())


if __name__ == "__main__":
    os.umask(0o077)
    main()
