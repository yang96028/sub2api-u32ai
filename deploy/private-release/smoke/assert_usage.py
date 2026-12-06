"""Read-only usage assertions after logging into the disposable container."""
import json
import subprocess
import sys


def check(app, email, log_ids, input_tokens):
    def get_data(path, *, body=None, token=None):
        cmd = ["docker", "exec", app, "wget", "-q", "-T", "10", "-O", "-"]
        if body is not None:
            cmd += ["--header=Content-Type: application/json", "--post-data=" + json.dumps(body)]
        if token is not None:
            cmd += ["--header=Authorization: Bearer " + token]
        cmd += ["http://127.0.0.1:8080/api/v1/" + path]
        # Don't print the ephemeral login token in subprocess error details.
        try:
            result = subprocess.run(cmd, capture_output=True, check=False, timeout=20)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Request timed out: {path}") from None
        if result.returncode:
            raise RuntimeError(f"Request failed: {path}")
        reply = json.loads(result.stdout)
        if reply.get("code") != 0:
            raise RuntimeError(f"Unexpected application code for {path}: {reply.get('code')}")
        return reply["data"]

    auth = get_data("auth/login", body={"email": email, "password": "Smoke-fixture-only-2026!"})
    token = auth["access_token"]
    if not token:
        raise RuntimeError("Login returned no access token")
    usage = get_data("usage", token=token)
    ids = sorted(item["id"] for item in usage["items"])
    if ids != log_ids or usage["total"] != len(log_ids):
        raise RuntimeError(f"Usage expected IDs {log_ids}, got {ids}, total={usage['total']}")
    if log_ids:
        detail = get_data(f"usage/{log_ids[0]}", token=token)
        if detail["id"] != log_ids[0]:
            raise RuntimeError("Usage detail did not return the expected record")
    stats = get_data("usage/dashboard/stats", token=token)
    actual = (stats["total_requests"], stats["total_input_tokens"])
    expected = (len(log_ids), input_tokens)
    if actual != expected:
        raise RuntimeError(f"Dashboard expected (requests, input tokens) {expected}, got {actual}")


if __name__ == "__main__":
    app, email, tokens, *ids = sys.argv[1:]
    check(app, email, sorted(map(int, ids)), int(tokens))
