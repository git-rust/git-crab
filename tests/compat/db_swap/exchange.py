"""Direct exchange. No conversion, no second writer, no live database parameters."""
import contextlib
import json
import re
import socketserver
import subprocess
import threading
import time

from lab import DB, PG, REPOS, SOCKET, docker, readiness_timer


# An inherited Unix socket would require a host volume. Instead, bridge each
# local connection through docker exec. No PostgreSQL TCP listener or password.
RELAY = """
require 'socket'
s=UNIXSocket.new('/var/opt/gitlab/postgresql/.s.PGSQL.5432')
STDOUT.sync=true
Thread.new { IO.copy_stream(STDIN,s); s.close_write rescue nil }
IO.copy_stream(s,STDOUT)
"""


@contextlib.contextmanager
def bridge(lab, root):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            lab.check_lease()
            with subprocess.Popen(["docker", "exec", "-i", "-u", "gitlab-psql", lab.cid,
                                   PG+"ruby", "-rsocket", "-e", RELAY],
                                  stdin=self.request, stdout=self.request,
                                  stderr=subprocess.DEVNULL) as child:
                try:
                    child.wait(timeout=240)
                except subprocess.TimeoutExpired:
                    child.kill()

    socket_dir = root / "bridge"
    socket_dir.mkdir(mode=0o700)
    path = socket_dir / ".s.PGSQL.5432"
    with socketserver.ThreadingUnixStreamServer(str(path), Handler) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"postgresql://gitlab-psql@localhost/swap_b?host={socket_dir}&sslmode=disable"
        finally:
            server.shutdown()
            thread.join()


def step(lab, action, *services):
    for service in services:
        lab.cmd("gitlab-ctl", action, service, timeout=160)


def fence(lab):
    lab.verify()
    step(lab, "stop", "nginx", "gitlab-workhorse", "sidekiq", "puma", "gitlab-kas", "gitaly", "sshd")
    connections = lab.pg("SELECT count(*) FROM pg_stat_activity WHERE "
                         "datname=current_database() AND backend_type='client backend' "
                         "AND pid<>pg_backend_pid()")
    if connections != "0":
        raise RuntimeError("active database writers")
    # Keep CE's original database and Git directory intact for the rest of the run.
    lab.pg("CREATE DATABASE swap_b WITH TEMPLATE gitlabhq_production", "postgres")


WITNESS = """
SELECT json_build_object(
 'postgres',current_setting('server_version_num'),
 'project_id_type', (SELECT format_type(atttypid, atttypmod) FROM pg_attribute
    WHERE attrelid='public.projects'::regclass AND attname='id'),
 'sqlx_table_before',to_regclass('public._sqlx_migrations') IS NOT NULL,
 'projects',(SELECT count(*) FROM public.projects),
 'issues',(SELECT count(*) FROM public.issues),
 'merge_requests',(SELECT count(*) FROM public.merge_requests),
 'tables',(SELECT count(*) FROM pg_tables WHERE schemaname='public'))
"""


RUST_WITNESS = WITNESS.replace("public.merge_requests", "public.reviews")


# Compare every regular file in both cold trees. No file names, digests,
# object contents or repository data leave the disposable fixture.
MANIFEST = """
set -eo pipefail
export LC_ALL=C
cd "$1"
find . -type f -print0 | sort -z | xargs -0 -r sha256sum | sha256sum
find . -type f -name HEAD | wc -l
"""


def check_storage(lab, path):
    local = subprocess.check_output(["bash", "-c", MANIFEST, "swap", path], timeout=120)
    remote = lab.cmd("bash", "-c", MANIFEST, "swap", REPOS)
    if local != remote:
        raise RuntimeError("cold Git storage copy mismatch")
    heads = int(local.splitlines()[-1])
    if not heads:
        raise RuntimeError("fixture contains no Git repository")
    return {"git_contents_equal": True, "git_head_files": heads}


