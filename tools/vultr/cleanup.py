"""Reconcile one ended attempt or expired labs, including interrupted applies."""
from datetime import datetime
import json
import os
import re
import sys
import time

from lab import GROUP, NAME, RULE, TAGS, VM, LabError, inventory, run_name, terraform, workspace

TTL = 6 * 3600
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def candidates(selection, cutoff, original=None):
    groups = {}
    attached = {}
    for kind, field, address in (("instances", "label", VM), ("firewall_groups", "description", GROUP)):
        for row in inventory(kind):
            name = row[field]
            if original and address in original and row["id"] == original[address]["id"] and name != selection:
                raise LabError(f"{selection} resource was renamed during cleanup")
            if address == VM and row["firewall_group_id"]:
                attached.setdefault(row["firewall_group_id"], []).append(row["id"])
            if not NAME.fullmatch(name) or (selection is not None and name != selection):
                continue
            group = groups.setdefault(name, {})
            if address in group:
                raise LabError(f"{name} has ambiguous resources")
            if address == VM:
                if (not re.fullmatch(UUID, row["id"]) or not isinstance(row["tags"], list)
                        or sorted(row["tags"]) != sorted(TAGS)):
                    raise LabError(f"{name} has unexpected VM identity")
            elif not re.fullmatch(f"{UUID}|[0-9a-f]{{8}}", row["id"]):
                raise LabError(f"{name} has unexpected firewall ID")
            created = datetime.fromisoformat(row["date_created"])
            if created.tzinfo is None:
                # Some Vultr firewalls omit the UTC offset. Exact recovery
                # compares the raw timestamp for identity and never infers age.
                exact_firewall = selection == name and cutoff is None and address == GROUP
                if not exact_firewall or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?", row["date_created"]
                ):
                    raise LabError(f"{name} has no creation time zone")
            group[address] = row

    for name, group in groups.items():
        vm = group.get(VM)
        fw = group.get(GROUP)
        if vm and vm["firewall_group_id"] != (fw["id"] if fw else ""):
            raise LabError(f"{name} has an unexpected firewall")
        if fw:
            if attached.get(fw["id"], []) != ([vm["id"]] if vm else []):
                raise LabError(f"{name} firewall referenced by another instance")
            if type(fw["instance_count"]) is not int or fw["instance_count"] < 0:
                raise LabError(f"{name} has an invalid attachment count")
        if cutoff is None or all(datetime.fromisoformat(r["date_created"]).timestamp() <= cutoff
                                 for r in group.values()):
            yield name, group


def state(work):
    data = json.loads(terraform(work, "show", "-json"))
    resources = data.get("values", {}).get("root_module", {}).get("resources", [])
    return {r["address"]: r["values"] for r in resources}


def identity(group):
    return {address: (r["id"], r["date_created"]) for address, r in group.items()}


def wait_for(work, expected, original):
    for delay in (0, 1, 2, 4, 8, 8, 8, 8):
        if delay:
            time.sleep(delay)
        current = dict(candidates(work.name, None, original)).get(work.name, {})
        if identity(current) == identity(expected):
            # A zero counter can coexist with the VM's explicit group reference.
            # candidates() verifies every reference. Require zero before group deletion.
            if GROUP not in current or current[GROUP]["instance_count"] == int(VM in expected):
                return
            if VM in expected and current[GROUP]["instance_count"] == 0:
                print(f"{work.name} confirmed VM reference despite zero firewall counter", flush=True)
                return
    if identity(current) == identity(expected):
        raise LabError(f"{work.name} firewall counter still shows unexpected attachments")
    raise LabError(f"{work.name} could not confirm resource identity or deletion")


def remove(name, group):
    work = workspace(name)
    pending = group.copy()
    for address in (VM, GROUP):
        if address not in pending:
            continue
        target = pending[address]["id"]
        tracked = state(work)
        if address not in tracked:
            # After runner loss the detached group owns any remaining rules.
            # Importing just the group also handles a failed rule creation.
            print(f"{name} importing {address}", flush=True)
            terraform(work, "import", "-input=false", "-no-color", address, target)
            tracked = state(work)
        if tracked.get(address, {}).get("id") != target or tracked.keys() - {VM, GROUP, RULE}:
            raise LabError(f"{name} Terraform state does not match the attempt")
        if address == GROUP:
            if VM in tracked or (RULE in tracked and tracked[RULE]["firewall_group_id"] != target):
                raise LabError(f"{name} refusing to remove unrelated Terraform resources")
        wait_for(work, pending, group)
        print(f"{name} destroying {address}", flush=True)
        args = [f"-target={VM}"] if address == VM else []
        terraform(work, "destroy", "-input=false", "-no-color", "-auto-approve", "-refresh=false", *args)
        del pending[address]
        wait_for(work, pending, group)


def clean(selection, cutoff):
    failures = 0
    for name, group in candidates(selection, cutoff):
        try:
            remove(name, group)
        except LabError as error:
            print(f"{name} cleanup failed — {error}", file=sys.stderr)
            failures += 1
    if failures or any(candidates(selection, cutoff)):
        raise LabError("Vultr cleanup incomplete. Check the named lab in the console.")
    print(f"Verified absence of VM and firewall for {selection or 'expired labs'}")


def main(args):
    os.umask(0o077)
    if not os.environ.get("VULTR_API_KEY", "").strip():
        print("VULTR_API_KEY is required", file=sys.stderr)
        return 2
    try:
        if list(args) == ["--expired"]:
            clean(None, time.time() - TTL)
        elif len(args) == 4 and list(args[::2]) == ["--run", "--attempt"]:
            clean(run_name(args[1], args[3]), None)
        else:
            print("Use --expired or --run RUNID --attempt ATTEMPT", file=sys.stderr)
            return 2
    except LabError as error:
        print(error, file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError, OverflowError) as error:
        print(f"Invalid Vultr inventory or Terraform state ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
