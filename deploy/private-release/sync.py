"""Create an upstream sync PR; normal operation never force-pushes."""
import json
import os
import subprocess
from urllib.parse import quote

from release import DIGEST, SHA, SITES, git, image, load, request_path, validate_request, version


def gh(token, *args):
    return subprocess.check_output(["gh", *args], text=True, env=dict(os.environ, GH_TOKEN=token)).strip()


def git_run(*args):
    subprocess.run(["git", *args], check=True)


def git_auth(token, *args):
    import base64
    value = base64.b64encode(f"x-access-token:{token}".encode()).decode() if token else ""
    env = dict(os.environ)
    if value:
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {value}")
    subprocess.run(["git", *args], check=True, env=env)


def stable_tag(token, upstream, profile):
    entries = json.loads(gh(token, "api", "--paginate", "--slurp", f"repos/{upstream}/releases?per_page=100"))
    candidates = []
    for page in entries:
        for entry in page:
            if entry["draft"] or entry["prerelease"]:
                continue
            try:
                rank = version(entry["tag_name"], profile)
            except ValueError:
                continue
            candidates.append((rank, entry["tag_name"]))
    return max(candidates)[1] if candidates else None


def verified_upstream_sha(token, upstream, tag, upstream_site):
    release = json.loads(gh(token, "api", f"repos/{upstream}/releases/tags/{quote(tag, safe='')}"))
    if release.get("tag_name") != tag or release.get("draft") is not False or release.get("prerelease") is not False:
        raise RuntimeError("requested upstream release is not formal")
    obj = json.loads(gh(token, "api", f"repos/{upstream}/git/ref/tags/{quote(tag, safe='')}"))["object"]
    visited = set()
    while obj["type"] == "tag":
        sha = obj["sha"]
        if not SHA.fullmatch(sha) or sha in visited or len(visited) >= 5:
            raise RuntimeError("invalid or cyclic annotated upstream tag")
        visited.add(sha)
        obj = json.loads(gh(token, "api", f"repos/{upstream}/git/tags/{sha}"))["object"]
    sha = obj["sha"]
    if obj["type"] != "commit" or not SHA.fullmatch(sha):
        raise RuntimeError("upstream release did not resolve to a commit")
    if upstream_site:
        data = json.loads(gh(token, "release", "download", tag, "--repo", upstream, "--pattern", "release-manifest.json", "--output", "-"))
        if (data.get("schema"), data.get("site"), data.get("version"), data.get("source_sha"), data.get("image")) != (1, upstream_site, tag, sha, image(upstream_site)) or not DIGEST.fullmatch(data.get("digest", "")):
            raise RuntimeError("U32AI manifest and formal published tag do not agree")
    return sha


def verify_release_request(repo, request):
    _, upstream, upstream_site = SITES[repo]
    token = os.environ.get("UPSTREAM_READ_TOKEN" if upstream_site else "GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("missing scoped upstream credential")
    if verified_upstream_sha(token, upstream, request["upstream_tag"], upstream_site) != request["upstream_sha"]:
        raise RuntimeError("requested upstream commit does not match the formal release")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    site, upstream, profile = SITES[repo]
    read = os.environ.get("UPSTREAM_READ_TOKEN", "") if profile else os.environ["GITHUB_TOKEN"]
    write = os.environ["SYNC_WRITE_TOKEN"]  # repository-scoped; ordinary PR CI must trigger
    if not read or not write:
        raise RuntimeError("missing scoped sync credential")
    previous = load(repo)   # require a reviewed baseline, no implicit first release
    if not stable_tag(write, repo, site):
        raise RuntimeError("bootstrap the private baseline Release before enabling sync")
    tag = stable_tag(read, upstream, profile)
    if tag is None:
        print("No formal upstream release")
        return
    if version(tag, profile) < version(previous["upstream_tag"], profile):
        raise RuntimeError("upstream formal release is behind recorded baseline")
    ref = "refs/private-upstream/candidate"
    git_auth(read if profile else None, "fetch", "--no-tags", f"https://github.com/{upstream}.git", f"refs/tags/{tag}:{ref}")
    sha = git("rev-parse", f"{ref}^{{commit}}")
    if verified_upstream_sha(read, upstream, tag, profile) != sha:
        raise RuntimeError("fetched upstream tag differs from the formal release")
    if tag == previous["upstream_tag"]:
        if sha != previous["upstream_sha"]:
            raise RuntimeError("recorded upstream tag was moved")
        print("No new upstream release")
        return
    branch = f"codex/sync-{tag}"
    prs = json.loads(gh(write, "api", f"repos/{repo}/pulls?state=all&head={quote('yang96028:' + branch)}"))
    if prs:
        if len(prs) != 1 or prs[0]["state"] != "open":
            raise RuntimeError("a PR already existed; reopen or resolve it manually")
        print(f"Existing PR #{prs[0]['number']}; preserving reviewer changes")
        return
    git_run("config", "user.name", "Private sync automation")
    git_run("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git_run("switch", "-c", branch)
    result = subprocess.run(["git", "merge", "--no-commit", "--no-ff", sha])
    if result.returncode:
        print(git("diff", "--name-only", "--diff-filter=U"), flush=True)
        subprocess.run(["git", "merge", "--abort"], check=False)
        raise RuntimeError("upstream merge failed; nothing was pushed")
    # Inherited workflows must not run in private PRs. Stop rather than copy or
    # automatically resolve modifications to active workflows.
    if git("diff", "--cached", "--name-only", "--", ".github/workflows"):
        git_run("merge", "--abort")
        raise RuntimeError("upstream modified actions; review and open sync PR manually")
    major, minor, patch = version(tag, profile)[:3]
    previous_version = version(previous["version"], site)
    sequence = previous_version[3] + 1 if previous_version[:3] == (major, minor, patch) else 1
    proposed = f"v{major}.{minor}.{patch}-{site}.{sequence}"
    data = validate_request(dict(version=proposed, upstream=upstream, upstream_tag=tag, upstream_sha=sha,
                                 minimum_version=previous["version"], database_rollback="unknown"), repo)
    path = request_path(site)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")
    git_run("add", str(path))
    git_run("commit", "-m", f"Merge {upstream} {tag} for {proposed}")
    # No --force: if a run stopped between push and opening the PR, reuse only
    # an identical source tree and parent ancestry.
    remote = gh(write, "api", "--paginate", f"repos/{repo}/git/matching-refs/heads/{branch}",
                "--jq", f'.[] | select(.ref == "refs/heads/{branch}") | .ref')
    if remote:
        git_auth(write, "fetch", "--no-tags", "origin", f"refs/heads/{branch}:refs/private-upstream/recovery")
        old = "refs/private-upstream/recovery"
        if git("rev-parse", old + "^{tree}") != git("rev-parse", "HEAD^{tree}") or git("show", "-s", "--format=%P", old) != git("show", "-s", "--format=%P", "HEAD"):
            raise RuntimeError("existing branch differs; review it manually")
    else:
        git_auth(write, "push", "origin", f"HEAD:refs/heads/{branch}")
    print(gh(write, "pr", "create", "--repo", repo, "--base", "main", "--head", branch,
             "--title", f"Sync {tag} → {proposed}", "--body",
             f"Direct upstream: `{upstream}` `{tag}` (`{sha}`)\n\nSite version: `{proposed}`.\n\nDatabase rollback is unknown until verified. Human review required."))


if __name__ == "__main__":
    main()
