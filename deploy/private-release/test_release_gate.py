import json
from pathlib import Path
import unittest

from release_gate import permits_release


class ReleaseGateTests(unittest.TestCase):
    def test_requires_both_review_and_up_to_date_required_ci(self):
        review = {"type": "pull_request", "parameters": {"required_approving_review_count": 1,
                                                         "dismiss_stale_reviews_on_push": True}}
        ci = {"type": "required_status_checks", "parameters": {"strict_required_status_checks_policy": True,
                                                             "required_status_checks": [{"context": "private-ci"}]}}
        self.assertTrue(permits_release([review, ci]))
        for rules in (None, [], [review], [ci], [review, "invalid"],
                      [dict(review, parameters=dict(review["parameters"], dismiss_stale_reviews_on_push=False)), ci],
                      [review, dict(ci, parameters=dict(ci["parameters"], strict_required_status_checks_policy=False))],
                      [review, dict(ci, parameters=dict(ci["parameters"], required_status_checks=[{"context": "other"}]))]):
            with self.subTest(rules=rules):
                self.assertFalse(permits_release(rules))

    def test_bootstrap_ruleset_satisfies_the_publisher(self):
        path = Path(__file__).with_name("u32ai-main-ruleset.json")
        ruleset = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(ruleset["target"], "branch")
        self.assertEqual(ruleset["enforcement"], "active")
        self.assertEqual(ruleset["bypass_actors"], [])
        self.assertEqual(ruleset["conditions"]["ref_name"], {"include": ["refs/heads/main"], "exclude": []})
        self.assertTrue(permits_release(ruleset["rules"]))
        by_type = {rule["type"]: rule for rule in ruleset["rules"]}
        self.assertIn("deletion", by_type)
        self.assertIn("non_fast_forward", by_type)
        self.assertEqual(by_type["pull_request"]["parameters"]["allowed_merge_methods"], ["merge"])
