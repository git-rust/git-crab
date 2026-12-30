"""Run Terraform in private runner storage. Vultr CLI access is read-only."""
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PLAN = "voc-g-8c-32gb-160s-amd"
REGION = "fra"
TAGS = ["gitcrab-e8", "git-rust-git-crab"]
NAME = re.compile(r"gitcrab-e8-([1-9][0-9]{0,19})-([1-9][0-9]{0,9})")
GROUP = "vultr_firewall_group.bench"
RULE = "vultr_firewall_rule.ssh"
VM = "vultr_instance.bench[0]"


class LabError(Exception):
    """Only locally defined messages may reach the job log."""


def run_name(run_id, attempt):
    name = f"gitcrab-e8-{run_id}-{attempt}"
    if not NAME.fullmatch(name):
        raise LabError("Invalid run ID or attempt")
    return name


def base():
    return Path(os.environ["RUNNER_TEMP"]) / "vultr"


def invoke(tool, *args, cwd, stage):
    # Provider diagnostics, state and inventory can contain credentials.
    process = subprocess.run([base() / tool, *args], cwd=cwd, capture_output=True, text=True)
    if process.returncode:
        raw = (process.stderr + process.stdout).replace(r'\"', '"')
        status = re.search(r'(?:HTTP(?:/\d\.\d)?\s+|["\x27]?status["\x27]?\s*[:=]\s*)([45]\d\d)\b', raw)
        detail = f"HTTP {status[1]}" if status else f"exit {process.returncode}"
        for address in (GROUP, RULE, VM):
            kind, name = address.removesuffix("[0]").split(".")
            if (f"with {address}," in raw or f"When applying changes to {address}," in raw
                    or f'in resource "{kind}" "{name}"' in raw):
                detail += f" on {address}"
                break
        if "Error: Resource postcondition failed" in raw:
            detail += ", postcondition failed"
        elif "Error: Provider produced inconsistent result after apply" in raw:
            detail += ", inconsistent provider result"
            if "Root object was present, but now absent" in " ".join(raw.split()):
                detail += ", object absent on read-back"
        raise LabError(f"{stage} failed ({detail})")
    return process.stdout


def cli(*args):
    raw = invoke("vultr-cli", "--config=", "--output=json", *args, cwd=base(),
                 stage="Vultr " + " ".join(args[:2]))
    try:
        return json.loads(raw)
    except ValueError:
        raise LabError("Invalid Vultr CLI JSON") from None


def inventory(kind, *ids):
    commands = {"instances": ("instance", "list"), "firewall_groups": ("firewall", "group", "list"),
                "firewall_rules": ("firewall", "rule", "list")}
    cursor = ""
    seen = set()
    rows = []
    while True:
        page = cli(*commands[kind], *ids, "--per-page=500", f"--cursor={cursor}")
        items = page[kind]
        total = page["meta"]["total"]
        if type(total) is not int or total < 0:
            raise LabError(f"Invalid {kind} inventory count")
        if items is None and total == 0:
            items = []
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise LabError(f"Malformed {kind} inventory")
        rows.extend(items)
        links = page["meta"]["links"]
        cursor = "" if links is None else links["next"]
        if cursor == "":
            if len(rows) != total or len({r["id"] for r in rows}) != len(rows):
                raise LabError(f"Incomplete or duplicate {kind} inventory")
            return rows
        if not isinstance(cursor, str) or cursor in seen:
            raise LabError(f"Invalid {kind} cursor")
        seen.add(cursor)


def terraform(work, command, *args):
    return invoke("terraform", command, *args, cwd=work, stage=f"Terraform {command}")


def workspace(name, **settings):
    work = base() / name
    work.mkdir(mode=0o700, exist_ok=True)
    for file in ("main.tf", ".terraform.lock.hcl", ".terraform"):
        if not (work / file).exists():
            (work / file).symlink_to(base() / file)
    run_id, attempt = NAME.fullmatch(name).groups()
    # Imports and destroys never need real SSH material or permission to create.
    variables = {"run_id": run_id, "attempt": attempt, "confirmed": False, "runner_ip": "192.0.2.1",
                 "client_public": "", "host_public": "", "host_private": ""}
    (work / "lab.auto.tfvars.json").write_text(json.dumps(variables | settings))
    return work


def public_ip(value):
    ip = IPv4Address(value)
    if not ip.is_global or ip.is_multicast:
        raise LabError("Expected public IPv4")
    return str(ip)