def copy_ce(lab, dest):
    lab.verify()
    docker("cp", lab.cid+":"+REPOS, str(dest))
    witness = json.loads(lab.pg(WITNESS, "swap_b"))
    if witness != json.loads(lab.pg(WITNESS)):
        raise RuntimeError("CE copy mismatch")
    witness.update(check_storage(lab, dest))
    return witness


def copy_rust(lab, root, dsn, env):
    lab.verify()
    witness = json.loads(subprocess.check_output(
        ["psql", "-XAtq", dsn, "-c", RUST_WITNESS], env=env, stderr=subprocess.PIPE, timeout=30))
    dump = subprocess.check_output(["pg_dump", "--no-owner", "--no-acl", dsn], env=env,
                                   stderr=subprocess.PIPE, timeout=150)
    lab.pg("ALTER DATABASE gitlabhq_production RENAME TO swap_ce_source", "postgres")
    lab.pg("CREATE DATABASE gitlabhq_production OWNER gitlab TEMPLATE template0", "postgres")
    lab.cmd(PG+"psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-h", SOCKET, "-d", DB,
            user="gitlab-psql", stdin=b"SET ROLE gitlab;\n"+dump)
    copied = json.loads(lab.pg(RUST_WITNESS))
    if any(witness[k] != copied[k] for k in witness if k != "postgres"):
        raise RuntimeError("Rust copy mismatch")
    lab.cmd("mv", REPOS, REPOS+".ce-source")
    lab.check_lease()
    docker("cp", str(root/"repos"), lab.cid+":"+REPOS)
    lab.cmd("chown", "-R", "git:git", REPOS)
    copied.update(check_storage(lab, root/"repos"))
    copied["source_postgres"] = witness["postgres"]
    return copied


def signatures(log):
    """Emit exception classes, SQLSTATE and identifier-only diagnostics, never SQL or values."""
    patterns = [
        r'(?:ActiveRecord|PG|ActiveModel|ActiveSupport|ActionController|Rack|Redis)::[A-Za-z0-9_]+(?:::[A-Za-z0-9_]+)*',
        r'(?:while executing migration \d+: )?(?:error returned from database: )?(?:(?<!of )relation|column|type|schema|table|constraint|index) "[a-zA-Z0-9_.]+" (?:already exists|does not exist)',
        r'column [a-zA-Z0-9_.]+ does not exist',
        r'incompatible schema: projects.id is bigint, GitCrab requires UUID',
        r"unknown attribute '[a-z_0-9]+' for SwapIssue",
        r'(?:SQLSTATE[ =:]*)[A-Z0-9]{5}\b',
        r'(?:serde_json|JSON::ParserError|SerializationFailure|SerializationError|DecodeError|ColumnDecode|deserialization error|error decoding column|invalid input syntax for type [a-z]+)',
    ]
    text = log.decode(errors="replace") if isinstance(log, bytes) else log
    text = text.replace('\\"', '"')
    hits = {hit for p in patterns for hit in re.findall(p, text)}
    hits = {hit for hit in hits if not any(other != hit and other.endswith(hit) for other in hits)}

    # Add these after suffix deduplication so a separate missing-table error
    # survives alongside a missing column of the same table.
    identifier = r'"[a-zA-Z_][a-zA-Z0-9_]{0,62}"'
    for pattern in (
        rf'column {identifier} of relation {identifier} does not exist',
        rf'null value in column {identifier} of relation {identifier} violates not-null constraint',
        rf'duplicate key value violates unique constraint {identifier}',
    ):
        hits.update(re.findall(pattern, text))
    return sorted(hits)


LOGS = ("/var/log/gitlab/gitlab-rails/*.log /var/log/gitlab/puma/current "
        "/var/log/gitlab/postgresql/current")


