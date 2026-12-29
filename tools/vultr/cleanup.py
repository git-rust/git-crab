"""Remove one Vultr benchmark attempt or labs at least six hours old."""
from collections import defaultdict
from datetime import datetime
import os
import re
import sys
import time
from typing import NamedTuple

from lab import ATTEMPT, RUN, TAGS, Temporary, inventory, request, resource_id, retry, run_name


NAME = re.compile(f"gitcrab-e8-{RUN}-{ATTEMPT}")
TTL = 6 * 3600


class Resource(NamedTuple):
    id: str
    name: str
    created: datetime
    firewall_id: str | None = None


def identity(kind, item):
    ident = resource_id(item["id"])
    created = datetime.fromisoformat(item["date_created"])
    if created.tzinfo is None:
        raise ValueError("missing timezone")
    if kind == "instances":
        tags = item["tags"]
        if len(ident) != 36 or not isinstance(tags, list) or sorted(tags) != sorted(TAGS):
            raise ValueError("unexpected instance")
        return Resource(ident, item["label"], created, item["firewall_group_id"])
    if type(item["instance_count"]) is not int or item["instance_count"] < 0:
        raise ValueError("invalid attachment count")
    return Resource(ident, item["description"], created)


def candidates(selection, cutoff):
    groups = {}
    attached = defaultdict(list)
    # Vultr can delete a firewall even while it protects unrelated instances.
    # Collect all references, including instances outside the requested run.
    for kind, field in (("instances", "label"), ("firewalls", "description")):
        seen = set()
        for item in inventory(kind):
            name = item[field]
            if kind == "instances" and item.get("firewall_group_id"):
                attached[item["firewall_group_id"]].append(item["id"])
            if not NAME.fullmatch(name) or (selection is not None and name != selection):
                continue
            group = groups.setdefault(name, {})
            if kind in group or item["id"] in seen:
                raise ValueError("ambiguous resource")
            seen.add(item["id"])
            group[kind] = identity(kind, item)

    for group in groups.values():
        instance = group.get("instances")
        firewall = group.get("firewalls")
        if instance and instance.firewall_id != (firewall.id if firewall else ""):
            raise ValueError("unexpected firewall")
        if firewall and attached[firewall.id] != ([instance.id] if instance else []):
            raise ValueError("unexpected attachment")
        if cutoff is None or all(item.created.timestamp() <= cutoff for item in group.values()):
            yield group


def remove(kind, expected):
    path = f"{kind}/{expected.id}"
    sent = False

    def confirmed():
        nonlocal sent
        if kind == "firewalls" and not sent:
            if any(vm["firewall_group_id"] == expected.id for vm in inventory("instances")):
                raise Temporary
        data = request("GET", path)
        if data is None:
            return
        current = data["instance" if kind == "instances" else "firewall_group"]
        if identity(kind, current) != expected:
            raise ValueError("resource changed")
        if not sent and (kind == "instances" or current["instance_count"] == 0):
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
                remove(kind, item)
                checked += 1
        except (ValueError, KeyError, TypeError):
            failed = True
    if failed or any(candidates(selection, cutoff)):
        raise ValueError("resources remain")
    return checked


def main(args):
    if list(args) == ["--expired"]:
        selection = None
        cutoff = time.time() - TTL
    elif (len(args) == 4 and list(args[::2]) == ["--run", "--attempt"]
          and re.fullmatch(RUN, args[1]) and re.fullmatch(ATTEMPT, args[3])):
        selection = run_name(args[1], args[3])
        cutoff = None
    else:
        print("Use --expired or --run RUNID --attempt ATTEMPT", file=sys.stderr)
        return 2
    if not os.environ.get("VULTR_API_KEY", "").strip():
        print("VULTR_API_KEY is required", file=sys.stderr)
        return 2
    try:
        checked = clean(selection, cutoff)
    except (ValueError, KeyError, TypeError, OverflowError):
        print("Cleanup incomplete. Check the Vultr account.", file=sys.stderr)
        return 1
    print(f"Confirmed removal or absence of {checked} resources")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
