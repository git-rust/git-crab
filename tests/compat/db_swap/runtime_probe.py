"""Measure runtime settings on the two fresh DB Swap origins."""
import base64
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import time

import lab

SERVICES = {"gitaly", "gitlab-workhorse", "nginx", "postgresql", "puma", "redis", "sidekiq"}
DATABASES = {"ce": lab.DB, "rust": "postgres"}
# GitLab FOSS 19.6.2 doc/install/requirements.md (Main) and GitCrab's
# PL/pgSQL migrations. pg_stat_statements is recommended, not required.
EXTENSIONS = {"ce": {"amcheck", "btree_gist", "pg_trgm", "plpgsql"}, "rust": {"plpgsql"}}
PROJECT_IDS = {"ce": "bigint", "rust": "uuid"}
CLUSTER = """(SELECT encode(sha256(convert_to(system_identifier::text, 'UTF8')), 'hex')
              FROM pg_catalog.pg_control_system())"""
QUERY = f"""
SELECT json_build_object(
    'cluster_sha256', {CLUSTER},
    'database', current_database(),
    'server_version_num', current_setting('server_version_num')::integer,
    'encoding', current_setting('server_encoding'),
    'collate', datcollate, 'ctype', datctype, 'timezone', current_setting('TimeZone'),
    'projects', project.id_type IS NOT NULL, 'project_id_type', project.id_type,
    'extensions', (SELECT coalesce(json_object_agg(extname, extversion ORDER BY extname), '{{}}'::json)
                   FROM pg_catalog.pg_extension),
    'migrations', history.entries, 'latest', history.latest, 'successful', history.successful%s)
FROM pg_catalog.pg_database CROSS JOIN (
    SELECT count(*) AS entries, max(version)::text AS latest, %s AS successful%s FROM public.%s
) AS history LEFT JOIN (
    SELECT pg_catalog.format_type(a.atttypid, a.atttypmod) AS id_type
    FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_attribute AS a ON a.attrelid=c.oid
    WHERE c.oid=to_regclass('public.projects') AND c.relkind IN ('r','p') AND c.relpersistence='p'
      AND a.attname='id' AND a.attnum>0 AND NOT a.attisdropped AND a.attnotnull
) AS project ON true WHERE datname=current_database()
"""
CE_QUERY = QUERY % ("", "true", "", "schema_migrations")
# One snapshot for history, status and fingerprint. Keep the same ordering and
# delimiters as lab_driver.sqlx_digest. A gap in SQLx numbers can be intentional.
NATIVE_QUERY = QUERY % (
    ", 'sqlx_sha256', history.sqlx_sha256",
    "bool_and(success IS TRUE AND checksum IS NOT NULL AND octet_length(checksum)=48)",
    """, encode(sha256(convert_to(string_agg(version::text || ':' || encode(checksum,'hex'),
                                chr(10) ORDER BY version), 'UTF8')), 'hex') AS sqlx_sha256""",
    "_sqlx_migrations",
)


def cluster_id(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value) or value == "0"*64:
        raise ValueError("invalid PostgreSQL system identifier digest")
    return value


def verify_catalog(pg, origin):
    extensions = pg["extensions"]
    if (not isinstance(extensions, dict) or not EXTENSIONS[origin].issubset(extensions)
            or not all(isinstance(k, str) and k.strip() and isinstance(v, str) and re.fullmatch(r"\S+", v)
                       for k, v in extensions.items())):
        raise ValueError("missing or invalid PostgreSQL extensions")
    if pg["encoding"] != "UTF8" or (origin == "rust" and (pg["collate"], pg["ctype"]) != ("C", "C")):
        raise ValueError("unexpected PostgreSQL encoding or locale")
    if pg["projects"] is not True or pg.get("project_id_type") != PROJECT_IDS[origin]:
        raise ValueError("unexpected projects relation")


def verify(item, origin):
    readiness = item.get("readiness")
    if (origin not in lab.READINESS or not isinstance(readiness, dict)
            or readiness.keys() != lab.READINESS[origin][1] or any(v is not True for v in readiness.values())):
        raise ValueError("missing origin application readiness")
    pg = item["postgres"]
    cluster_id(pg.get("cluster_sha256"))
    services = item["services"]
    expected = SERVICES if origin == "ce" else set()
    if (item["origin"] != origin or item["ssh"] is not True or not isinstance(services, dict)
            or (not expected and services) or not all(services.get(k) is True for k in expected)
            or not all(type(v) is bool for v in services.values())):
        raise ValueError("origin services unavailable")
    verify_catalog(pg, origin)
    if (pg["database"] != DATABASES[origin] or pg["successful"] is not True
            or not all(type(pg[k]) is int and pg[k] > 0 for k in ("migrations", "server_version_num"))
            or not all(isinstance(pg[k], str) and pg[k] for k in ("collate", "ctype", "timezone"))
            or not isinstance(pg["latest"], str) or not re.fullmatch("[0-9]+", pg["latest"])):
        raise ValueError("invalid origin database")
    if origin == "rust" and not re.fullmatch("[0-9a-f]{64}", pg.get("sqlx_sha256", "")):
        raise ValueError("invalid SQLx fingerprint")
    if origin == "ce" and "sqlx_sha256" in pg:
        raise ValueError("unexpected SQLx fingerprint")


