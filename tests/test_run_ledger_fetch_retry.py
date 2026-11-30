"""Transient source fetch failures retry finitely, preserving real failures."""
import io
import unittest
import urllib.error
from unittest.mock import patch
from common.lib import run_ledger


class SourceFetchRetryTests(unittest.TestCase):
    source = {"spreadsheet_id": "abcdefghijklmnopqrstuv0123456789", "gid": "0"}
    def response(self, content_type="text/csv"):
        response = io.BytesIO(b"CSV body")
        response.headers = {"Content-Type": content_type}
        return response

    def http_error(self, code, retry_after=None):
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        return urllib.error.HTTPError("https://invalid.example", code, "test", headers, None)

    def fetch(self, effects):
        with patch.object(run_ledger.urllib.request, "urlopen", side_effect=effects) as request, \
             patch.object(run_ledger.time, "sleep") as sleep:
            body = run_ledger.fetch_csv(self.source)
        return body, request, sleep

    def test_connection_failure_retries_then_returns_real_csv(self):
        body, request, sleep = self.fetch([urllib.error.URLError("temporary"), self.response()])
        self.assertEqual(b"CSV body", body)
        self.assertEqual(2, request.call_count)
        sleep.assert_called_once_with(1.0)

    def test_transient_server_failures_have_bounded_backoff(self):
        body, request, sleep = self.fetch([self.http_error(503), self.http_error(502), self.response()])
        self.assertEqual(b"CSV body", body)
        self.assertEqual(3, request.call_count)
        self.assertEqual([1.0, 2.0], [c.args[0] for c in sleep.call_args_list])

    def test_exhausted_retries_propagate_failure_for_existing_cache_fallback(self):
        with patch.object(run_ledger.urllib.request, "urlopen", side_effect=TimeoutError("temporary")) as request, \
             patch.object(run_ledger.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                run_ledger.fetch_csv(self.source)
        self.assertEqual(3, request.call_count)
        self.assertEqual(2, sleep.call_count)

    def test_access_denied_is_not_retried(self):
        with patch.object(run_ledger.urllib.request, "urlopen", side_effect=self.http_error(403)) as request, \
             patch.object(run_ledger.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                run_ledger.fetch_csv(self.source)
        self.assertEqual(1, request.call_count)
        sleep.assert_not_called()

    def test_html_or_changed_content_is_not_retried(self):
        with patch.object(run_ledger.urllib.request, "urlopen", return_value=self.response("text/html")) as request, \
             patch.object(run_ledger.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                run_ledger.fetch_csv(self.source)
        self.assertEqual(1, request.call_count)
        sleep.assert_not_called()

    def test_short_retry_after_is_respected(self):
        _, _, sleep = self.fetch([self.http_error(429, "3"), self.response()])
        sleep.assert_called_once_with(3.0)

    def test_long_retry_after_preserves_failure_instead_of_waiting_or_hammering(self):
        with patch.object(run_ledger.urllib.request, "urlopen", side_effect=self.http_error(429, "120")) as request, \
             patch.object(run_ledger.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                run_ledger.fetch_csv(self.source)
        self.assertEqual(1, request.call_count)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
