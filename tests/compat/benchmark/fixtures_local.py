"""F04 diagnostic using two fresh copies of the same GitCrab and PostgreSQL 17."""
import argparse
from contextlib import chdir, contextmanager
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import signal
import sys
import tempfile

import fixtures
import fixtures_bot
import fixtures_expiry
import fixtures_group_share
import fixtures_overlap
import fixtures_service
import fixtures_share
import ledger
import admin_local as local

PHASES = ("before", "granted", "revoked")
PROBES = {"operator": "f04operator", "outsider": "f04outsider"}
PROJECTS = ("private", "personal")


@dataclass(frozen=True)
class LocalOrigin(fixtures.Origin):
    env: dict = field(repr=False)
    binary: Path = field(repr=False)

    def cli(self, command, name):
        fixtures.require(self.verify() == self.lease, "lease changed")
        return local.snapshot.invoke(self.env, str(self.binary), command, name).decode().strip()


def identity(path):
    stat = path.stat()
    return f"{stat.st_dev}:{stat.st_ino}"


@contextmanager
def cluster():
    with tempfile.TemporaryDirectory(prefix="f04-") as raw, chdir(raw):
        root = Path.cwd()
        env = local.environment(root)
        with local.rest_local.smoke.cluster(root, env) as dsn:
            local.verify_database(root, env)
            env["DATABASE_URL"] = dsn
            yield root, env


def operator(env, binary):
    admin = local.create(env, binary, "operator")
    local.snapshot.invoke(env, str(binary), "grant-instance-admin", "operator")
    fixtures.require(local.pg(env, "SELECT count(*) FROM projects") == b"0", "nonempty lab")
    return admin


@contextmanager
def application(root, env, binary, admin):
    local.verify_database(root, env)
    uid = int(local.pg(env, "SELECT api_id FROM accounts WHERE instance_admin AND username='operator'"))
    with local.rest_local.smoke.application(root, env, binary=binary, with_process=True) as (base, child):
        proc = Path(f"/proc/{child.pid}")
        socket, = (p for p in (root/"socket").iterdir() if p.is_socket())
        listener = identity(socket)

        def verify():
            fixtures.require(child.poll() is None and (proc/"exe").samefile(binary)
                             and (proc/"cwd").samefile(root) and identity(socket) == listener,
                             "lost fixture process")
            return fixtures.Lease(base, uid, identity(root), identity(root/"pg"), identity(root/"repos"))

        origin = LocalOrigin(verify(), verify, admin, env, binary)
        try:
            yield origin
        finally:
            fixtures.require(verify() == origin.lease, "lease changed")
            counts = local.pg(env, "SELECT (SELECT count(*) FROM ci_pipelines), (SELECT count(*) FROM ci_jobs)")
            fixtures.require(counts == b"0|0", "unexpected CI activity")


@contextmanager
def installation(binary):
    with cluster() as (root, env):
        with application(root, env, binary, operator(env, binary)) as origin:
            yield origin


def observe(tenant, phase, identities):
    rows = {}
    roles = {}
    for role, name in PROBES.items():
        user = tenant.request(name, "GET", "/user")
        uid = user.get("id")
        admin = user.get("is_admin", False)
        fixtures.require(fixtures.positive(uid) and user.get("username") == name
                         and uid not in tenant.ids["users"].values() and uid != tenant.origin.lease.admin_id,
                         "wrong probe identity")
        if phase == "before":
            identities[role] = uid
        fixtures.require(identities[role] == uid, "changed probe identity")
        fixtures.require(admin is (phase == "granted" and role == "operator"), "wrong instance grant")
        rows[role] = dict(is_admin=admin)
        roles[name] = dict.fromkeys(PROJECTS, 200 if admin else 404)
    fixtures.require(len(set(identities.values())) == len(PROBES), "shared probe identity")
    for alias in PROJECTS:
        tenant.check_members(alias, inherited=True)
    statuses = tenant.project_access(roles)
    return {role: dict(rows[role], member=False, **statuses[name]) for role, name in PROBES.items()}


