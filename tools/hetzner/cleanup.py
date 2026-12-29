"""Remove only a fully identified GitCrab E8 lab or labs at least six hours old."""
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
import json
import os
import re
import sys
import time
from urllib.parse import urlencode

LABELS = {"managed_by": "gitcrab-e8", "repository": "git-rust-git-crab"}
KINDS = ("servers", "primary_ips", "firewalls", "ssh_keys")
RUN = r"[1-9][0-9]{0,19}"
ATTEMPT = r"[1-9][0-9]{0,9}"
NAME = re.compile(f"gc-e8-({RUN})-({ATTEMPT})")
TTL = 6 * 3600


class Temporary(Exception):
    pass


def retry(operation):
    for delay in (0, 1, 2, 4, 8, 8, 8, 8):
        if delay:
            time.sleep(delay)
        try:
            return operation()
        except (Temporary, OSError, HTTPException):
            continue
    raise ValueError("unconfirmed")


def request(method, path):
    conn = HTTPSConnection("api.hetzner.cloud", timeout=10)
    try:
        conn.request(method, "/v1/" + path, headers={"Authorization": "Bearer " + os.environ["HCLOUD_TOKEN"]})
        response = conn.getresponse()
        if response.status == 404 and "?" not in path:
            return None
        if response.status in (408, 409, 423, 429) or 500 <= response.status <= 599:
            raise Temporary
        if method == "DELETE" and response.status in (200, 202, 204):
            return None
        if response.status != 200:
            raise ValueError("unexpected status")
        data = json.loads(response.read())
        if not isinstance(data, dict):
            raise ValueError("invalid response")
        return data
    finally:
        conn.close()


def inventory(kind, selection):
    selector = ",".join(f"{key}={value}" for key, value in selection.items())
    page = 1
    while True:
        params = urlencode({"label_selector": selector, "per_page": 50, "page": page})
        data = retry(lambda: request("GET", f"{kind}?{params}"))
        if not isinstance(data[kind], list):
            raise ValueError("invalid inventory")
        yield from data[kind]
        pagination = data["meta"]["pagination"]
        following = pagination["next_page"]
        if pagination["page"] != page or (following is not None and following != page + 1):
            raise ValueError("invalid pagination")
        if following is None:
            return
        page += 1


def owned(item, selection):
    match = NAME.fullmatch(item["name"])
    labels = item.get("labels") or {}
    if not isinstance(labels, dict):
        return False
    born = labels.get("born")
    if not match or not isinstance(born, str) or not re.fullmatch(r"[1-9][0-9]{9}", born):
        return False
    expected = dict(LABELS, run_id=match[1], attempt=match[2], born=born)
    return labels == expected and selection.items() <= labels.items()


def old_enough(kind, item, cutoff):
    if cutoff is None:
        return True
    if int(item["labels"]["born"]) > cutoff:
        return False
    if kind in ("firewalls", "ssh_keys") and item.get("created") is None:
        return True
    created = datetime.fromisoformat(item["created"])
    if created.tzinfo is None:
        raise ValueError("missing timezone")
    return created.timestamp() <= cutoff


def candidates(selection, cutoff):
    groups = {}
    conflicts = set()
    for kind in KINDS:
        for item in inventory(kind, selection):
            if not owned(item, selection):
                conflicts.add(item["name"])
                continue
            group = groups.setdefault(item["name"], {})
            if kind in group or type(item["id"]) is not int or item["id"] <= 0:
                raise ValueError("ambiguous resource")
            group[kind] = item
    for name, group in groups.items():
        if name in conflicts or len({item["labels"]["born"] for item in group.values()}) != 1:
            raise ValueError("inconsistent launch")
        if all(old_enough(k, v, cutoff) for k, v in group.items()):
            yield group


def detached(kind, item):
    # Never detach a resource. Wait for Hetzner to finish removing the server.
    if kind == "primary_ips":
        if item["type"] != "ipv4":
            raise ValueError("unexpected IP type")
        return item["assignee_id"] is None and item["assignee_type"] == "unassigned"
    if kind == "firewalls":
        return item["applied_to"] == []
    return True


def remove(kind, item, cutoff):
    path = f"{kind}/{item['id']}"
    sent = False

    def confirmed():
        nonlocal sent
        data = request("GET", path)
        if data is None:
            return
        current = data[kind[:-1]]
        if (type(current["id"]) is not int or any(current[k] != item[k] for k in ("id", "name", "labels"))
                or not old_enough(kind, current, cutoff)):
            raise ValueError("resource changed")
        if not sent and detached(kind, current):
            request("DELETE", path)
            sent = True
        raise Temporary

    retry(confirmed)


def clean(selection, cutoff):
    failed = False
    checked = 0
    for group in candidates(selection, cutoff):
        try:
            for kind, item in group.items():
                remove(kind, item, cutoff)
                checked += 1
        except (ValueError, KeyError, TypeError):
            failed = True
    if failed or any(candidates(selection, cutoff)):
        raise ValueError("resources remain")
    return checked


def main(args):
    selection = LABELS.copy()
    if list(args) == ["--expired"]:
        cutoff = time.time() - TTL
    elif (len(args) == 4 and list(args[::2]) == ["--run", "--attempt"]
          and re.fullmatch(RUN, args[1]) and re.fullmatch(ATTEMPT, args[3])):
        selection.update(run_id=args[1], attempt=args[3])
        cutoff = None
    else:
        print("Use --expired or --run RUNID --attempt ATTEMPT", file=sys.stderr)
        return 2
    if not os.environ.get("HCLOUD_TOKEN", "").strip():
        print("HCLOUD_TOKEN is required", file=sys.stderr)
        return 2
    try:
        checked = clean(selection, cutoff)
    except (ValueError, KeyError, TypeError, OverflowError):
        print("Cleanup incomplete. Check the Hetzner project.", file=sys.stderr)
        return 1
    print(f"Confirmed removal or absence of {checked} resources")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
