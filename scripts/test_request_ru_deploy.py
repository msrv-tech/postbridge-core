"""Offline contract tests for the shared cross-repository deployment tracker."""

from contextlib import redirect_stdout
from io import BytesIO, StringIO
from email.message import Message
from email.utils import formatdate
import http.client
import unittest
from unittest.mock import patch
import urllib.error

from request_ru_deploy import (
    MAX_NOT_FOUND_READS, MAX_TRANSIENT_READS, REPOSITORY, WORKFLOW,
    HTTPFailure, InvalidResponse, TransportFailure, api, check_access, trigger_and_wait,
)

SHA = "a" * 40
RUN_PATH = f"repos/{REPOSITORY}/actions/runs/42"


def run(status, conclusion=None):
    return {"id": 42, "status": status, "conclusion": conclusion, "repository": {"full_name": REPOSITORY}}


class Transport:
    def __init__(self, replies, *, region="both"):
        self.replies = iter(replies)
        self.calls = []
        self.pauses = []
        self.elapsed = 0
        self.output = StringIO()
        self.region = region

    def fetch(self, path, method="GET", body=None):
        self.calls.append((path, method, body))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.elapsed += seconds

    def track(self, **kwargs):
        try:
            with redirect_stdout(self.output):
                return trigger_and_wait(SHA, self.fetch, self.pause, region=self.region,
                                        clock=lambda: self.elapsed, wall_clock=lambda: 1_800_000_000 + self.elapsed,
                                        **kwargs)
        finally:
            assert self.calls[0] == (WORKFLOW + "/dispatches", "POST", {
                "ref": "main", "inputs": {"core_sha": SHA, "target": self.region},
            })
            assert self.calls[1:] == [(RUN_PATH, "GET", None)] * (len(self.calls) - 1)