# GitCrab uses per-queue heartbeat deadlines in src/health/workers.rs.
GRACE = dict(push=180, ci=90, webhook=60, system_webhook=60, rebase=120, ci_child=120,
             ci_delayed=90, ci_merge_request=120, schedule=90, mail=60, integration=60, export=300,
             housekeeping=300, removal=180, package_cleanup=180, registry_cleanup=180)
QUEUE_COUNTS = ("depth", "running", "uncertain", "retries", "terminal_failures")


def verify_workers(summary, origin):
    if not isinstance(summary, dict):
        raise ValueError("missing worker probe")
    if origin == "ce":
        counts = ("processes", "concurrency", "queues")
        digest = summary.get("assignment_sha256")
        if (summary.keys() != {*counts, "assignment_sha256"}
                or not all(type(summary[k]) is int and summary[k] > 0 for k in counts)
                or summary["concurrency"] < summary["processes"]
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or digest == "0"*64):
            raise ValueError("no usable Sidekiq capacity")
        return
    if (origin != "rust" or summary.keys() != {"sample_age", "lease_age", "heartbeats", "workload"}
            or not isinstance(summary["heartbeats"], dict) or summary["heartbeats"].keys() != GRACE.keys()):
        raise ValueError("invalid GitCrab worker sample")
    _verify_workload(summary["workload"])
    _verify_ages(summary)


def _verify_workload(workload):
    if (not isinstance(workload, dict) or workload.keys() != {*QUEUE_COUNTS, "active_transfers", "transfer_limit"}
            or not all(type(count) is int for count in workload.values()) or workload["transfer_limit"] <= 0
            or workload["active_transfers"] != 0 or any(workload[key] for key in QUEUE_COUNTS)):
        raise ValueError("expected an idle GitCrab origin before seeding")


def _verify_ages(summary):
    if (type(summary["sample_age"]) is not int or not 0 <= summary["sample_age"] <= 5
            or type(summary["lease_age"]) is not int or not 0 <= summary["lease_age"] <= 30):
        raise ValueError("invalid GitCrab worker clock")
    for queue, age in summary["heartbeats"].items():
        if age is None and queue == "registry_cleanup":
            continue
        if type(age) is not int or not 0 <= age <= GRACE[queue]:
            raise ValueError("invalid GitCrab heartbeat")


def sidekiq(data):
    rows = data.get("processes")
    if not isinstance(rows, list):
        raise ValueError("missing Sidekiq registration")
    if not rows:
        return None
    identities, queues, assignments = set(), set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid Sidekiq process")
        host, pid, assigned = row.get("hostname"), row.get("pid"), row.get("queues")
        busy, limit = row.get("busy"), row.get("concurrency")
        if (not isinstance(host, str) or not host.strip() or type(pid) is not int or pid < 1
                or (host, pid) in identities or type(busy) is not int or type(limit) is not int
                or limit < 1 or not 0 <= busy <= limit or not isinstance(assigned, list) or not assigned
                or not all(isinstance(q, str) and q.strip() for q in assigned) or len(set(assigned)) != len(assigned)):
            raise ValueError("invalid Sidekiq registration")
        identities.add((host, pid))
        queues.update(assigned)
        assignments.append((limit, assigned))
    # Process registration order varies. Sidekiq can use strict priority within a process.
    encoded = json.dumps(sorted(assignments), separators=(",", ":")).encode()
    return dict(processes=len(rows), concurrency=sum(limit for limit, _ in assignments), queues=len(queues),
                assignment_sha256=hashlib.sha256(encoded).hexdigest())


def heartbeats(data):
    sample, lease = data.get("sampled_at_unix_seconds"), data.get("lease_last_success_unix_seconds")
    queues = data.get("queues")
    if (data.get("phase") != "serving" or data.get("workers_paused") is not False
            or data.get("checkpoint", False) is not None or type(sample) is not int or type(lease) is not int
            or not isinstance(queues, dict) or queues.keys() != GRACE.keys()):
        raise ValueError("invalid GitCrab worker snapshot")
    ages = {}
    workload = dict.fromkeys(QUEUE_COUNTS, 0)
    for name, row in queues.items():
        if not isinstance(row, dict) or "last_success_unix_seconds" not in row:
            raise ValueError("invalid queue data")
        state, last = row.get("state"), row["last_success_unix_seconds"]
        if type(row.get("cycle_errors")) is not int or row["cycle_errors"] != 0 or row.get("truncated") is not False:
            raise ValueError("unhealthy worker cycle")
        # Starting and disabled queues can mask outstanding work in their state label.
        if (row.get("oldest_pending_age_seconds", False) is not None
                or row.get("oldest_uncertain_age_seconds", False) is not None):
            raise ValueError("unexpected GitCrab queue age before seeding")
        for key in QUEUE_COUNTS:
            count = row.get(key)
            if type(count) is not int or count < 0:
                raise ValueError("invalid GitCrab queue count")
            workload[key] += count
        if state == "starting" and last is None:
            continue
        if state == "disabled" and name == "registry_cleanup" and last is None:
            ages[name] = None
        elif state == "idle" and type(last) is int:
            ages[name] = sample - last
        else:
            raise ValueError("unhealthy GitCrab worker")
    workload.update(active_transfers=data.get("active_transfers"), transfer_limit=data.get("transfer_limit"))
    _verify_workload(workload)
    summary = dict(sample_age=int(time.time()) - sample, lease_age=sample - lease, heartbeats=ages, workload=workload)
    if ages.keys() != queues.keys():
        # A starting queue permits another poll only after checking the rest of this snapshot.
        _verify_ages(summary)
        return None
    return summary