def admin_cycle(pair, cycle):
    credentials = set().union(*(tenant.tokens.values() for tenant in pair))
    for tenant in pair:
        for name in PROBES.values():
            token = tenant.origin.cli("create-user", name)
            fixtures.require(token and token not in credentials, "shared probe credential")
            credentials.add(token)
            tenant.tokens[name] = token
        identities = {}
        phases = cycle[tenant.side] = {}
        phases["before"] = observe(tenant, "before", identities)
        try:
            tenant.origin.cli("grant-instance-admin", PROBES["operator"])
            phases["granted"] = observe(tenant, "granted", identities)
        finally:
            tenant.origin.cli("revoke-instance-admin", PROBES["operator"])
        phases["revoked"] = observe(tenant, "revoked", identities)


def cycle_differences(cycle):
    ledger.fields(cycle, fixtures.SIDES)
    differences = []
    for side in fixtures.SIDES:
        ledger.fields(cycle[side], PHASES)
        for phase in PHASES:
            roles = cycle[side][phase]
            ledger.fields(roles, PROBES)
            for role in PROBES:
                row = roles[role]
                ledger.fields(row, ("is_admin", "member", *PROJECTS))
                active = phase == "granted" and role == "operator"
                ledger.require(row["is_admin"] is active and row["member"] is False, "invalid grant evidence")
                expected = 200 if active else 404
                for alias in PROJECTS:
                    status = row[alias]
                    ledger.require(type(status) is int and 200 <= status <= 599, "invalid probe status")
                    if status != expected:
                        differences.append(dict(side=side, phase=phase, role=role, project=alias,
                                                status=status, expected=expected))
    return differences


def report(graph, access, binary_sha256, cycle=None, share=None, expiry=None, bot=None, group_share=None,
           service=None, overlap=None, *, branch=False, push=False, protected=False):
    differences = fixtures.access_differences(graph, access)
    record = dict(format_version=1, paired=False, behavioral_passes=0, engine="gitcrab", instances=2,
                  binary_sha256=binary_sha256, profile=graph["profile"], seed=graph["seed"], shard=graph["shard"],
                  plan_sha256=fixtures.checksum(graph), access=access)
    if cycle is not None:
        differences.extend(cycle_differences(cycle))
        record.update(format_version=2, cycle=cycle)
    if share is not None:
        ledger.require(cycle is None, "choose one access cycle")
        differences.extend(fixtures_share.differences(share))
        record.update(format_version=3, share_cycle=share)
    if expiry is not None:
        ledger.require(cycle is None and share is None, "choose one access cycle")
        differences.extend(fixtures_expiry.differences(expiry))
        record.update(format_version=4, expiry_cycle=expiry)
    if bot is not None:
        ledger.require(cycle is None and share is None and expiry is None, "choose one access cycle")
        differences.extend(fixtures_bot.differences(bot))
        record.update(format_version=5, bot_cycle=bot)
    if group_share is not None:
        ledger.require(all(value is None for value in (cycle, share, expiry, bot)), "choose one access cycle")
        differences.extend(fixtures_group_share.differences(group_share))
        record.update(format_version=6, group_share_cycle=group_share)
    if service is not None:
        ledger.require(all(item is None for item in (cycle, share, expiry, bot, group_share)), "choose one access cycle")
        differences.extend(fixtures_service.differences(service))
        record.update(format_version=7, service_cycle=service)
    ledger.require(sum((branch, push, protected)) <= 1, "choose one branch cycle")
    ledger.require(not (branch or push or protected) or overlap is not None, "missing branch cycle")
    if overlap is not None:
        ledger.require(all(item is None for item in (cycle, share, expiry, bot, group_share, service)),
                       "choose one access cycle")
        differences.extend(fixtures_overlap.differences(overlap, writes=branch, push=push, protected=protected))
        version = 10 if push else 9 if branch else 8
        record.update(format_version=11 if protected else version, overlap_cycle=overlap)
    return dict(record, differences=differences, outcome="difference" if differences else "local_match")


