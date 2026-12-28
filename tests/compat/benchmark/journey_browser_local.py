"""Fresh, per-role Chromium contexts on the R00 contribution."""

import argparse
import getpass
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
from urllib.parse import quote

import contributor as c
import contributor_local as lab
import journey_browser as q
import ledger
import ui

PROBE = Path(__file__).resolve().with_name("journey_browser_probe.py")


def bind(scope, repo):
    lock, selected, web = ui.load(scope, repo)
    pages = {}
    for case, key in q.STATES.items():
        state = selected["web_state"][key]
        entry = ui.entry(web[key])
        source = selected["page_entry"][entry]
        pages[case] = dict(
            state=key,
            entry=entry,
            page_id=web[key]["action"].replace("/", ":"),
            ce_source=state["ce_source"],
            ce_blob=state["ce_blob"],
            bundle=source["ce_source"],
            locked_roles=state["roles"],
        )
    return dict(
        pages=pages,
        ce_version=lock["ce_version"],
        scope_approved=lock["approved"],
        scope_gitcrab_sha=lock["gitcrab_sha"],
        plan_sha256=lock["plan_sha256"],
        component_votes=0,
        steps=[],
    )


def accounts(binary, root, env):
    # This root is provided only by the verified socket-only lab.
    socket = root / "socket"
    ledger.require(
        socket.is_dir() and not socket.is_symlink() and (socket / ".s.PGSQL.5432").is_socket(),
        "missing owned database",
    )
    db = f"postgresql://{quote(getpass.getuser())}@localhost/postgres?host={quote(str(socket), safe='')}"
    people = {}
    for role, user in c.NAMES.items():
        password = secrets.token_urlsafe(32)
        subprocess.run(
            [binary, "set-password", user],
            input=password + "\n",
            env=env | dict(DATABASE_URL=db),
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=45,
        )
        people[role] = dict(username=user, password=password)
    return people


def observer(binary, report):
    people = {}

    def observe(label, j, origin, tokens, proc, root):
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
            people.update(accounts(binary, root, env))
        pid = j.values["id"]
        iid = j.issue["iid"]
        mr = j.mr["iid"]
        base = "/" + c.PATH + "/-/"
        route = f"/projects/{pid}/"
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
            line=j.content.decode().splitlines()[-1],
            digest=ledger.digest(j.content),
            merged=j.merged,
            pages={k: v["page_id"] for k, v in report["pages"].items()},
            api=dict(
                issue=route + f"issues/{iid}",
                mr=route + f"merge_requests/{mr}",
                file=route + "repository/files/" + quote(lab.git.GUIDE, safe="") + "?ref=main",
            ),
            path=dict(
                issue=base + f"work_items/{iid}",
                mr=base + f"merge_requests/{mr}",
                file=base + "blob/main/" + lab.git.GUIDE,
            ),
            commit_path=base + "commit/" + j.topic,
            decoy=base + "work_items/" + str(j.decoy["iid"]),
        )
        # The visual suite and db_swap both have an unrelated top-level contracts module.
        child = subprocess.run(
            [sys.executable, "-B", PROBE],
            env=env,
            input=ledger.encode(cfg),
            capture_output=True,
            timeout=300,
            check=True,
        )
        data = ledger.decode(child.stdout)
        ledger.require(
            report.setdefault("chromium", data["chromium"]) == data["chromium"], "changed browser"
        )
        if data["control"]:
            report["control"] = data["control"]
        report["steps"].extend(data["steps"])

    return observe


def run(args, result):
    result["stage"] = "ui_sources"
    report = result["browser"] = bind(args.scope, args.ce_source)
    lab.run(args, result, observer=observer(args.binary.resolve(strict=True), report))
    rows = report["steps"]
    ledger.require(
        [r["selector"] for r in rows] == q.selectors() and report.get("control"),
        "incomplete browser timeline",
    )
    result["remaining"].remove("UI")
    result["remaining"].append("other_UI_states_roles_and_clients")
    report["different"] = [row["selector"] for row in rows if row["differences"]]
    report["observed"] = len(rows) - len(report["different"])
    if report["different"]:
        result.update(outcome="difference", failure=dict(owner="T04", step=report["different"][0]))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("scope", "ce-source", "binary", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("source-sha", "binary-sha256"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--lfs", action="store_true")
    args = parser.parse_args()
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
    result.update(mode="composed_browser", outcome="blocked")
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
    print("R00 Chromium", result["stage"], result["outcome"], "paired legs blocked")
    return {"local_match": 0, "difference": 1, "blocked": 2}[result["outcome"]]


if __name__ == "__main__":
    sys.exit(main())
