"""Reproduce the two T04 browser reports and their private image receipts, without a browser."""
from collections import Counter
from copy import deepcopy
from io import BytesIO
from pathlib import Path
import re
import subprocess

import ce_sources
import ledger
import ui
import ui_topic as topic


CURRENT = "cb3fb5af2fecc7388dbc6051f7c43d69425bde73"
LEGACY = "562bb96478c54e53b712058d05f09c043114b5ab"
GUIDE = ("tests/compat/benchmark/ui.py", "tests/compat/benchmark/ui_browser.py",
         "tests/visual/capture.py", "tests/visual/fixture.py")
DRIVERS = (*GUIDE, "tests/compat/benchmark/ui_topic.py")
VIEWS = ("opened", "refreshed")
FIELDS = ("id", "kind", "role", "variant", "viewport", "locale", "leg", "side", "plan_sha256",
          "state", "baseline", "page_entry", "issues", "masks", "client", "dataset")


def pinned(directory, name, receipt):
    ledger.require(not directory.is_symlink(), "indirect input")
    raw = ledger.read_file(directory, name)
    ledger.require(ledger.digest(raw) == receipt, "different receipt")
    return raw


def blob(revision, path):
    ledger.hexadecimal(revision, 40)
    return subprocess.check_output([*ce_sources.git(ledger.ROOT), "--no-replace-objects",
                                    "show", revision + ":" + path])


def drivers(legacy):
    reviewed = LEGACY if legacy else CURRENT
    hashes = {}
    for path in GUIDE if legacy else DRIVERS:
        checked = ledger.read_file(ledger.ROOT, path)
        ledger.require(checked == blob(CURRENT, path), "unreviewed T04 implementation")
        hashes[path] = ledger.digest(blob(reviewed, path))
    return dict(reviewed_at=reviewed, files=hashes)


def candidate(revision, handler):
    result = []
    for anchor in handler.split():
        path, method = anchor.split("#")
        ledger.require(re.fullmatch(r"src/(?:\w+/)*\w+\.rs", path) and re.fullmatch(r"\w+", method),
                       "invalid handler")
        raw = blob(revision, path)
        lines = [n for n, line in enumerate(raw.decode().splitlines(), 1)
                 if re.search(r"\bfn\s+" + method + r"\s*\(", line)]
        ledger.require(len(lines) == 1, "missing or ambiguous handler")
        result.append(dict(anchor=anchor, line=lines[0], sha256=ledger.digest(raw)))
    return result


def same_states(old, target, states):
    for key in states:
        ledger.require(ledger.encode(old[key]) == ledger.encode(target[key]), "web state changed since capture")


def scope(path, receipt, repo):
    raw = pinned(path, "scope.lock.json", receipt)
    lock, selected, web = ui.load(path, repo)
    ledger.require(raw == ledger.encode(lock) and lock["approved"] is False
                   and type(lock["behavioral_passes"]) is int and lock["behavioral_passes"] == 0,
                   "wrong or approved F01 scope")
    return lock, selected, web


def catalog(selected, web, legacy):
    rows = list(ui.catalog(selected, web))
    # Before the topic adapter only this unused entry differed in the guide catalog.
    if legacy:
        row = next(r for r in rows if r["kind"] == "web_state" and r["id"] == topic.STATE)
        row.update(status="needs_adapter", variants=[], local_dataset=None, assertions=row["assertions"][:-4])
    return b"".join(map(ledger.encode, rows)), Counter(row["status"] for row in rows)


def pictures(row, steps, topics):
    for step in steps:
        snapshot = row[step]
        role = "topic" if topics else row["role"]
        image = "-".join((row["viewport"], row["locale"], role, row["variant"], step)) + ".webp"
        ledger.require(snapshot["image"] == image and Path(image).name == image, "wrong picture")
        ledger.hexadecimal(snapshot["rgb_sha256"])
        yield image, snapshot["rgb_sha256"], ui.SIZES[row["viewport"]]


