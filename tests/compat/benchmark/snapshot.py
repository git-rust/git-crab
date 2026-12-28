#!/usr/bin/env python3
"""Exercise offline PostgreSQL and bare Git checkpoints on owned synthetic data."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import tempfile
import time

# Only these two stores exist in the synthetic profile. This is not a product inventory.
STORES = {"postgresql": "captured", "git_bare": "captured",
          **dict.fromkeys(("gitaly", "object_pools", "lfs", "uploads", "packages", "ci_artifacts",
                          "ci_traces", "secure_files", "redis", "registry_metadata", "registry_blobs",
                          "wiki", "snippets", "pages"), "disabled")}
LAYERS = ("database.dump", "repository.bundle")
REFS = {"refs/heads/main", "refs/heads/topic", "refs/tags/v1"}


class CheckpointError(Exception):
    pass


def require(condition, label):
    if not condition:
        raise CheckpointError(label)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def layer(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and info.st_mode & 0o377 == 0 and info.st_size > 0, "unsafe layer")
    with path.open("rb") as stream:
        return dict(bytes=info.st_size, sha256=hashlib.file_digest(stream, "sha256").hexdigest())


def invoke(env, *command, data=b"", success=True):
    result = subprocess.run(command, env=env, input=data, capture_output=True, timeout=60, cwd=env["HOME"])
    if success:
        require(result.returncode == 0, command[0]+" failed")
        return result.stdout
    return result


def sql(env, query, *, writer=False, success=True):
    return invoke(env, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate",
                  "-U", "app_writer" if writer else "lab_admin", "-c", query, success=success)


def git(env, *args, **kwargs):
    return invoke(env, "git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                  "-c", "core.hooksPath=/dev/null", "--git-dir=repo.git", *args, **kwargs)


@contextmanager
def cluster(directory):
    """Own a new foreground postmaster on a short private Unix socket."""
    home = directory.resolve()
    data, sock = home / "pg", home / "s"
    require(os.geteuid() and len(os.fsencode(sock)) < 87, "need non-root and shorter scratch path")
    sock.mkdir(mode=0o700)
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(home), LC_ALL="C", TZ="UTC",
               PGHOST=str(sock), PGUSER="lab_admin", PGDATABASE="postgres", PGCONNECT_TIMEOUT="2",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
               GIT_AUTHOR_EMAIL="fixture@example.org", GIT_COMMITTER_EMAIL="fixture@example.org",
               GIT_AUTHOR_DATE="2001-02-03T04:05:06Z", GIT_COMMITTER_DATE="2001-02-03T04:05:06Z")
    share = ["-L", os.environ["PGSHAREDIR"]] if os.getenv("PGSHAREDIR") else []
    invoke(env, "initdb", "-D", data, "-U", "lab_admin", "-A", "trust", "-E", "UTF8", "--no-locale", *share)
    with (home / "startup.log").open("xb") as log:
        proc = subprocess.Popen(["postgres", "-D", data, "-k", sock, "-c", "listen_addresses=",
                                 "-c", "unix_socket_permissions=0700", "-c", "shared_buffers=16MB",
                                 "-c", "max_connections=12", "-c", "autovacuum=off", "-c", "jit=off"],
                                cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            for _ in range(200):
                require(proc.poll() is None, "postmaster exited")
                if (sock / ".s.PGSQL.5432").is_socket():
                    ready = sql(env, "SHOW data_directory", success=False)
                    if ready.returncode == 0:
                        require(ready.stdout.strip() == os.fsencode(data)
                                and int((data / "postmaster.pid").read_text().splitlines()[0]) == proc.pid
                                and sql(env, "SHOW listen_addresses").strip() == b"", "unexpected database")
                        break
                time.sleep(.05)
            else:
                raise CheckpointError("database timeout")
            git(env, "init", "--bare", "--initial-branch=main", "--template=")
            yield env
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.send_signal(signal.SIGQUIT)
                    proc.wait(timeout=10)
                    raise CheckpointError("database teardown exceeded deadline")
            require(proc.returncode == 0 and not (data / "postmaster.pid").exists()
                    and not (sock / ".s.PGSQL.5432").exists(), "database teardown incomplete")


def seed(env, marker):
    blob = git(env, "hash-object", "-w", "--stdin", data=marker.encode()).strip()
    binary = git(env, "hash-object", "-w", "--stdin", data=bytes(range(256))*16).strip()
    tree = git(env, "mktree", data=b"100644 blob "+blob+b"\tmarker\n100644 blob "+binary+b"\tasset.bin\n").strip()
    first = git(env, "commit-tree", tree, "-m", "seed").strip()
    head = git(env, "commit-tree", tree, "-p", first, "-m", "checkpoint").strip().decode()
    git(env, "update-ref", "refs/heads/main", head)
    git(env, "update-ref", "refs/tags/v1", first)
    git(env, "update-ref", "refs/heads/topic", first)
    git(env, "update-ref", "refs/heads/gone", first)
    git(env, "update-ref", "-d", "refs/heads/gone")
    # Both values come from the synthetic generator and Git, never caller SQL.
    require(re.fullmatch("[a-f0-9]{32}", marker) and re.fullmatch("[a-f0-9]{40,64}", head), "bad seed")
    sql(env, f"""
        CREATE ROLE app_writer LOGIN;
        CREATE TABLE accounts(id int PRIMARY KEY);
        CREATE TABLE projects(id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, marker text, head text);
        CREATE TABLE issues(id int PRIMARY KEY, author_id int REFERENCES accounts, project_id int REFERENCES projects);
        CREATE TABLE outbox(id int PRIMARY KEY, operation text, pending boolean);
        INSERT INTO accounts VALUES (10);
        INSERT INTO projects(marker, head) VALUES ('before', '{head}'), ('gone', NULL);
        INSERT INTO issues VALUES (11,10,1);
        DELETE FROM projects WHERE id=2;
        INSERT INTO outbox VALUES (12,'deleted:2',true);
        GRANT SELECT,UPDATE,INSERT ON projects TO app_writer;
        GRANT USAGE ON SEQUENCE projects_id_seq TO app_writer;
        GRANT INSERT ON outbox TO app_writer;
    """)
    sql(env, f"UPDATE projects SET marker='{marker}' WHERE id=1; "
             "INSERT INTO outbox VALUES (13,'checkpoint:1',false)", writer=True)


def fence(env):
    git(env, "config", "receive.hideRefs", "refs/")
    sql(env, "ALTER DATABASE postgres SET default_transaction_read_only TO on")
    denied = sql(env, "UPDATE projects SET marker='forbidden'", writer=True, success=False)
    require(denied.returncode and b"25006" in denied.stderr, "database fence failed")
    # Disable the only ordinary writer before the export and check a fresh connection.
    sql(env, "SET TRANSACTION READ WRITE; ALTER ROLE app_writer NOLOGIN")
    disconnected = sql(env, "SELECT 1", writer=True, success=False)
    require(disconnected.returncode and b"not permitted to log in" in disconnected.stderr, "writer still active")
    rejected = git(env, "push", "--porcelain", "./repo.git", "HEAD:refs/heads/forbidden", success=False)
    require(rejected.returncode and b"hidden ref" in rejected.stdout + rejected.stderr, "Git fence failed")
    require(sql(env, """SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                         AND backend_type='client backend' AND pid<>pg_backend_pid()""").strip() == b"0",
            "unexpected sessions")
    return dict(sqlstate="25006", writer_login=False, receive_pack="denied_hidden_ref", other_connections=0,
                wal=sql(env, "SELECT pg_current_wal_lsn()").decode().strip())


def system_id(env):
    return digest(sql(env, "SELECT system_identifier FROM pg_control_system()"))


def witness(env, marker):
    rows = json.loads(sql(env, """
        SELECT jsonb_build_object(
            'projects',(SELECT count(*) FROM projects),
            'accounts',(SELECT count(*) FROM accounts),
            'issues',(SELECT count(*) FROM issues),
            'pending',(SELECT count(*) FROM outbox WHERE pending),
            'relation',(SELECT jsonb_build_array(p.marker,p.head,p.id,i.id,a.id)
                        FROM projects p JOIN issues i ON i.project_id=p.id JOIN accounts a ON a.id=i.author_id),
            'deleted',(SELECT operation FROM outbox WHERE id=12 AND pending),
            'last_operation',(SELECT operation FROM outbox WHERE id=13 AND NOT pending),
            'sequence',(SELECT last_value FROM projects_id_seq),
            'owner',(SELECT tableowner FROM pg_tables WHERE schemaname='public' AND tablename='projects'),
            'version',current_setting('server_version_num'))"""))
    head = git(env, "rev-parse", "HEAD").decode().strip()
    require(rows["relation"] == [marker, head, 1, 11, 10] and rows["sequence"] == 2
            and rows["deleted"] == "deleted:2" and rows["last_operation"] == "checkpoint:1"
            and rows["owner"] == "lab_admin"
            and all(rows[name] == 1 for name in ("projects", "accounts", "issues", "pending")),
            "SQL graph mismatch")
    git(env, "fsck", "--full", "--strict")
    refs = git(env, "show-ref")
    require({row.split()[1] for row in refs.decode().splitlines()} == REFS
            and git(env, "symbolic-ref", "HEAD").strip() == b"refs/heads/main"
            and not git(env, "remote").strip()
            and not (Path(env["HOME"]) / "repo.git/objects/info/alternates").exists(), "unexpected Git refs or fallback")
    require(git(env, "show", "HEAD:marker") == marker.encode(), "Git marker mismatch")
    asset = git(env, "show", "HEAD:asset.bin")
    require(asset == bytes(range(256))*16, "binary mismatch")
    objects = git(env, "cat-file", "--batch-all-objects", "--batch-check")
    return dict(sql=rows, asset_sha256=digest(asset), refs_sha256=digest(refs), refs=len(REFS),
                objects_sha256=digest(objects), objects=len(objects.splitlines()))


class Checkpoint:
    """A trusted in-memory receipt is required. No arbitrary import path or archive."""
    def __init__(self, parent, side):
        require(side in ("reference", "candidate"), "unknown origin")
        require(parent.stat().st_uid == os.getuid() and parent.stat().st_mode & 0o077 == 0,
                "private scratch required")
        self.home = parent.resolve() / side
        self.home.mkdir(mode=0o700)
        self.source = self.home / "source"
        self.archive = self.home / "backup"
        self.marker = secrets.token_hex(16)
        self.side = side
        self.receipt = None

    def freeze(self):
        self.source.mkdir(mode=0o700)
        self.archive.mkdir(mode=0o700)
        with cluster(self.source) as env:
            seed(env, self.marker)
            start = time.monotonic_ns()
            proof = fence(env)
            before = witness(env, self.marker)
            frozen = time.monotonic_ns()
            invoke(env, "pg_dump", "--format=custom", "--no-owner", "-f", self.archive / LAYERS[0])
            git(env, "bundle", "create", self.archive / LAYERS[1], "--branches", "--tags")
            require(before == witness(env, self.marker), "source changed during capture")
            for name in LAYERS:
                (self.archive / name).chmod(0o400)
            layers = {name: layer(self.archive / name) for name in LAYERS}
            record = dict(version=1, profile="synthetic-pg-bare-git", origin=self.side, marker=self.marker,
                          system=system_id(env), stores=STORES, fence=proof, witness=before, layers=layers,
                          freeze_ns=frozen-start, copy_ns=time.monotonic_ns()-frozen)
        # Park the stopped source before committing the receipt. Receivers cannot open the original paths.
        self.source.rename(self.home / "parked")
        manifest = self.archive / "manifest.json"
        with manifest.open("xb") as stream:
            stream.write(json.dumps(record, sort_keys=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
        manifest.chmod(0o400)
        self.receipt = layer(manifest)["sha256"]
        return self.receipt

    def verify(self, receipt):
        require(self.receipt and receipt == self.receipt, "wrong or incomplete checkpoint")
        require(not self.source.exists() and not self.archive.is_symlink() and not self.home.is_symlink()
                and {p.name for p in self.archive.iterdir()} == {*LAYERS, "manifest.json"}, "unexpected storage")
        manifest = self.archive / "manifest.json"
        require(layer(manifest)["sha256"] == receipt, "manifest changed")
        record = json.loads(manifest.read_bytes())
        require(type(record["version"]) is int and record["version"] == 1
                and record["profile"] == "synthetic-pg-bare-git"
                and record["origin"] == self.side and record["marker"] == self.marker
                and record["stores"] == STORES, "origin or store mismatch")
        require(record["layers"] == {name: layer(self.archive / name) for name in LAYERS}, "layer changed")
        return record

    def restore(self, receipt):
        record = self.verify(receipt)
        start = time.monotonic_ns()
        with tempfile.TemporaryDirectory(dir=self.home, prefix="copy-") as directory:
            with cluster(Path(directory)) as env:
                receiver = system_id(env)
                require(receiver != record["system"], "source database fallback")
                # pg_dump includes ACLs but omits cluster roles. Supply just the synthetic role.
                sql(env, "CREATE ROLE app_writer LOGIN")
                invoke(env, "pg_restore", "--single-transaction", "--exit-on-error", "--no-owner",
                       "-d", "postgres", self.archive / LAYERS[0])
                bundle = self.archive / LAYERS[1]
                git(env, "bundle", "verify", bundle)
                refs = git(env, "bundle", "unbundle", bundle).decode().splitlines()
                require({line.split()[1] for line in refs} == REFS, "bundle refs mismatch")
                for line in refs:
                    oid, ref = line.split()
                    git(env, "update-ref", ref, oid)
                require(witness(env, self.marker) == record["witness"], "restore mismatch")
                require(sql(env, "SELECT marker FROM projects WHERE id=1", writer=True).strip()
                        == self.marker.encode(), "application read failed")
                restored = time.monotonic_ns()
                require(sql(env, "INSERT INTO projects(marker) VALUES ('receiver') RETURNING id",
                            writer=True).strip() == b"3",
                        "sequence collision")
                git(env, "update-ref", "refs/heads/receiver", "HEAD")
                require(git(env, "rev-parse", "refs/heads/receiver") == git(env, "rev-parse", "HEAD"),
                        "receiver write failed")
        self.verify(receipt)
        return dict(receiver=receiver, restore_ns=restored-start, next_project=3, receiver_ref=True)


def exercise():
    with tempfile.TemporaryDirectory(prefix="d01-") as scratch:
        pair = [Checkpoint(Path(scratch), side) for side in ("reference", "candidate")]
        receipts = [item.freeze() for item in pair]
        reports = {}
        for checkpoint, receipt in zip(pair, receipts, strict=True):
            reports[checkpoint.side] = dict(receipt=receipt, snapshot=checkpoint.verify(receipt),
                                            restored=checkpoint.restore(receipt))
        require(len({item.marker for item in pair}) == 2 and
                len({row["snapshot"]["system"] for row in reports.values()}
                    | {row["restored"]["receiver"] for row in reports.values()}) == 4, "overlapping origins")
        return reports


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--synthetic", action="store_true", required=True)
    cli.parse_args()
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    print(json.dumps(exercise(), indent=2, sort_keys=True))
