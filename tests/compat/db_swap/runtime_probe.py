"""Measure runtime settings on the two fresh DB Swap origins before seeding."""
import json
import os
import re
import socket
import subprocess
import time

import lab

SERVICES = {"gitaly", "gitlab-workhorse", "nginx", "postgresql", "puma", "redis", "sidekiq"}
DATABASES = {"ce": lab.DB, "rust": "postgres"}
QUERY = """
SELECT json_build_object(
    'database', current_database(),
    'server_version_num', current_setting('server_version_num')::integer,
    'encoding', current_setting('server_encoding'),
    'collate', datcollate, 'ctype', datctype, 'timezone', current_setting('TimeZone'),
    'projects', to_regclass('public.projects') IS NOT NULL,
    'extensions', (SELECT coalesce(json_object_agg(extname, extversion ORDER BY extname), '{}'::json)
                   FROM pg_catalog.pg_extension),
    'migrations', history.entries, 'latest', history.latest, 'successful', history.successful%s)
FROM pg_catalog.pg_database CROSS JOIN (
    SELECT count(*) AS entries, max(version)::text AS latest, %s AS successful%s FROM public.%s
) AS history WHERE datname=current_database()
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


def verify(item, origin):
    pg = item["postgres"]
    services = item["services"]
    expected = SERVICES if origin == "ce" else set()
    if (item["origin"] != origin or item["ssh"] is not True or not isinstance(services, dict)
            or (not expected and services) or not all(services.get(k) is True for k in expected)
            or not all(type(v) is bool for v in services.values())):
        raise ValueError("origin services unavailable")
    if (pg["database"] != DATABASES[origin] or pg["projects"] is not True or pg["successful"] is not True
            or not all(type(pg[k]) is int and pg[k] > 0 for k in ("migrations", "server_version_num"))
            or not all(isinstance(pg[k], str) and pg[k] for k in ("collate", "ctype", "timezone", "encoding"))
            or not isinstance(pg["latest"], str) or not re.fullmatch("[0-9]+", pg["latest"])
            or not isinstance(pg["extensions"], dict)
            or not all(name and isinstance(v, str) and v for name, v in pg["extensions"].items())):
        raise ValueError("invalid origin database")
    if origin == "rust" and not re.fullmatch("[0-9a-f]{64}", pg.get("sqlx_sha256", "")):
        raise ValueError("invalid SQLx fingerprint")
    if origin == "ce" and "sqlx_sha256" in pg:
        raise ValueError("unexpected SQLx fingerprint")


def capture(origin, sql, services, port):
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
    item = dict(origin=origin, postgres=json.loads(sql), services=services, ssh=True)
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
    return capture("ce", sql, services, ce.ssh)


def native(env, port):
    sql = subprocess.run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", env["DATABASE_URL"], "-c", NATIVE_QUERY],
                         env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)
    item = capture("rust", sql.stdout, {}, port)
    # The supervisor computes this from the immutable candidate before allocation.
    # Standalone bench.py has no supervised source pin, but still saves the digest.
    if "SWAP_LAB_JOURNAL" in os.environ and item["postgres"]["sqlx_sha256"] != os.environ.get("SWAP_SQLX_SHA256"):
        raise ValueError("native SQLx history differs from the selected revision")
    return item