def workers(base, origin, admin):
    if not admin or origin not in lab.READINESS:
        raise ValueError("missing worker authority")
    with lab.readiness_timer("worker", 15) as deadline:
        return poll_workers(base, origin, admin, deadline)


def poll_workers(base, origin, admin, end):
    while (remaining := end - time.monotonic()) > 0:
        data = lab.fetch_status(base, origin, admin=admin, timeout=min(5, remaining))
        if not isinstance(data, dict):
            raise ValueError("invalid worker response")
        summary = sidekiq(data) if origin == "ce" else heartbeats(data)
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        if summary is not None:
            verify_workers(summary, origin)
            return summary
        time.sleep(min(1, remaining))
    raise TimeoutError("worker readiness expired")


def capture(origin, sql, services, port, base):
    deadline = time.monotonic() + 5
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        banner = b""
        while b"\n" not in banner and len(banner) < 255:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("SSH identification")
            conn.settimeout(remaining)
            part = conn.recv(255 - len(banner))
            if not part:
                break
            banner += part
        if not re.match(rb"SSH-2\.0-[ -~]+\r?\n", banner[:255]):
            raise ValueError("missing SSH identification")
    item = dict(origin=origin, postgres=json.loads(sql), services=services, ssh=True,
                readiness=lab.check_application(base, origin))
    verify(item, origin)
    return item


def omnibus(ce):
    result = ce.cmd("gitlab-ctl", "status", timeout=30)
    services = {}
    for line in result.decode().splitlines():
        status = re.match(r"^(run|down): ([a-z0-9_-]+):", line)
        if not status or status[2] in services:
            raise ValueError("unknown or duplicate Omnibus status")
        services[status[2]] = status[1] == "run"
    sql = ce.pg(CE_QUERY)
    return capture("ce", sql, services, ce.ssh, ce.url)


def query(env, statement):
    return subprocess.run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", env["DATABASE_URL"], "-c", statement],
                         env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True).stdout


def separate(env, ce_run, ce, *, expected=None):
    other = cluster_id(ce_run["runtime"]["postgres"]["cluster_sha256"])
    if cluster_id(ce.pg("SELECT " + CLUSTER)) != other:
        raise ValueError("CE PostgreSQL cluster changed")
    current = cluster_id(query(env, "SELECT " + CLUSTER).decode("ascii").strip())
    if expected is not None and current != expected:
        raise ValueError("native PostgreSQL cluster changed")
    if current == other:
        raise ValueError("shared PostgreSQL cluster")
    return current


def repository_host_key(repos, created, env, port, startup):
    """Match the native repository's public host key to its original SSH listener."""
    directory = repos.lstat()
    if not stat.S_ISDIR(directory.st_mode) or not os.path.samestat(directory, created):
        raise ValueError("native repository directory changed")
    key = repos / ".forge-ssh-host-key"
    info = key.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("unowned or shared native host key")
    public = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", key], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=5, check=True).stdout.split()
    if len(public) < 2 or public[0] != b"ssh-ed25519":
        raise ValueError("missing native Ed25519 host key")
    digest = hashlib.sha256(base64.b64decode(public[1], validate=True)).digest()
    fingerprint = base64.b64encode(digest).decode("ascii").rstrip("=")
    expected = f"SSH listening on 127.0.0.1:{port} (SHA256:{fingerprint})"
    if [line for line in startup.splitlines() if line.startswith("SSH listening on ")] != [expected]:
        raise ValueError("native repository and SSH listener disagree")
    return digest.hex()


def native(env, port, base, *, expected=None):
    item = capture("rust", query(env, NATIVE_QUERY), {}, port, base)
    if expected is not None and item["postgres"]["cluster_sha256"] != expected:
        raise ValueError("native PostgreSQL cluster changed")
    if ("SWAP_LAB_JOURNAL" in os.environ and
            str(item["postgres"]["server_version_num"]) != os.environ.get("SWAP_POSTGRES_VERSION_NUM")):
        raise ValueError("native PostgreSQL version differs from preflight")
    # The supervisor computes this from the immutable candidate before allocation.
    # Standalone bench.py has no supervised source pin, but still saves the digest.
    if "SWAP_LAB_JOURNAL" in os.environ and item["postgres"]["sqlx_sha256"] != os.environ.get("SWAP_SQLX_SHA256"):
        raise ValueError("native SQLx history differs from the selected revision")
    return item