def success(graph, result):
    return dict(counts=graph["counts"], different_ids=result["different_ids"],
                commits=graph["git"]["commits"], branches=graph["git"]["branches"],
                observed_sha256=result["observed_sha256"], repository_sha256=result["repository_sha256"])


def verify(args):
    """Rebuild the access decision without a server or any saved fixture identities."""
    ledger.hexadecimal(args.binary_sha256)
    raw = ledger.read_file(args.verify.parent, args.verify.name)
    ledger.require(ledger.digest(raw) == args.sha256, "unexpected access receipt")
    record = ledger.decode(raw)
    graph = fixtures.plan(args.seed, args.profile, args.shard)
    cycle = record["cycle"] if args.admin_cycle else None
    if args.admin_cycle:
        ledger.require(isinstance(cycle, dict), "missing admin cycle")
    share = record["share_cycle"] if args.share_cycle else None
    if args.share_cycle:
        ledger.require(isinstance(share, dict), "missing share cycle")
    expiry = record["expiry_cycle"] if args.expiry_cycle else None
    if args.expiry_cycle:
        ledger.require(isinstance(expiry, dict), "missing expiry cycle")
    bot = record["bot_cycle"] if args.bot_cycle else None
    if args.bot_cycle:
        ledger.require(isinstance(bot, dict), "missing bot cycle")
    group_share = None
    if getattr(args, "group_share_cycle", False):
        group_share = record["group_share_cycle"]
        ledger.require(isinstance(group_share, dict), "missing group share cycle")
    service = None
    if getattr(args, "service_cycle", False):
        service = record["service_cycle"]
        ledger.require(isinstance(service, dict), "missing service cycle")
    overlap = None
    branch = getattr(args, "branch_cycle", False)
    push = getattr(args, "push_cycle", False)
    protected = getattr(args, "protected_cycle", False)
    if getattr(args, "overlap_cycle", False) or branch or push or protected:
        overlap = record["overlap_cycle"]
        ledger.require(isinstance(overlap, dict), "missing overlap cycle")
    expected = report(graph, record["access"], args.binary_sha256, cycle, share, expiry, bot, group_share,
                      service, overlap, branch=branch, push=push, protected=protected)
    if not expected["differences"]:
        ledger.hexadecimal(record["observed_sha256"])
        ledger.hexadecimal(record["repository_sha256"])
        different = record["different_ids"]
        ledger.fields(different, graph["counts"])
        for name, count in different.items():
            minimum = 1 if name in ("users", "projects") else 0
            ledger.require(type(count) is int and minimum <= count <= graph["counts"][name], "wrong ID count")
        expected.update(success(graph, record))
    ledger.require(ledger.encode(expected) == ledger.encode(record), "changed access evidence")
    return expected


