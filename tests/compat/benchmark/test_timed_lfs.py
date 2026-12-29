"""Offline P02 LFS controls with synthetic clocks and local object files."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ledger
import memory_trace as meter
import test_memory_trace
import timed_lfs as lfs
import workload_profiles as profiles

PINS = dict(binary_sha256="b"*64, source_sha="c"*40)
REMOTE = "http://127.0.0.1:1234/swap-lab/sample.git"


def trial():
    plan = profiles.workload(profiles.load("lfs-fetch-v1"))
    rows = []
    for stage in ("warmup", "timed"):
        for request in plan[stage][0]:
            i = request["serial"]
            start = i*1000
            duration = request["attempt"] + 1 if stage == "timed" else 900
            rows.append(dict(request, stage=stage, start_ns=start, end_ns=start+duration,
                             store_sha256=f"{i:064x}", exit=0, object_count=1))
    trace = test_memory_trace.trial()
    for i, frame in enumerate(trace["raw"]["frames"]):
        del frame["members"]["worker"]
        start = 2900 + i*5000
        frame["members"]["app"].update(start_ns=start, end_ns=start+100)
    trace["summary"] = meter.summarize(trace["raw"], **lfs.PLAN)
    return dict(scope=lfs.scope(), source_sha_declared=PINS["source_sha"], binary_sha256=PINS["binary_sha256"],
                driver_dirty=False, driver_sha="d"*40, postgres=170011, stage="finished", no_ci=True,
                clients={key: dict(version="3.1.0", sha256="1"*64) for key in ("git", "git-lfs")},
                fixture_sha256=["a"*64]*2, requests=rows, memory=trace, summary=lfs.summarize(rows, trace))


def populate(store, path):
    data = lfs.payload(path)
    oid = ledger.digest(data)
    target = store / "objects" / oid[:2] / oid[2:4] / oid
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


class Store(unittest.TestCase):
    def test_exact_pinned_object_and_absence_of_extra_objects(self):
        with TemporaryDirectory() as raw:
            store = Path(raw)
            lfs.inspect_store(store, empty=True)
            with self.assertRaises(ValueError):
                lfs.inspect_store(store, empty=False)
            populate(store, lfs.SELECTED)
            found = lfs.inspect_store(store, empty=False)
            self.assertEqual(found, dict(oid=ledger.digest(lfs.payload(lfs.SELECTED)), size=40800, object_count=1))
            with self.assertRaises(ValueError):
                lfs.inspect_store(store, empty=True)
            populate(store, lfs.OTHER)
            with self.assertRaises(ValueError):
                lfs.inspect_store(store, empty=False)

    def test_same_size_corruption_truncation_and_indirect_objects(self):
        for case in ("corrupt", "short", "link", "hardlink", "extra"):
            with self.subTest(case=case), TemporaryDirectory() as raw:
                root = Path(raw)
                store = root / "store"
                target = populate(store, lfs.SELECTED)
                if case == "corrupt":
                    target.write_bytes(b"!" + target.read_bytes()[1:])
                elif case == "short":
                    target.write_bytes(b"")
                elif case == "link":
                    target.symlink_to(target.rename(root / "payload"))
                elif case == "hardlink":
                    (root / "alias").hardlink_to(target)
                else:
                    (store / "objects" / "hidden").write_bytes(b"")
                with self.assertRaises(ValueError):
                    lfs.inspect_store(store, empty=False)

    def test_endpoint_and_media_must_be_local_and_unshared(self):
        store = Path("/private/store")
        settings = f"Endpoint={REMOTE}/info/lfs (auth=none)\nLocalMediaDir={store}/objects\nLocalReferenceDirs=\n"
        lfs.check_settings(settings, REMOTE, store)
        for changed in (settings.replace("1234", "1235"), settings.replace("store", "other"),
                        settings*2, settings.rstrip() + "/elsewhere"):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                lfs.check_settings(changed, REMOTE, store)

    def test_real_store_boundary_and_exact_fetch_arguments(self):
        with TemporaryDirectory() as raw:
            repo = Path(raw)
            store = repo / "store"

            def execute(cwd, env, *args):
                self.assertEqual(cwd, repo)
                self.assertEqual(args[:2], ("-c", f"lfs.storage={store}"))
                if args[2:] == ("lfs", "env"):
                    return (f"Endpoint={REMOTE}/info/lfs\nLocalMediaDir={store}/objects\n"
                            "LocalReferenceDirs=\n").encode()
                self.assertEqual(args[2:], ("lfs", "fetch", "--include=assets/Selected Model.bin", "origin", "main"))
                populate(store, lfs.SELECTED)
                return b"private output"

            with patch.object(lfs.git, "_local", side_effect=execute), patch.object(
                    lfs.time, "perf_counter_ns", side_effect=[11, 42]):
                row = lfs.fetch(repo, {}, REMOTE, store)
                self.assertEqual((row["start_ns"], row["end_ns"]), (11, 42))
                self.assertNotIn(b"private", ledger.encode(row))
                with self.assertRaises(FileExistsError):
                    lfs.fetch(repo, {}, REMOTE, store)


class Reporter(unittest.TestCase):
    def test_reporter_identity_private_project_and_read_only_main(self):
        project = dict(id=14, path_with_namespace="swap-lab/sample", visibility="private",
                       default_branch="main", http_url_to_repo=REMOTE)
        actor = dict(id=4, username=lfs.READER, is_admin=False)
        member = dict(id=4, access_level=20)
        branch = dict(name="main", commit=dict(id="f"*40), can_push=False)
        replies = [actor, member, project, branch]
        with patch.object(lfs.harness, "api", side_effect=replies), patch.object(lfs, "batch"):
            result = lfs.fingerprint(None, 1234, "owner-token", "reporter-token", 14, 4, "f"*40)
            ledger.hexadecimal(result)
        for i, change in ((0, dict(username="swapowner")), (0, dict(is_admin=True)), (1, dict(id=1)),
                          (1, dict(access_level=30)), (2, dict(visibility="public")), (2, dict(id=15)),
                          (2, dict(http_url_to_repo=REMOTE+"x")), (3, dict(can_push=True)),
                          (3, dict(commit=dict(id="0"*40)))):
            changed = deepcopy(replies)
            changed[i].update(change)
            with self.subTest(case=change), patch.object(lfs.harness, "api", side_effect=changed), \
                    patch.object(lfs, "batch"), self.assertRaises(ValueError):
                lfs.fingerprint(None, 1234, "owner-token", "reporter-token", 14, 4, "f"*40)

    def test_both_remote_objects_must_be_available_to_reporter(self):
        descriptors = list(lfs.objects().values())
        rows = [dict(obj, actions=dict(download=dict(href=REMOTE+"/info/lfs/objects/"+obj["oid"])))
                for obj in descriptors]
        with patch.object(lfs.http.client, "HTTPConnection") as constructor:
            response = constructor.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = ledger.encode(dict(objects=rows))
            lfs.batch(1234, "secret")
            for invalid in (rows[:1], rows[:1]*2, [rows[0], descriptors[1]],
                            [dict(rows[0], size=123), rows[1]],
                            [dict(rows[0], actions=dict(download=dict(href=REMOTE))), rows[1]]):
                response.read.return_value = ledger.encode(dict(objects=invalid))
                with self.subTest(rows=invalid), self.assertRaises(ValueError):
                    lfs.batch(1234, "secret")

    def test_unavailable_fetch_stops_and_keeps_private_diagnostics(self):
        with TemporaryDirectory() as raw:
            output = Path(raw)/"trial"
            args = ["timed_lfs", "--source-sha", PINS["source_sha"], "--binary-sha256", PINS["binary_sha256"],
                    "--out", str(output), "--binary", "unused"]
            errors = StringIO()
            with patch("sys.argv", args), patch.object(lfs.clients, "installed", return_value=trial()["clients"]["git"]), \
                    patch.object(lfs.local, "isolated", side_effect=RuntimeError("secret")) as isolated, \
                    redirect_stderr(errors), redirect_stdout(StringIO()):
                self.assertEqual(lfs.main(), 2)
                self.assertNotIn("secret", errors.getvalue())
                self.assertNotIn(b"secret", output.read_bytes())
                self.assertEqual(ledger.decode(output.read_bytes())["stage"], "blocked")
                self.assertEqual(output.stat().st_mode & 0o077, 0)
                self.assertEqual(lfs.main(), 2)
                isolated.assert_called_once()

    def test_schedule_uses_reporter_credentials_and_separate_stores(self):
        record = {}
        expected = trial()
        observed = []
        boundaries = []

        def fake_fetch(repo, env, remote, store):
            self.assertEqual(remote, REMOTE)
            self.assertEqual((env["LFS_USER"], env["LFS_TOKEN"]), ("swapreader", "reader-token"))
            self.assertNotIn("owner-token", env.values())
            self.assertNotIn(store, observed)
            row = expected["requests"][len(observed)]
            observed.append(store)
            return {k: v for k, v in row.items() if k not in ("stage", "attempt", "serial", "client")}

        owner = dict(username="swapowner", id=2)
        with patch.object(lfs.local, "project_fixture", return_value=(owner, dict(id=14))), \
                patch.object(lfs.snapshot, "invoke", return_value=b"reader-token"), \
                patch.object(lfs.harness, "api", side_effect=[dict(id=4), {}]), \
                patch.object(lfs, "publish", return_value="a"*40), patch.object(lfs.git, "_local"), \
                patch.object(lfs, "check_clone"), patch.object(lfs, "fingerprint", return_value="a"*64), \
                patch.object(lfs.meter, "Probe") as probe, patch.object(lfs, "fetch", side_effect=fake_fetch):
            probe.return_value.raw = expected["memory"]["raw"]
            probe.return_value.side_effect = lambda: boundaries.append(len(observed))
            lfs.workload(None, 1234, "owner-token", record, root=Path("/fixture"), env={}, binary="unused")
        self.assertEqual(boundaries, [2, 7, 12, 17, 22])
        self.assertEqual(record["requests"], expected["requests"])
        self.assertNotIn(b"token", ledger.encode(record))


class Replay(unittest.TestCase):
    def test_warmups_excluded_and_tail_marked_sparse(self):
        record = trial()
        result = lfs.verify(ledger.decode(ledger.encode(record)), **PINS)
        self.assertEqual(result["latency_ns"], dict(p50=10, p95=19, p99=20))
        self.assertEqual(result["insufficient"], ["p99"])
        self.assertEqual(result["successful_bytes"], 20*40800)
        self.assertEqual(result["window_ns"], 19020)
        self.assertFalse(record["scope"]["paired"])
        self.assertEqual(record["scope"]["behavioral_passes"], 0)

    def test_freshness_payload_and_command_outcome_every_slot(self):
        record = trial()
        for i in (0, 1, 2, 21):
            for key, value in dict(empty_local_store=False, object_count=True, oid="9"*64, size=1, exit=1,
                                   stage="retry", serial=0, client=False, attempt=100, end_ns=300).items():
                changed = deepcopy(record)
                changed["requests"][i][key] = value
                with self.subTest(i=i, key=key), self.assertRaises(ValueError):
                    lfs.verify(changed, **PINS)

    def test_repeated_store_missing_reordered_or_overlapping_request(self):
        rows = trial()["requests"]
        for case in ("repeated", "missing", "extra", "reordered", "overlap"):
            record = trial()
            requests = record["requests"]
            if case == "repeated":
                requests[-1]["store_sha256"] = rows[0]["store_sha256"]
            elif case == "missing":
                requests.pop(0)
            elif case == "extra":
                requests.append(rows[-1])
            elif case == "reordered":
                requests[0], requests[1] = requests[1], requests[0]
            else:
                requests[5]["start_ns"] = rows[4]["start_ns"]
            with self.subTest(case=case), self.assertRaises(ValueError):
                lfs.verify(record, **PINS)

    def test_valid_but_misaligned_trace(self):
        for index in (0, 1, 4):
            record = trial()
            trace = record["memory"]
            member = trace["raw"]["frames"][index]["members"]["app"]
            member["start_ns"] -= 900
            member["end_ns"] -= 900
            trace["summary"] = meter.summarize(trace["raw"], **lfs.PLAN)
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "alignment"):
                lfs.verify(record, **PINS)

    def test_identity_pins_and_summary(self):
        record = trial()
        for key, value in dict(no_ci=False, stage="blocked", driver_dirty=True, postgres=160000,
                               source_sha_declared="a"*40, binary_sha256="b"*63, clients={},
                               fixture_sha256=["a"*64, "b"*64], scope=dict(record["scope"], paired=True),
                               summary=dict(record["summary"], insufficient=[])).items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                lfs.verify(dict(record, **{key: value}), **PINS)

    def test_offline_digest_and_no_server_start(self):
        with TemporaryDirectory() as raw:
            path = Path(raw)/"trial"
            data = ledger.encode(trial())
            path.write_bytes(data)
            args = ["timed_lfs", "--source-sha", PINS["source_sha"], "--binary-sha256", PINS["binary_sha256"],
                    "--verify", str(path), "--sha256", ledger.digest(data)]
            with patch("sys.argv", args), patch.object(lfs.local, "isolated") as isolated, \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                self.assertEqual(lfs.main(), 0)
                path.write_bytes(data+b" ")
                self.assertEqual(lfs.main(), 2)
                isolated.assert_not_called()