class DispatchTests(unittest.TestCase):
    def test_acknowledged_404_then_exact_run_success(self):
        transport = Transport([{"workflow_run_id": 42}, HTTPFailure(404), run("queued"), run("waiting"),
                               run("pending"), run("in_progress"), run("completed", "success")], region="io")
        self.assertEqual(transport.track(), 42)
        self.assertEqual(transport.pauses, [2, 10, 10, 10, 10])
        self.assertIn(f"https://github.com/{REPOSITORY}/actions/runs/42", transport.output.getvalue())
        self.assertIn("observed_success", transport.output.getvalue())

    def test_persistent_404_is_short_and_unobserved(self):
        transport = Transport([{"workflow_run_id": 42}] + [HTTPFailure(404)] * MAX_NOT_FOUND_READS)
        with self.assertRaisesRegex(RuntimeError, r"tracking_unavailable: HTTP 404; deployment_outcome=unobserved"):
            transport.track()
        self.assertEqual(len(transport.calls), 1 + MAX_NOT_FOUND_READS)
        self.assertEqual(transport.elapsed, 30)
        self.assertNotIn("observed_success", transport.output.getvalue())

    def test_access_denial_does_not_retry(self):
        for status in (401, 403):
            with self.subTest(status=status):
                transport = Transport([{"workflow_run_id": 42}, HTTPFailure(status, {"Retry-After": "invalid"})])
                with self.assertRaisesRegex(RuntimeError, f"tracking_unavailable: HTTP {status}"):
                    transport.track()
                self.assertEqual(transport.pauses, [])
                self.assertEqual(len(transport.calls), 2)

    def test_rate_waits_and_stops_before_budget_without_early_retry(self):
        cases = (
            (429, {"Retry-After": "17"}, 17),
            (403, {"Retry-After": formatdate(1_800_000_023, usegmt=True)}, 23),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000029", "Retry-After": "10"}, 29),
            (429, {}, 60),
        )
        for status, headers, delay in cases:
            with self.subTest(status=status, headers=headers):
                transport = Transport([{"workflow_run_id": 42}, HTTPFailure(status, headers), run("completed", "success")])
                self.assertEqual(transport.track(), 42)
                self.assertEqual(transport.pauses, [delay])
                cannot_wait = Transport([{"workflow_run_id": 42}, HTTPFailure(status, headers)])
                with self.assertRaisesRegex(RuntimeError, "tracking_unavailable"):
                    cannot_wait.track(timeout=delay)
                self.assertEqual(cannot_wait.pauses, [])
        transport = Transport([{"workflow_run_id": 42}, HTTPFailure(429, {"Retry-After": "9" * 325})])
        with self.assertRaisesRegex(RuntimeError, "tracking_unavailable"):
            transport.track()
        self.assertEqual(transport.pauses, [])
        no_hint = Transport([{"workflow_run_id": 42}, HTTPFailure(429), HTTPFailure(429), run("completed", "success")])
        self.assertEqual(no_hint.track(), 42)
        self.assertEqual(no_hint.pauses, [60, 120])

    def test_transient_budget_is_cumulative_even_after_active_reads(self):
        failures = [HTTPFailure(503), TransportFailure("hidden"), TimeoutError("hidden"), HTTPFailure(502), HTTPFailure(504)]
        self.assertEqual(len(failures), MAX_TRANSIENT_READS)
        replies = [{"workflow_run_id": 42}]
        for error in failures[:-1]:
            replies += [error, run("pending")]
        transport = Transport([*replies, failures[-1]])
        with self.assertRaisesRegex(RuntimeError, r"tracking_unavailable: HTTP 504"):
            transport.track()
        self.assertEqual(transport.pauses, [1, 10, 2, 10, 4, 10, 8, 10])
        self.assertNotIn("hidden", transport.output.getvalue())

    def test_observed_terminal_failure_and_unobserved_active_timeout(self):
        for conclusion in ("failure", "cancelled", "timed_out", "skipped", "neutral"):
            with self.subTest(conclusion=conclusion):
                transport = Transport([{"workflow_run_id": 42}, run("completed", conclusion)])
                with self.assertRaisesRegex(RuntimeError, f"observed_workflow_failed: {conclusion}"):
                    transport.track()
                self.assertEqual(transport.pauses, [])
        transport = Transport([{"workflow_run_id": 42}, run("pending"), run("pending")])
        with self.assertRaisesRegex(RuntimeError, "tracking_timeout: .*deployment_outcome=unobserved"):
            transport.track(attempts=2)
        self.assertEqual(transport.pauses, [10])
        wall_budget = Transport([{"workflow_run_id": 42}, run("waiting")])
        with self.assertRaisesRegex(RuntimeError, "tracking_timeout"):
            wall_budget.track(timeout=9)
        self.assertEqual(wall_budget.pauses, [])

    def test_invalid_ack_or_failed_post_never_dispatches_twice(self):
        invalid = ({}, None, [42], {"workflow_run_id": True}, {"workflow_run_id": 0},
                   {"workflow_run_id": "42"}, InvalidResponse("hidden"), TransportFailure("hidden"),
                   TimeoutError("hidden"), HTTPFailure(503))
        for reply in invalid:
            with self.subTest(reply=type(reply).__name__):
                transport = Transport([reply])
                with self.assertRaisesRegex(RuntimeError, "dispatch_unconfirmed: .*deployment_outcome=unobserved"):
                    transport.track()
                self.assertEqual(len(transport.calls), 1)
                self.assertEqual(transport.pauses, [])
        for bad_sha, bad_region in (("main", "both"), (SHA, "../../other")):
            with self.assertRaises(ValueError):
                trigger_and_wait(bad_sha, lambda *args: self.fail("Must validate before dispatch"), region=bad_region)

    def test_malformed_run_or_wrong_identity_cannot_succeed(self):
        cases = (None, [], {"status": "completed", "conclusion": "success"},
                 {**run("completed", "success"), "id": 43},
                 {**run("completed", "success"), "repository": {"full_name": "other/repo"}},
                 {**run("completed", "success"), "repository": None},
                 run("unknown"), run("completed"), run("completed", 2), run("queued", "success"),
                 InvalidResponse("hidden provider body"))
        for reply in cases:
            with self.subTest(reply=type(reply).__name__):
                transport = Transport([{"workflow_run_id": 42}, reply])
                with self.assertRaisesRegex(RuntimeError, "tracking_unavailable: .*deployment_outcome=unobserved"):
                    transport.track()
                self.assertNotIn("observed_success", transport.output.getvalue())
                self.assertEqual(transport.pauses, [])

    def test_api_classifies_and_scrubs_errors_from_single_request(self):
        headers = Message()
        headers["Retry-After"] = "27"
        headers["X-Secret-Debug"] = "secret provider text"
        error = urllib.error.HTTPError("https://api.github.com/", 429, "hidden", headers, BytesIO(b"hidden body"))
        with patch.dict("os.environ", {"GH_TOKEN": "synthetic credential"}), \
             patch("request_ru_deploy._OPENER.open", side_effect=error) as request:
            with self.assertRaises(HTTPFailure) as result:
                api(RUN_PATH)
            self.assertEqual(result.exception.headers, {"retry-after": "27"})
            self.assertEqual(result.exception.status, 429)
            self.assertNotIn("hidden", str(result.exception))
            request.assert_called_once()
        with patch.dict("os.environ", {"GH_TOKEN": "synthetic credential"}), \
             patch("request_ru_deploy._OPENER.open", side_effect=http.client.IncompleteRead(b"hidden")) as request:
            with self.assertRaisesRegex(TransportFailure, "did not return a readable response"):
                api(WORKFLOW + "/dispatches", "POST", {"ref": "main"})
            request.assert_called_once()

    def test_preflight_retains_transient_reads_and_never_grants_404_grace(self):
        transient = Transport([HTTPFailure(503), {"state": "active"}])
        check_access(transient.fetch, transient.pause, clock=lambda: transient.elapsed)
        self.assertEqual(transient.calls, [(WORKFLOW, "GET", None)] * 2)
        self.assertEqual(transient.pauses, [1])
        missing = Transport([HTTPFailure(404)])
        with self.assertRaisesRegex(RuntimeError, "access could not be verified"):
            check_access(missing.fetch, missing.pause, clock=lambda: missing.elapsed)
        self.assertEqual(missing.calls, [(WORKFLOW, "GET", None)])
        self.assertEqual(missing.pauses, [])


if __name__ == "__main__":
    unittest.main()