def log_offsets(lab):
    output = lab.cmd("sh", "-c", "for f in "+LOGS+'; do test -f "$f" && stat -c "%n %s" "$f"; done')
    return {path: int(size) for path, size in (row.split() for row in output.decode().splitlines())}


def rails_tail(lab, offsets):
    logs = []
    for path, size in log_offsets(lab).items():
        offset = offsets.get(path, 0)
        if size != offset:
            start = offset+1 if offset < size else 1
            logs.append(lab.cmd("tail", "-c", "+"+str(start), path))
    return b"\n".join(logs)


# Run two direct ActiveRecord model probes even if the full Rails application
# cannot boot. A successful write is rolled back. This is diagnostic only.
PROBES = """
require 'active_record'
require 'json'
ActiveRecord::Base.establish_connection(adapter:'postgresql', host:'/var/opt/gitlab/postgresql',
 database:'gitlabhq_production', username:'gitlab-psql')
class SwapProject < ActiveRecord::Base
 self.table_name='projects'
end
class SwapIssue < ActiveRecord::Base
 self.table_name='issues'
end
def read_probe
 SwapProject.transaction do
  SwapProject.where(path: 'sample').first!
  raise ActiveRecord::Rollback
 end
end
def write_probe
 issue = SwapIssue.find_sole_by(title: 'Verify guide')
 original = issue.attributes.slice('title', 'author_id', 'project_id', 'iid')
 changed = false
 SwapIssue.transaction do
  # Exercise the CE author attribute without inventing a foreign key or
  # allocating an issue ID. PostgreSQL sequences do not roll back.
  issue.update!(title: 'DB swap probe', author_id: original['author_id'])
  changed = issue.reload.title == 'DB swap probe'
  raise ActiveRecord::Rollback
 end
 restored = issue.reload.attributes.slice(*original.keys) == original
 raise 'issue update or rollback failed' unless changed && restored
end
[[:read, -> {read_probe}], [:write, -> {write_probe}]].each do |op, f|
 begin
  f.call
  puts "PROBE #{op} completed"
 rescue => e
  p=e.cause
  code=p.respond_to?(:result) && p.result ? p.result.error_field(PG::Result::PG_DIAG_SQLSTATE) : nil
  puts "PROBE #{op} #{e.class.name} #{p.class.name} SQLSTATE #{code} #{e.message.lines.first}"
 end
end
"""


def active_record(lab):
    output = lab.cmd("bash", "-ec",
                     "cd /opt/gitlab/embedded/service/gitlab-rails; /opt/gitlab/embedded/bin/ruby -",
                     user="gitlab-psql", stdin=PROBES.encode(), timeout=100)
    results = {}
    for line in output.decode().splitlines():
        if line.startswith("PROBE "):
            name = line.removeprefix("PROBE ").partition(" ")[0]
            if name not in {"read", "write"} or name in results:
                raise RuntimeError("Unexpected or duplicate ActiveRecord diagnostic")
            results[name] = signatures(line) or (
                ["transaction completed"] if line == f"PROBE {name} completed" else ["probe error"])
    if set(results) != {"read", "write"}:
        raise RuntimeError("ActiveRecord diagnostics incomplete")
    return results


def restart_ce(lab, request):
    lab.verify()
    # Discard the private instance's cache only. Its data is now stale.
    lab.cmd("gitlab-redis-cli", "FLUSHALL")
    step(lab, "start", "gitaly", "sshd", "puma", "gitlab-workhorse", "nginx")
    deadline = time.monotonic()+120
    code = 0
    while (remaining := deadline - time.monotonic()) > 0:
        lab.check_lease()
        timeout = min(5, remaining)
        try:
            with readiness_timer("restart", timeout):
                code = request(lab.url, "", "GET", "/projects", timeout=timeout)[0]
            if code not in (0, 502, 503, 504):
                return code if time.monotonic() < deadline else 0
        except OSError:
            # The restarted web server may not be listening yet.
            code = 0
        if (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(3, remaining))
    return code