def run(args):
    fixtures.plan(args.seed, args.profile, args.shard)
    binary = args.binary.resolve(strict=True)
    with binary.open("rb") as stream:
        fixtures.require(hashlib.file_digest(stream, "sha256").hexdigest() == args.binary_sha256,
                         "binary mismatch")
    cycle = {} if args.admin_cycle else None
    options = {} if cycle is None else {"after_access": lambda pair: admin_cycle(pair, cycle)}
    share = {} if args.share_cycle else None
    if share is not None:
        options["after_access"] = lambda pair: fixtures_share.cycle(pair, share)
    expiry = {} if args.expiry_cycle else None
    if expiry is not None:
        options["after_access"] = lambda pair: fixtures_expiry.cycle(pair, expiry)
    bot = {} if args.bot_cycle else None
    if bot is not None:
        options["after_access"] = lambda pair: fixtures_bot.cycle(pair, bot)
    group_share = {} if getattr(args, "group_share_cycle", False) else None
    if group_share is not None:
        options["after_access"] = lambda pair: fixtures_group_share.cycle(pair, group_share)
    service = {} if getattr(args, "service_cycle", False) else None
    if service is not None:
        options["after_access"] = lambda pair: fixtures_service.cycle(pair, service)
    branch = getattr(args, "branch_cycle", False)
    push = getattr(args, "push_cycle", False)
    protected = getattr(args, "protected_cycle", False)
    overlap = {} if getattr(args, "overlap_cycle", False) or branch or push or protected else None
    if overlap is not None:
        options["after_access"] = lambda pair: fixtures_overlap.cycle(
            pair, overlap, writes=branch, push=push, protected=protected)
    try:
        with installation(binary) as left, installation(binary) as right:
            result = fixtures.provision(left, right, seed=args.seed, profile=args.profile, shard=args.shard, **options)
    except fixtures.AccessMismatch as error:
        if not options:
            raise
        return report(error.graph, error.access, args.binary_sha256, cycle, share, expiry, bot, group_share,
                      service, overlap, branch=branch, push=push, protected=protected)
    graph = result["graph"]
    record = report(graph, result["access"], args.binary_sha256, cycle, share, expiry, bot, group_share,
                    service, overlap, branch=branch, push=push, protected=protected)
    if not record["differences"]:
        record.update(success(graph, result))
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--binary", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--binary-sha256", required=True)
    cycle = parser.add_mutually_exclusive_group()
    cycle.add_argument("--admin-cycle", action="store_true", help="require fresh nonmember grant and revocation probes")
    cycle.add_argument("--group-share-cycle", action="store_true", help="check access via a group invitation")
    cycle.add_argument("--share-cycle", action="store_true", help="check a shared project, blocking and revocation")
    cycle.add_argument("--overlap-cycle", action="store_true", help="compare overlapping direct and inherited roles")
    cycle.add_argument("--protected-cycle", action="store_true", help="compare protected and ordinary fast-forwards")
    cycle.add_argument("--push-cycle", action="store_true", help="include Git pushes to private and fork refs")
    cycle.add_argument("--branch-cycle", action="store_true", help="exercise REST branch writes under overlapping roles")
    cycle.add_argument("--service-cycle", action="store_true", help="check instance service accounts")
    cycle.add_argument("--bot-cycle", action="store_true", help="compare project and group bot access after rotation")
    cycle.add_argument("--expiry-cycle", action="store_true", help="expire and renew a direct project grant in UTC")
    parser.add_argument("--profile", choices=tuple(fixtures.PROFILES), default="small")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--shard", type=int, default=0)
    args = parser.parse_args()
    if bool(args.verify) != (args.sha256 is not None):
        parser.error("use --sha256 with --verify")
    signal.signal(signal.SIGTERM, local.interrupt)
    try:
        if args.verify:
            record = verify(args)
            print("F04 access", record["outcome"], "differences", len(record["differences"]))
            return 1 if record["differences"] else 0
        record = run(args)
        print(json.dumps(record, sort_keys=True))
        if record["differences"]:
            print("GitCrab-only fixture blocked (project access difference)", file=sys.stderr)
            return 1
    except fixtures.AccessMismatch as error:
        print(json.dumps(report(error.graph, error.access, args.binary_sha256), sort_keys=True))
        print(f"GitCrab-only fixture blocked ({error})", file=sys.stderr)
        return 1
    except fixtures.FixtureError as error:
        print(f"GitCrab-only fixture blocked ({error})", file=sys.stderr)
        verifying = (args.verify or args.admin_cycle or args.share_cycle or args.expiry_cycle or args.bot_cycle
                     or args.group_share_cycle or args.service_cycle or args.overlap_cycle or args.branch_cycle
                     or args.push_cycle or args.protected_cycle)
        return 2 if verifying else 1
    except (Exception, KeyboardInterrupt) as error:
        print(f"GitCrab-only lab blocked ({type(error).__name__})", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