def check_plan():
    data = json.loads((base() / "catalog.json").read_text())
    plans = [p for p in data["plans"] if p["id"] == PLAN]
    if len(plans) != 1 or data["meta"]["links"]["next"]:
        raise LabError("Missing or incomplete Vultr plan catalog")
    plan = plans[0]
    cost = plan["location_cost"].get(REGION, plan)["hourly_cost"]
    if (not 0 < cost <= 0.33 or plan["vcpu_count"] != 8 or plan["ram"] != 32768
            or plan["disk"] < 160 or REGION not in plan["locations"]):
        raise LabError("Plan capacity or hourly price outside approved limits")
    if PLAN not in cli("regions", "availability", REGION)["available_plans"]["available_plans"]:
        raise LabError("Plan unavailable in Frankfurt")
    print(f"Vultr {PLAN} in {REGION} at ${cost:.3f}/hour before tax", flush=True)


def apply(work, expected, *args, group_id=None):
    terraform(work, "plan", "-input=false", "-no-color", "-out=lab.tfplan", *args)
    plan = json.loads(terraform(work, "show", "-json", "lab.tfplan"))
    changes = {r["address"]: r["change"] for r in plan["resource_changes"]
               if r["change"]["actions"] != ["no-op"]}
    if set(changes) != expected or any(c["actions"] != ["create"] for c in changes.values()):
        raise LabError("Refusing unexpected Terraform changes")
    if VM in changes:
        vm = changes[VM]["after"]
        if (vm["plan"], vm["region"], vm["label"], vm["firewall_group_id"]) != (PLAN, REGION, work.name, group_id):
            raise LabError("VM does not match approved plan or attempt")
    terraform(work, "apply", "-input=false", "-no-color", "lab.tfplan")


def verify_firewall(name, address):
    groups = [g for g in inventory("firewall_groups") if g["description"] == name]
    if len(groups) != 1 or groups[0]["instance_count"] != 0:
        raise LabError("Cannot verify a unique detached firewall")
    group_id = groups[0]["id"]
    rules = inventory("firewall_rules", group_id)
    if len(rules) != 1:
        raise LabError("Expected exactly one SSH rule")
    rule = rules[0]
    expected = {"ip_type": "v4", "action": "accept", "protocol": "tcp",
                "subnet": address, "subnet_size": 32, "port": "22"}
    mismatches = [key for key, value in expected.items() if rule.get(key) != value]
    if rule.get("source") not in ("", f"{address}/32"):
        mismatches.append("source")
    if mismatches:
        raise LabError("SSH rule mismatch in " + ", ".join(mismatches))
    print(f"{name} — firewall verified, source " + ("runner /32" if rule["source"] else "empty"), flush=True)
    return group_id


def provision(name, *, firewall_only):
    path = base()
    address = public_ip((path / "runner-ip").read_text().strip())
    check_plan()
    if any(TAGS[0] in (vm["tags"] or []) or vm["label"] == name for vm in inventory("instances")):
        raise LabError("Previous lab still present")
    if any(group["description"] == name for group in inventory("firewall_groups")):
        raise LabError("Firewall already exists for this attempt")
    keys = {} if firewall_only else {
        "client_public": (path / "client.pub").read_text().strip(),
        "host_public": (path / "host.pub").read_text().strip(),
        "host_private": (path / "host").read_text(),
    }
    work = workspace(name, runner_ip=address, confirmed=not firewall_only,
                     check_firewall=firewall_only, firewall_only=firewall_only, **keys)
    print(f"{name} — provisioning SSH firewall", flush=True)
    try:
        apply(work, {GROUP, RULE}, "-var=firewall_only=true")
    except LabError as error:
        # Report only fixed field names. A good read-back never overrides a failed apply.
        print(error, file=sys.stderr)
        verify_firewall(name, address)
        raise LabError("Stopped after failed firewall setup") from None
    group_id = verify_firewall(name, address)
    if firewall_only:
        return
    print(f"{name} — provisioning VM", flush=True)
    apply(work, {VM}, group_id=group_id)
    ip = public_ip(terraform(work, "output", "-raw", "ipv4").strip())
    instances = [vm for vm in inventory("instances") if vm["label"] == name]
    if (len(instances) != 1 or instances[0]["main_ip"] != ip or instances[0]["firewall_group_id"] != group_id
            or sorted(instances[0]["tags"]) != sorted(TAGS)):
        raise LabError("Cannot verify VM address, tags or firewall")
    (path / "known_hosts").write_text(f"{ip} " + (path / "host.pub").read_text())
    (path / "ip").write_text(ip + "\n")


def main():
    os.umask(0o077)
    mode = os.environ.get("MODE")
    firewall_only = mode == "firewall"
    if (os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_REPOSITORY") != "git-rust/git-crab"
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_REF_PROTECTED") != "true"
            or mode not in ("firewall", "smoke", "compatibility", "performance", "full")
            or os.environ.get("CONFIRMED") != ("false" if firewall_only else "true")
            or not os.environ.get("VULTR_API_KEY", "").strip()):
        print("Check protected main dispatch, mode, cost confirmation and VULTR_API_KEY.", file=sys.stderr)
        return 2
    try:
        provision(run_name(os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]), firewall_only=firewall_only)
    except LabError as error:
        print(error, file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Invalid setup data ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
