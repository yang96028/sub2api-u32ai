"""Fail closed before publication unless main requires the agreed checks."""
import json
import sys


CHECK = "private-ci"


def permits_release(rules):
    if not isinstance(rules, list) or any(not isinstance(r, dict) for r in rules):
        return False
    reviewed = checked = False
    for rule in rules:
        params = rule.get("parameters")
        if not isinstance(params, dict):
            continue
        if rule.get("type") == "pull_request":
            count = params.get("required_approving_review_count")
            reviewed |= type(count) is int and count >= 1 and params.get("dismiss_stale_reviews_on_push") is True
        if rule.get("type") == "required_status_checks":
            checks = params.get("required_status_checks")
            checked |= (params.get("strict_required_status_checks_policy") is True and isinstance(checks, list)
                        and any(isinstance(c, dict) and c.get("context") == CHECK for c in checks))
    return reviewed and checked


if __name__ == "__main__":
    if not permits_release(json.load(sys.stdin)):
        sys.exit("Publication requires an active main ruleset with independent review, stale review dismissal, and the up-to-date private-ci check.")
