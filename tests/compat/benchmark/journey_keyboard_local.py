"""Tab and Enter from a merged contributor MR to its issue on a disposable lab."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys

import contributor as c
import contributor_local as lab
import journey_browser_local as browser
import journey_keyboard as nav
import ledger

PROBE = Path(__file__).resolve().with_name("journey_keyboard_probe.py")


def observer(binary, report):
    people = {}

    def observe(label, j, origin, tokens, proc, root):
        if label not in nav.PLAN:
            return
        ledger.require(
            Path.cwd() == root
            and proc.poll() is None
            and lab.clients.digest(f"/proc/{proc.pid}/exe") == j.result["binary_sha256"],
            "lost local lab",
        )
        env = dict(
            PATH=os.environ["PATH"],
            HOME=str(root),
            TMPDIR=str(root),
            TZ="UTC",
            LC_ALL="C",
            PYTHONDONTWRITEBYTECODE="1",
        )
        if "CHROMIUM" in os.environ:
            env["CHROMIUM"] = os.environ["CHROMIUM"]
        if label == "merged":
            people.update(browser.accounts(binary, root, env))
        base = "/" + c.PATH + "/-/"
        route = f"/projects/{j.values['id']}/"
        iid = j.issue["iid"]
        mr = j.mr["iid"]
        cfg = dict(
            base=origin,
            credentials=people,
            actors=j.actors,
            step=label,
            title=c.TITLE,
            username=c.NAMES[c.DEV],
            author=j.actors[c.DEV],
            issue=j.issue,
            mr=j.mr,
            ref="#" + str(iid),
            pages={k: v["page_id"] for k, v in report["pages"].items()},
            api=dict(issue=route + f"issues/{iid}", mr=route + f"merge_requests/{mr}"),
            path=dict(issue=base + f"work_items/{iid}", mr=base + f"merge_requests/{mr}"),
            decoy=base + "work_items/" + str(j.decoy["iid"]),
        )
        try:
            child = subprocess.run(
                [sys.executable, "-B", PROBE],
                env=env,
                input=ledger.encode(cfg),
                capture_output=True,
                timeout=200,
                check=True,
            )
        finally:
            trace = root / "navigation.log"
            if trace.exists():
                steps = ledger.read_file(root, trace.name).decode("ascii").splitlines()
                for step in steps:
                    ledger.token(step)
                report["progress"] = steps
        data = ledger.decode(child.stdout)
        report["steps"].extend(data["steps"])
        if "failure" in data:
            raise c.Handoff(
                "T04", ".".join([label, data["role"], data["viewport"], data["failure"]])
            )
        ledger.require(
            report.setdefault("chromium", data["chromium"]) == data["chromium"], "changed browser"
        )
        if data["control"]:
            report["control"] = data["control"]

    return observe


def run(args, result):
    result["stage"] = "ui_sources"
    report = result["keyboard"] = browser.bind(args.scope, args.ce_source)
    del report["pages"]["file"]
    lab.run(args, result, observer=observer(args.binary.resolve(strict=True), report))
    # Do not let a failing keyboard oracle inherit the underlying lab's local_match.
    result["outcome"] = "blocked"
    report.update(nav.assess(report["steps"], report["control"]))
    if report["different"]:
        result.update(
            outcome="difference", failure=dict(owner="T04", step=next(iter(report["different"])))
        )
    else:
        result["outcome"] = "local_match"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    args.lfs = False
    if (
        args.out.exists()
        or args.out.is_symlink()
        or any(
            args.out.resolve().is_relative_to(root.resolve())
            for root in (ledger.ROOT, args.scope, args.ce_source)
        )
        or any(k in os.environ for k in ("BASE_URL", "DATABASE_URL", "FORGE_REPOS"))
    ):
        parser.error("use an isolated process and fresh output outside source trees")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lab.interrupt)
    result = c.start("none")
    result.update(mode="composed_keyboard", outcome="blocked")
    with args.out.open("xb") as file:
        try:
            run(args, result)
        except c.Handoff as exc:
            result.update(outcome="difference", failure=dict(owner=exc.owner, step=exc.step))
        except lab.t05.Difference as exc:
            result.update(outcome="difference", failure=dict(owner="W03", step=str(exc)))
        except (Exception, KeyboardInterrupt) as exc:
            result.update(outcome="blocked", lab_error=type(exc).__name__)
        result["requested_routes"] = sorted({row["route"] for row in result["steps"]})
        file.write(ledger.encode(result))
    print("R00 keyboard", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
