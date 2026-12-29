"""Create one disposable Vultr instance for a confirmed Actions dispatch."""
from base64 import b64encode
from http.client import HTTPException, HTTPSConnection
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode

PLAN = "voc-g-8c-32gb-160s-amd"
REGION = "fra"
OS_ID = 2284
MAX_HOURLY = 0.33
TAGS = ["gitcrab-e8", "git-rust-git-crab"]
RUN = r"[1-9][0-9]{0,19}"
ATTEMPT = r"[1-9][0-9]{0,9}"


def run_name(run_id, attempt):
    if not re.fullmatch(RUN, run_id) or not re.fullmatch(ATTEMPT, attempt):
        raise ValueError("invalid run")
    return f"gitcrab-e8-{run_id}-{attempt}"


def resource_id(value):
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?", value):
        raise ValueError("invalid resource ID")
    return value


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


def request(method, path, payload=None):
    headers = {"Authorization": "Bearer " + os.environ["VULTR_API_KEY"]}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = HTTPSConnection("api.vultr.com", timeout=12)
    try:
        conn.request(method, "/v2/" + path, json.dumps(payload) if payload is not None else None, headers)
        response = conn.getresponse()
        if response.status == 404 and method in ("GET", "DELETE") and "?" not in path:
            return None
        if response.status in (408, 409, 423, 429) or 500 <= response.status <= 599:
            raise Temporary
        if method == "DELETE" and response.status in (200, 202, 204):
            return None
        if response.status not in (200, 201, 202):
            # Neither the response body nor the request is safe to log.
            print(f"Vultr {method} {path.split('/')[0]} returned HTTP {response.status}", file=sys.stderr)
            raise ValueError("unexpected status")
        data = json.loads(response.read())
        if not isinstance(data, dict):
            raise ValueError("invalid response")
        return data
    finally:
        conn.close()


def inventory(kind):
    key = "firewall_groups" if kind == "firewalls" else kind
    params = {"per_page": 500}
    seen = set()
    while True:
        path = kind + "?" + urlencode(params)
        data = retry(lambda: request("GET", path))
        items = data[key]
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("invalid inventory")
        yield from items
        cursor = data["meta"]["links"]["next"]
        if cursor == "":
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise ValueError("invalid pagination")
        seen.add(cursor)
        params["cursor"] = cursor


def check_plan():
    plans = [p for p in inventory("plans") if p["id"] == PLAN]
    if len(plans) != 1:
        raise ValueError("missing plan")
    plan = plans[0]
    cost = plan["location_cost"].get(REGION, plan)["hourly_cost"]
    if (not 0 < cost <= MAX_HOURLY or plan["vcpu_count"] != 8 or plan["ram"] != 32768
            or plan["disk"] < 160 or REGION not in plan["locations"]):
        raise ValueError("unexpected plan")
    region = retry(lambda: request("GET", f"regions/{REGION}/availability?type=voc"))
    if PLAN not in region["available_plans"]:
        raise ValueError("plan unavailable")
    print(f"Vultr {PLAN} in {REGION} at ${cost:.3f}/hour before tax")


def cloud_config(base):
    config = {
        "ssh_deletekeys": True,
        "ssh_keys": {
            "ed25519_private": (base / "host").read_text(),
            "ed25519_public": (base / "host.pub").read_text().strip(),
        },
        "disable_root": False,
        "allow_public_ssh_keys": False,
        "ssh_pwauth": False,
        "users": [{"name": "root", "ssh_authorized_keys": [(base / "client.pub").read_text().strip()]}],
    }
    return b64encode(("#cloud-config\n" + json.dumps(config) + "\n").encode()).decode()


def public_ip(value):
    ip = IPv4Address(value)
    if not ip.is_global or ip.is_multicast:
        raise ValueError("expected public IPv4")
    return str(ip)


def firewall(name, address):
    group = request("POST", "firewalls", {"description": name})["firewall_group"]
    if group["description"] != name or group["instance_count"] != 0:
        raise ValueError("unexpected firewall")
    group_id = resource_id(group["id"])
    path = f"firewalls/{group_id}/rules"
    rule = {"ip_type": "v4", "protocol": "tcp", "subnet": address, "subnet_size": 32, "port": "22"}
    request("POST", path, rule)
    # An empty Vultr firewall permits inbound traffic. Verify the rule before renting.
    rules = retry(lambda: request("GET", path + "?per_page=500"))
    if (rules["meta"]["total"] != 1 or len(rules["firewall_rules"]) != 1
            or rules["firewall_rules"][0].get("source", "") != ""
            or not dict(rule, action="accept").items() <= rules["firewall_rules"][0].items()):
        raise ValueError("unexpected firewall rules")
    return group_id


def wait_for_ip(instance_id, name, group_id):
    if len(instance_id) != 36:
        raise ValueError("unexpected instance ID")
    for _ in range(48):
        time.sleep(5)
        result = retry(lambda: request("GET", "instances/" + instance_id))
        if result is None or result["instance"]["status"] == "pending":
            continue
        vm = result["instance"]
        if (vm["id"] != instance_id or vm["label"] != name or sorted(vm["tags"]) != sorted(TAGS)
                or vm["plan"] != PLAN or vm["region"] != REGION or vm["os_id"] != OS_ID
                or vm["firewall_group_id"] != group_id):
            raise ValueError("unexpected instance")
        if (vm["status"] == "active" and vm["power_status"] == "running" and vm["server_status"] == "ok"
                and vm["main_ip"] != "0.0.0.0"):
            return public_ip(vm["main_ip"])
    raise ValueError("no public IP")


def provision(base, name):
    address = public_ip((base / "runner-ip").read_text().strip())
    data = cloud_config(base)
    check_plan()
    if any(TAGS[0] in (vm.get("tags") or []) or vm["label"] == name for vm in inventory("instances")):
        raise ValueError("previous lab still present")
    if any(group["description"] == name for group in inventory("firewalls")):
        raise ValueError("existing firewall")
    group_id = firewall(name, address)
    # Never retry a create after a timeout. Cleanup discovers partial labs by run and attempt.
    instance = request("POST", "instances", {
        "region": REGION, "plan": PLAN, "os_id": OS_ID, "user_scheme": "root",
        "label": name, "hostname": name, "tags": TAGS, "firewall_group_id": group_id,
        "enable_ipv6": False, "backups": "disabled", "ddos_protection": False,
        "activation_email": False, "user_data": data,
    })["instance"]
    ip = wait_for_ip(resource_id(instance["id"]), name, group_id)
    (base / "known_hosts").write_text(f"{ip} " + (base / "host.pub").read_text())
    (base / "ip").write_text(ip + "\n")


def main():
    os.umask(0o077)
    if (os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_REPOSITORY") != "git-rust/git-crab"
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_REF_PROTECTED") != "true"
            or os.environ.get("CONFIRMED") != "true" or not os.environ.get("VULTR_API_KEY", "").strip()):
        print("Expected a confirmed dispatch on protected main and VULTR_API_KEY.", file=sys.stderr)
        return 2
    try:
        name = run_name(os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"])
        provision(Path(os.environ["RUNNER_TEMP"]) / "vultr", name)
    except (ValueError, KeyError, TypeError, OSError, Temporary, HTTPException):
        print("Vultr setup failed. Check API access, plan price, capacity and cleanup.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
