"""F04 diagnostic using two fresh copies of the same GitCrab and PostgreSQL 17."""
import argparse
from contextlib import chdir, contextmanager
import hashlib
import json
from pathlib import Path
import signal
import sys
import tempfile

import fixtures
import admin_local as local


def identity(path):
    stat = path.stat()
    return f"{stat.st_dev}:{stat.st_ino}"


@contextmanager
def installation(binary):
    with tempfile.TemporaryDirectory(prefix="f04-") as raw, chdir(raw):
        root = Path.cwd()
        env = local.environment(root)
        with local.rest_local.smoke.cluster(root, env) as dsn:
            local.verify_database(root, env)
            env["DATABASE_URL"] = dsn
            admin = local.create(env, binary, "operator")
            local.snapshot.invoke(env, str(binary), "grant-instance-admin", "operator")
            uid = int(local.pg(env, "SELECT api_id FROM accounts WHERE instance_admin AND username='operator'"))
            fixtures.require(local.pg(env, "SELECT count(*) FROM projects") == b"0", "nonempty lab")
            with local.rest_local.smoke.application(root, env, binary=binary, with_process=True) as (base, child):
                proc = Path(f"/proc/{child.pid}")
                socket, = (p for p in (root/"socket").iterdir() if p.is_socket())
                listener = identity(socket)

                def verify():
                    fixtures.require(child.poll() is None and (proc/"exe").samefile(binary)
                                     and (proc/"cwd").samefile(root) and identity(socket) == listener,
                                     "lost fixture process")
                    return fixtures.Lease(base, uid, identity(root), identity(root/"pg"), identity(root/"repos"))

                origin = fixtures.Origin(verify(), verify, admin)
                try:
                    yield origin
                finally:
                    fixtures.require(verify() == origin.lease, "lease changed")
                    counts = local.pg(env, "SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs)")
                    fixtures.require(counts == b"0|0", "unexpected CI activity")


def run(args):
    fixtures.plan(args.seed, args.profile, args.shard)
    binary = args.binary.resolve(strict=True)
    with binary.open("rb") as stream:
        fixtures.require(hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256,
                         "binary mismatch")
    with installation(binary) as left, installation(binary) as right:
        result = fixtures.provision(left, right, seed=args.seed, profile=args.profile, shard=args.shard)
    graph = result["graph"]
    return dict(paired=False, behavioral_passes=0, engine="gitcrab", instances=2,
                binary_sha256=args.binary_sha256, profile=args.profile, seed=args.seed, shard=args.shard,
                counts=graph["counts"], different_ids=result["different_ids"],
                commits=graph["git"]["commits"], branches=graph["git"]["branches"],
                plan_sha256=result["plan_sha256"], observed_sha256=result["observed_sha256"],
                repository_sha256=result["repository_sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--binary-sha256", required=True)
    parser.add_argument("--profile", choices=tuple(fixtures.PROFILES), default="small")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--shard", type=int, default=0)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, local.interrupt)
    try:
        print(json.dumps(run(args), sort_keys=True))
    except fixtures.FixtureError as error:
        print(f"GitCrab-only fixture blocked ({error})", file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt) as error:
        print(f"GitCrab-only lab blocked ({type(error).__name__})", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