def check_local(data, web, lock, *, topics):
    original = ledger.encode(data)
    copy = deepcopy(data)
    if topics:
        topic.evaluate(copy, ui.CLIENTS, lock["plan_sha256"])
        ledger.require(all(r["issues"] == ["changed:destinations"] for r in copy["controls"]),
                       "topic control did not isolate the changed link")
    else:
        try:
            ui.evaluate(copy, web, lock)
        except KeyError as exc:
            raise ValueError("incomplete guide observation") from exc
    ledger.require(ledger.encode(copy) == original, "inconsistent browser result")
    images = []
    for row in data["observations"]:
        if topics:
            ledger.fields(row, (*FIELDS, *VIEWS))
            for step in VIEWS:
                snapshot = row[step]
                ledger.require(type(snapshot["status"]) is int and snapshot["browser_locale"] is True
                               and snapshot["route"] is True and snapshot["client_settings"] is True
                               and all(type(snapshot.get(k)) is bool for k in topic.CHECKS)
                               and type(snapshot["projects_seen"]) is int
                               and (not snapshot["content"]
                                    or snapshot["projects_seen"] == len(topic.names(row["variant"]))),
                               "incomplete topic snapshot")
                ledger.require(("ce_copy_differences" in snapshot) == (row["locale"] == "ru-RU"),
                               "missing or extra translation diagnostics")
                differences = snapshot.get("ce_copy_differences", [])
                ledger.require(isinstance(differences, list)
                               and set(differences) <= {"filter", "heading", "prompt"}
                               and len(set(differences)) == len(differences)
                               and (row["locale"] == "ru-RU" or not differences)
                               and ("prompt" not in differences or row["variant"] == "short"),
                               "invalid translation diagnostic")
        else:
            captured = (*VIEWS, "refresh_status", "keyboard", "readback") if row["status"] == 200 else ()
            ledger.fields(row, (*FIELDS, "status", "blocked", "failed", "errors", *captured))
            ledger.require(type(row["status"]) is int and row["blocked"] == 0,
                           "unfinished browser read")
            if row["status"] != 200:
                ledger.require(row["id"] == "wiki/page" and row["role"] == "guest" and row["status"] == 404,
                               "unexpected or fabricated denial")
                continue
            route = web[row["id"]]
            ledger.require(type(row["refresh_status"]) is int
                           and all(type(row[k]) is bool for k in ("keyboard", "readback")),
                           "missing browser readback")
            for step in VIEWS:
                snapshot = row[step]
                ledger.require(snapshot.get("route_matches") is True
                               and snapshot.get("page_id") == route["action"].replace("/", ":")
                               and isinstance(snapshot.get("scripts"), list)
                               and ui.entry(route) in snapshot["scripts"], "wrong guide route or script")
        images.extend(pictures(row, VIEWS, topics))
    for control in data.get("controls", []):
        ledger.fields(control, (*FIELDS, "changed"))
        images.extend(pictures(control, ("changed",), True))
    return images


def verify_images(root, images):
    from PIL import Image

    names = {name for name, _, _ in images}
    ledger.require(len(images) == len(names) and {p.name for p in root.iterdir()} == names | {"ui.json", "ui.jsonl"},
                   "unexpected or missing browser evidence")
    for name, expected, size in images:
        with Image.open(BytesIO(ledger.read_file(root, name)), formats=["WEBP"]) as image:
            ledger.require(image.size == size and not image.is_animated
                           and ledger.digest(image.convert("RGB").tobytes()) == expected, "changed screenshot")


def replay(root, receipt, source, target, web, binary, repo, *, topics):
    lock, selected = source
    states = [topic.STATE] if topics else ui.ADAPTERS
    same_states(selected["web_state"], target["web_state"], states)
    raw = pinned(root, "ui.json", receipt)
    report = ledger.decode(raw)
    legacy = not topics and "observed_web_states" not in report
    index, status = catalog(selected, web, legacy)
    ledger.require(index == ledger.read_file(root, "ui.jsonl"), "catalog mismatch")
    data = report["local"]
    ledger.fields(data, ("runtime", "observations", "controls") if topics else ("runtime", "observations"))
    runtime = data["runtime"]
    ledger.fields(runtime, ("binary_sha256", "chromium", "fonts"))
    ledger.fields(runtime["fonts"], ("monospace", "sans-serif"))
    for digest in runtime["fonts"].values():
        ledger.hexadecimal(digest)
    ledger.require(runtime["binary_sha256"] == binary and re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", runtime["chromium"]),
                   "unexpected binary or browser")
    expected = dict(ce_sha=ledger.CE, ce_version=ce_sources.VERSION, plan_sha256=lock["plan_sha256"],
                    scope_approved=False, scope_gitcrab_sha=lock["gitcrab_sha"], catalog_sha256=ledger.digest(index),
                    status=status, without_page_script=sum(ui.entry(s) is None for s in web.values()),
                    paired=0, behavioral_passes=0, clients=ui.CLIENTS, blocked_legs=list(ledger.LEGS),
                    reference="missing", local=data)
    images = check_local(data, web, lock, topics=topics)
    if not legacy:
        expected["observed_web_states"] = Counter(r["id"] for r in data["observations"])
    if topics:
        differences = Counter(k for r in data["observations"] for step in VIEWS
                              for k in r[step].get("ce_copy_differences", []))
        expected.update(component_votes=0, topic_source=topic.sources(repo, web[topic.STATE]),
                        outcome="difference" if any(r["issues"] for r in data["observations"]) else "local_match",
                        ce_copy_differences=differences)
    ledger.require(raw == ledger.encode(expected), "unreproducible UI report")
    verify_images(root, images)
    return data, dict(receipt=receipt, plan_sha256=lock["plan_sha256"], catalog_sha256=ledger.digest(index),
                      pictures=len(images), drivers=drivers(legacy))
