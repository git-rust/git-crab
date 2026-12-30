#!/usr/bin/env python3
"""Private infrastructure for the unchanged GitLab QA service factories."""
from contextlib import contextmanager, nullcontext
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from http.client import HTTPConnection
from ipaddress import IPv4Interface
import json
import os
from pathlib import Path
import re
import secrets
import smtplib
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit


IMAGES = {
    "smtp": "mailhog/mailhog:v1.0.0",
    "webhooks": "thiht/smocker:0.18.5",
    "runner": "gitlab/gitlab-runner:alpine-v19.6.0",
    "registry": "registry:2.8.3",
}

CE_CONFIG = {
    "service_ping_disabled": "gitlab_rails['usage_ping_enabled'] = false\n",
    "metrics": """puma['exporter_enabled'] = true
puma['exporter_address'] = '0.0.0.0'
puma['exporter_port'] = 8083
sidekiq['metrics_enabled'] = true
sidekiq['listen_address'] = '0.0.0.0'
sidekiq['listen_port'] = 8082
""",
}
SMOCKER = re.compile(r"smocker-service-[a-f0-9]{12}")


def docker(*args):
    result = subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", *args],
                            capture_output=True, timeout=120)
    if result.returncode:
        raise ValueError(f"disposable service failed: docker {args[0]}")
    return result.stdout.decode().strip()


def inspect(network):
    details, = json.loads(docker("network", "inspect", network))
    if details["Internal"] is not True:
        raise ValueError("QA service network is not internal")
    return details


def private_ip(value):
    ip = IPv4Interface(value).ip
    if not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        raise ValueError("expected private bridge address")
    return str(ip)


@contextmanager
def bridge():
    name = "qa-" + secrets.token_hex(12)
    docker("network", "create", "--internal", "--driver", "bridge", "--opt",
           "com.docker.network.bridge.host_binding_ipv4=127.0.0.1", name)
    try:
        inspect(name)
        yield name
    finally:
        try:
            # QA normally removes its own containers. An interrupted spec may leave them behind.
            for cid, item in inspect(name)["Containers"].items():
                if (SMOCKER.fullmatch(item["Name"]) or item["Name"].startswith(("qa-runner-", "runner-for-"))
                        or item["Name"] in (f"{name}-smtp", f"{name}-registry")):
                    docker("rm", "-fv", cid)
        finally:
            docker("network", "rm", name)


def start(network, service):
    cid = docker("run", "-d", "--rm", "--pull=never", "--network", network, "--name", f"{network}-{service}",
                 "--log-driver=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", IMAGES[service])
    host = private_ip(inspect(network)["Containers"][cid]["IPv4Address"])
    wait_ready(host, service)
    return host


def wait_ready(host, service):
    port, path = (8025, "/api/v2/messages") if service == "smtp" else (5000, "/v2/")
    last_error = None
    for _ in range(50):
        client = HTTPConnection(host, port, timeout=2)
        try:
            client.request("GET", path)
            if client.getresponse().status == 200:
                if service == "registry":
                    return
                with smtplib.SMTP(host, 1025, timeout=2) as smtp:
                    if smtp.ehlo()[0] == 250:
                        return
        except OSError as exc:
            last_error = exc
        else:
            last_error = None
        finally:
            client.close()
        time.sleep(0.2)
    raise ValueError(f"{service} failed readiness check") from last_error


def sendmail(host, stream):
    raw = stream.read().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    headers = BytesHeaderParser().parsebytes(raw)
    sender, = getaddresses(headers.get_all("From", []))
    recipients = [addr for _, addr in getaddresses(headers.get_all("To", []) + headers.get_all("Cc", []))]
    with smtplib.SMTP(private_ip(host), 1025, timeout=10) as smtp:
        if smtp.sendmail(sender[1], recipients, raw):
            raise ValueError("recipient rejected")


def nss_library():
    library = Path("/usr/lib/x86_64-linux-gnu/libnss_wrapper.so")
    if not library.is_file():
        raise ValueError("webhooks requires libnss-wrapper on Linux x86_64")
    return str(library)


def write_hosts(network, path):
    lines = [Path("/etc/hosts").read_text().rstrip()]
    for item in inspect(network)["Containers"].values():
        if SMOCKER.fullmatch(item["Name"]):
            address = private_ip(item["IPv4Address"])
            lines.append(f"{address} {item['Name']}.{network}")
    content = "\n".join(lines) + "\n"
    if not path.exists() or path.read_text() != content:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(content)
        tmp.replace(path)


