"""Managed F03 checkpoints on private files, with simulated Docker and SQL."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import lab_driver as driver
import test_lab_driver as fixture
import exchange
import lab

WAIT = lab.Lab.wait


class Checkpoints(fixture.Laboratory):
    def setUp(self):
        super().setUp()
        self.journal = self.root / "journal.jsonl"
        self.creator = self.root / "journal.jsonl.cid"
        os.environ.update(DOCKER_HOST=driver.LOCAL, SWAP_LAB_JOURNAL=str(self.journal))
        self.step = self.enterContext(patch.object(exchange, "step"))
        self.pg = self.enterContext(patch.object(self.lab, "pg", return_value="0"))

    def replace_creator(self):
        replacement = self.root / "replacement"
        replacement.write_bytes(self.creator.read_bytes())
        replacement.replace(self.creator)

    def assert_unverified(self, events):
        self.step.assert_not_called()
        self.pg.assert_not_called()
        self.assertNotIn("stop", [call.args[0] for call in self.docker.call_args_list])
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))
        self.assertEqual([json.loads(row)["event"] for row in self.journal.read_bytes().splitlines()], events)

    def test_unchanged_owner_may_fence_and_stop(self):
        with self.lab.clean():
            exchange.fence(self.lab)
        self.step.assert_called_once()
        self.pg.assert_called_with("CREATE DATABASE swap_b WITH TEMPLATE gitlabhq_production", "postgres")
        self.assertEqual(driver.journal_status(self.root), ("stopped", False))

    def test_current_inspection_cannot_replace_the_original_endpoints_or_label(self):
        with self.lab.clean():
            for field, value in (("label", "f"*24), ("ssh", 13002), ("port", 13001),
                                 ("url", "http://127.0.0.1:13001"), ("cid", "f"*64)):
                with (self.subTest(field=field), patch.object(self.lab, field, value),
                      self.assertRaisesRegex(RuntimeError, "allocation")):
                    exchange.fence(self.lab)
            self.step.assert_not_called()
            self.pg.assert_not_called()
        self.assertEqual(driver.journal_status(self.root), ("stopped", False))

    def test_changed_creator_stops_before_the_first_writer_fence(self):
        with self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean():
            self.creator.write_text("f"*64)
            exchange.fence(self.lab)
        self.assert_unverified(["allocation", "owned", "ready"])

    def test_interrupted_lease_cannot_be_replayed_after_context_exit(self):
        self.interrupt = True
        with self.assertRaises(lab.Terminated), self.lab.clean():
            self.fail("unexpected readiness")
        self.assertEqual(driver.journal_status(self.root), ("stopped_before_ready", True))
        self.docker.reset_mock()
        with patch.dict(os.environ, SWAP_LAB_JOURNAL=""), self.assertRaisesRegex(RuntimeError, "expired"):
            self.lab.verify()
        self.docker.assert_not_called()

    def test_changed_docker_target_or_journal_blocks_even_inspection(self):
        with self.lab.clean():
            self.docker.reset_mock()
            for key, value in (("DOCKER_HOST", "unix:///other.sock"), ("DOCKER_CONTEXT", "other"),
                               ("SWAP_LAB_JOURNAL", "")):
                with (self.subTest(key=key), patch.dict(os.environ, {key: value}),
                      self.assertRaisesRegex(RuntimeError, "allocation")):
                    exchange.fence(self.lab)
            self.docker.assert_not_called()
        self.assertEqual(driver.journal_status(self.root), ("stopped", False))

    def test_readiness_does_not_probe_another_url_or_allow_a_nested_allocation(self):
        with self.lab.clean():
            with (patch.object(lab, "check_application") as probe,
                  patch.object(self.lab, "url", "http://127.0.0.1:13001"),
                  self.assertRaisesRegex(RuntimeError, "allocation")):
                WAIT(self.lab)
            probe.assert_not_called()
            with (patch.dict(os.environ, SWAP_LAB_JOURNAL=""),
                  self.assertRaisesRegex(RuntimeError, "active"), self.lab.clean()):
                self.fail("nested allocation")
        self.assertEqual(driver.journal_status(self.root), ("stopped", False))
        self.assertEqual([call.args[0] for call in self.docker.call_args_list].count("run"), 1)

    def test_changed_creator_cannot_authorize_an_exec_between_inspections(self):
        with self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean():
            self.replace_creator()
            self.lab.cmd("cat", "VERSION")
        self.assertNotIn("exec", [call.args[0] for call in self.docker.call_args_list])
        self.assert_unverified(["allocation", "owned", "ready"])

    def test_each_bridge_connection_requires_the_original_lease(self):
        with (patch.object(exchange.socketserver, "ThreadingUnixStreamServer") as server,
              patch.object(exchange.threading, "Thread"), self.assertRaisesRegex(RuntimeError, "creator"),
              self.lab.clean(), exchange.bridge(self.lab, self.root)):
            handler = server.call_args.args[1]
            self.replace_creator()
            handler(None, None, None)
        self.popen.assert_not_called()
        self.assert_unverified(["allocation", "owned", "ready"])

    def test_changed_creator_after_moving_repos_blocks_installing_the_copy(self):
        def command(name, *args, **kwargs):
            if name == "mv":
                self.replace_creator()

        witness = '{"postgres": "170012"}'
        self.pg.return_value = witness
        with (patch.object(exchange.subprocess, "check_output", side_effect=[witness, b"dump"]),
              patch.object(self.lab, "cmd", side_effect=command), patch.object(exchange, "docker") as copy,
              patch.object(exchange, "check_storage", return_value={}),
              self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean()):
            exchange.copy_rust(self.lab, self.root, "local", {})
        copy.assert_not_called()
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_changed_creator_after_restart_blocks_http_probe(self):
        request = Mock(return_value=(200, {}, None))
        self.step.side_effect = lambda *_: self.replace_creator()
        with (patch.object(self.lab, "cmd"), self.assertRaisesRegex(RuntimeError, "creator"),
              self.lab.clean()):
            exchange.restart_ce(self.lab, request)
        self.step.assert_called_once()
        request.assert_not_called()
        self.assertEqual(driver.journal_status(self.root), ("unverified", False))

    def test_identical_journal_on_another_inode_cannot_authorize_writes(self):
        with self.assertRaisesRegex(RuntimeError, "journal"), self.lab.clean():
            replacement = self.root / "replacement"
            replacement.write_bytes(self.journal.read_bytes())
            replacement.replace(self.journal)
            exchange.fence(self.lab)
        self.assert_unverified(["allocation", "owned", "ready"])

    def test_edited_journal_of_same_size_cannot_authorize_writes(self):
        with self.assertRaisesRegex(RuntimeError, "journal"), self.lab.clean():
            self.journal.write_bytes(self.journal.read_bytes().replace(b'"owned"', b'"other"'))
            exchange.fence(self.lab)
        self.assert_unverified(["allocation", "other", "ready"])

    def test_replacement_with_the_same_id_before_ready_aborts_startup(self):
        lab.Lab.wait.side_effect = self.replace_creator
        with self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean():
            self.fail("unexpected readiness")
        self.assert_unverified(["allocation", "owned"])

    def test_replacement_during_inspection_blocks_the_next_write(self):
        def replace(command, *args, **kwargs):
            response = self.engine(command, *args, **kwargs)
            if command == "inspect":
                self.replace_creator()
            return response

        with self.assertRaisesRegex(RuntimeError, "creator"), self.lab.clean():
            self.docker.side_effect = replace
            exchange.fence(self.lab)
        self.assert_unverified(["allocation", "owned", "ready"])


if __name__ == "__main__":
    unittest.main()
