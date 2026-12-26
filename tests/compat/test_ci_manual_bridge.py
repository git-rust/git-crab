"""Regression cases for asynchronously published pipeline trigger jobs."""

import unittest
from unittest.mock import Mock, patch

from ci_manual_bridge import wait_for_bridge


class BridgePolling(unittest.TestCase):
    @patch('ci_manual_bridge.time.sleep')
    def test_waits_through_empty_and_transitional_responses(self, sleep):
        ready = {'id': 42, 'status': 'manual'}
        call = Mock(side_effect=[[], [{'id': 42, 'status': 'created'}], [ready]])
        self.assertEqual(wait_for_bridge(call, '/pipelines/7', 'manual'), ready)
        self.assertEqual(sleep.call_count, 2)
        call.assert_called_with('GET', '/pipelines/7/trigger_jobs')

    @patch('ci_manual_bridge.time.sleep')
    @patch('ci_manual_bridge.time.monotonic', side_effect=[0, 0, 30])
    def test_absence_times_out_with_context(self, _clock, _sleep):
        with self.assertRaisesRegex(AssertionError, '/pipelines/7/trigger_jobs.*manual.*empty'):
            wait_for_bridge(Mock(return_value=[]), '/pipelines/7', 'manual')

    def test_multiple_jobs_still_fail(self):
        with self.assertRaisesRegex(AssertionError, 'expected one'):
            wait_for_bridge(Mock(return_value=[{}, {}]), '/pipelines/7', 'manual')