@contextmanager
def watch_smocker(network, path):
    # QA selects a new name inside Smocker.create. Mirror Docker DNS for clients on the Linux host.
    write_hosts(network, path)
    stop = threading.Event()
    errors = []

    def update():
        try:
            while not stop.wait(0.5):
                write_hosts(network, path)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=update, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        if errors:
            raise ValueError("Smocker name resolution failed") from errors[0]


@contextmanager
def services(root, target, profile):
    qa, forge = {}, {}
    config = dict(ce_network=None, ce_config=CE_CONFIG.get(profile, ""), qa_env=qa, forge_env=forge)
    if profile not in ("smtp", "migrations", "webhooks"):
        yield config
        return
    with bridge() as network, tempfile.TemporaryDirectory(dir=root) as work:
        config["ce_network"] = network
        if profile == "webhooks":
            docker("image", "inspect", IMAGES[profile])
            path = Path(work) / "hosts"
            forge.update(LD_PRELOAD=nss_library(), NSS_WRAPPER_HOSTS=str(path))
            qa.update(forge, QA_DOCKER_NETWORK=network)
            bypass = f"127.0.0.1,localhost,.{network}"
            qa.update(no_proxy=bypass, NO_PROXY=bypass)
            with watch_smocker(network, path):
                yield config
        else:
            host = start(network, "smtp")
            bypass = f"127.0.0.1,localhost,{host}"
            qa.update(MAILHOG_HOSTNAME=host, no_proxy=bypass, NO_PROXY=bypass)
            if profile == "migrations":
                qa["QA_ALLOW_LOCAL_REQUESTS"] = "true"
            if target == "gitlab":
                config["ce_config"] = f"""gitlab_rails['gitlab_email_enabled'] = true
gitlab_rails['smtp_enable'] = true
gitlab_rails['smtp_address'] = '{host}'
gitlab_rails['smtp_port'] = 1025
gitlab_rails['smtp_enable_starttls_auto'] = false
"""
            else:
                forge.update(FORGE_SENDMAIL=str(Path(__file__).resolve()), FORGE_E2E_SMTP_HOST=host)
            yield config


def runner_allowed():
    return (os.environ.get("GITLAB_E2E_TRUSTED_RUNNER") == "1"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_EVENT_NAME") in ("push", "workflow_dispatch", "schedule")
            and os.environ.get("GITHUB_REPOSITORY") == "git-rust/git-crab"
            and os.environ.get("GITHUB_REF") == "refs/heads/main")


@contextmanager
def relay(host, destination):
    if __package__:
        from deploy.ce_lab import Lab, Relay
    else:
        from ce_lab import Lab, Relay
    with Lab((host, 0), Relay) as server:
        server.target = destination
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"{host}:{server.server_address[1]}"
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def runner(root, target, profile, url, admin_token, *, network=None):
    # The upstream project runner creates and registers itself with its own API token.
    if not runner_allowed():
        raise ValueError("QA's privileged Runner requires opt-in on a trusted GitHub-hosted main run")
    origin = urlsplit(url)
    if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
        raise ValueError("expected loopback QA server")
    with (bridge() if network is None else nullcontext(network)) as net:
        subnet, = inspect(net)["IPAM"]["Config"]
        gateway = private_ip(subnet["Gateway"])
        registry = start(net, "registry")
        with relay(gateway, ("127.0.0.1", origin.port)) as endpoint, relay("127.0.0.1", (registry, 5000)) as local:
            # QA unconditionally runs docker pull. Serve only the preloaded Runner over loopback.
            image = IMAGES["runner"]
            alias = f"{local}/{image}"
            docker("tag", image, alias)
            try:
                docker("push", alias)
                namespace, tag = image.split("/")
                yield dict(QA_DOCKER_NETWORK=net, QA_CONTAINER_REGISTRY_HOST=local,
                           QA_RUNNER_CONTAINER_NAMESPACE=namespace, QA_RUNNER_CONTAINER_IMAGE=tag,
                           QA_RUNNER_GITLAB_URL=f"http://{endpoint}", QA_RUNNER_CLONE_URL=f"http://{endpoint}")
            finally:
                docker("image", "rm", alias)


if __name__ == "__main__":
    if sys.argv[1:] != ["-i", "-t"]:
        sys.exit(2)
    sendmail(os.environ["FORGE_E2E_SMTP_HOST"], sys.stdin.buffer)
