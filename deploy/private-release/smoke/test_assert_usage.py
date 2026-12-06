import json
import subprocess
import unittest
from unittest.mock import patch

from assert_usage import check


class UsageAssertionsTest(unittest.TestCase):
    @staticmethod
    def reply(data):
        return subprocess.CompletedProcess([], 0, json.dumps({"code": 0, "data": data}).encode())

    def sequence(self, items, *, detail=None, requests=None, tokens=0):
        data = [{"access_token": "fixture-token"}, {"items": items, "total": len(items)}]
        if detail is not None:
            data.append(detail)
        data.append({"total_requests": len(items) if requests is None else requests, "total_input_tokens": tokens})
        return list(map(self.reply, data))

    @patch("assert_usage.subprocess.run")
    def test_checks_login_list_detail_and_dashboard(self, run):
        run.side_effect = self.sequence([{"id": 9001}], detail={"id": 9001}, tokens=11)
        check("fixture", "collision@smoke.invalid", [9001], 11)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([cmd[-1].split("/api/v1/")[1] for cmd in commands],
                         ["auth/login", "usage", "usage/9001", "usage/dashboard/stats"])
        self.assertTrue(all("--header=Authorization: Bearer fixture-token" in cmd for cmd in commands[1:]))

    @patch("assert_usage.subprocess.run")
    def test_no_detail_request_when_usage_expires(self, run):
        run.side_effect = self.sequence([])
        check("fixture", "collision@smoke.invalid", [], 0)
        self.assertEqual(run.call_count, 3)

    @patch("assert_usage.subprocess.run")
    def test_rejects_leaked_usage_row(self, run):
        run.side_effect = self.sequence([{"id": 9002}])
        with self.assertRaisesRegex(RuntimeError, "Usage expected IDs"):
            check("fixture", "collision@smoke.invalid", [], 0)

    @patch("assert_usage.subprocess.run")
    def test_rejects_wrong_dashboard_total(self, run):
        run.side_effect = self.sequence([], requests=1)
        with self.assertRaisesRegex(RuntimeError, "Dashboard expected"):
            check("fixture", "collision@smoke.invalid", [], 0)

    @patch("assert_usage.subprocess.run")
    def test_timeout_does_not_expose_token_in_cause(self, run):
        run.side_effect = [self.reply({"access_token": "fixture-token"}),
                           subprocess.TimeoutExpired("Bearer fixture-token", 20)]
        with self.assertRaisesRegex(RuntimeError, "^Request timed out: usage$") as context:
            check("fixture", "collision@smoke.invalid", [], 0)
        self.assertTrue(context.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
