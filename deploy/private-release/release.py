"""Private site version/manifest validation (no deployment side effects)."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SITES = {
    "yang96028/sub2api-u32ai-private": ("u32ai", "ranxi2001/sub2api", None),
    "yang96028/sub2api-u32ai": ("u32ai", "ranxi2001/sub2api", None),
    "yang96028/sub2api-x32ai-private": ("x32ai", "yang96028/sub2api-u32ai-private", "u32ai"),
}
NUMBER = r"(?:0|[1-9][0-9]{0,8})"
BASE = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def version(value, site=None):
    suffix = rf"-{re.escape(site)}\.([1-9][0-9]{{0,8}})" if site else ""
    match = re.fullmatch(rf"v({BASE}){suffix}", value)
    if not match:
        raise ValueError(f"invalid {site or 'upstream'} version")
    return tuple(map(int, match[1].split("."))) + ((int(match[2]),) if site else ())


def image(site):
    return f"ghcr.io/yang96028/sub2api-{site}"


def request_path(site):
    return Path(f"deploy/private-release/requests/{site}.json")


def validate_request(data, repo):
    site, upstream, upstream_site = SITES[repo]
    if set(data) != {"version", "upstream", "upstream_tag", "upstream_sha", "minimum_version", "database_rollback"}:
        raise ValueError("unexpected release request fields")
    target = version(data["version"], site)
    if data["upstream"] != upstream or not SHA.fullmatch(data["upstream_sha"]):
        raise ValueError("wrong source repository or commit")
    if target[:3] != version(data["upstream_tag"], upstream_site)[:3]:
        raise ValueError("release and upstream base versions differ")
    minimum = data["minimum_version"]
    if minimum is not None and version(minimum, site) >= target:
        raise ValueError("minimum version must precede target")
    if data["database_rollback"] not in ("unknown", "same-schema"):
        raise ValueError("invalid database rollback policy")
    if data["database_rollback"] == "same-schema" and minimum is None:
        raise ValueError("same-schema needs a verified source version")
    return data


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def load(repo):
    site = SITES[repo][0]
    data = validate_request(json.loads(request_path(site).read_text(encoding="utf8")), repo)
    # Upstream must actually be inherited, not merely declared in metadata.
    git("merge-base", "--is-ancestor", data["upstream_sha"], "HEAD")
    return data


def manifest(repo, digest):
    site = SITES[repo][0]
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid image digest")
    return dict(load(repo), schema=1, site=site, source_sha=git("rev-parse", "HEAD"), image=image(site), digest=digest)


if __name__ == "__main__":
    repo = os.environ["GITHUB_REPOSITORY"]
    site = SITES[repo][0]
    if sys.argv[1] == "prepare":
        # Disable inherited upstream workflows on private branches. If a sync
        # adds one, require its removal in the review before a release can run.
        allowed = {"private-release.yml", "private-sync.yml", "private-ci.yml"}
        active = {p.name for p in Path(".github/workflows").iterdir() if p.suffix in (".yml", ".yaml")}
        if active != allowed:
            raise ValueError("unexpected active workflows; review inherited workflows first")
        path = request_path(site)
        before = sys.argv[2] if len(sys.argv) > 2 else ""
        changed = not before or (SHA.fullmatch(before) and before != "0" * 40 and
                  bool(git("diff", "--name-only", before, "HEAD", "--", str(path))))
        if not changed or not path.exists():
            sys.exit(0)
        data = load(repo)
        from sync import verify_release_request
        verify_release_request(repo, data)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as output:
            print(f"site={site}\nversion={data['version']}\nimage={image(site)}", file=output)
    elif sys.argv[1] == "manifest":
        print(json.dumps(manifest(repo, sys.argv[2]), indent=2))
    elif sys.argv[1] == "lint":
        for catalog_repo, (name, _, _) in SITES.items():
            path = request_path(name)
            if path.exists():
                validate_request(json.loads(path.read_text(encoding="utf8")), catalog_repo)
    else:
        raise SystemExit("unknown command")
