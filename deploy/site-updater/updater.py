#!/usr/bin/env python3
"""Linux host-side release inspection. No deployment or rollback implementation."""
import argparse
import contextlib
import datetime
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import (HTTPRedirectHandler, ProxyHandler, Request, build_opener)

try:
    import fcntl
except ImportError:  # Platform-neutral validation can be tested off Linux.
    fcntl = None

SITES = {
    "u32ai": ("yang96028/sub2api-u32ai-private", "ranxi2001/sub2api", None),
    "x32ai": ("yang96028/sub2api-x32ai-private", "yang96028/sub2api-u32ai-private", "u32ai"),
}
PUBLIC_U32_CATALOG = "yang96028/sub2api-u32ai"
API = "https://api.github.com"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
ASSET_NAME = "release-manifest.json"
SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
NUMBER = r"(?:0|[1-9][0-9]{0,8})"
MAX_REQUEST = 1024
MAX_METADATA = 512 * 1024
MAX_MANIFEST = 8192
MANIFEST_KEYS = {"schema", "site", "version", "source_sha", "image", "digest", "minimum_version",
                 "database_rollback", "upstream", "upstream_tag", "upstream_sha"}


class Rejected(ValueError):
    """Error codes safe to expose locally; never use external strings as codes."""


def require(condition, code):
    if not condition:
        raise Rejected(code)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def fields(value, keys):
    return isinstance(value, dict) and set(value) == keys


def decode(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate_field")
            result[key] = value
        return result

    def reject_constant(_):
        raise Rejected("invalid_json")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as error:
        if isinstance(error, Rejected):
            raise
        raise Rejected("invalid_json") from None


def version(value, site):
    base = rf"({NUMBER})\.({NUMBER})\.({NUMBER})"
    suffix = rf"-{site}\.([1-9][0-9]{{0,8}})" if site else ""
    require(matches(rf"v{base}{suffix}", value), "invalid_version")
    return tuple(map(int, re.fullmatch(rf"v{base}{suffix}", value).groups()))


def validate_config(data):
    require(fields(data, {"site", "peer_uid", "reference_version", "allowed_releases"}), "invalid_config")
    site, uid = data["site"], data["peer_uid"]
    require(isinstance(site, str) and site in SITES, "invalid_site")
    require(type(uid) is int and 0 < uid < 2**32 - 1, "invalid_peer_uid")
    version(data["reference_version"], site)
    allowed = data["allowed_releases"]
    require(isinstance(allowed, dict), "invalid_allowlist")
    for tag, pin in allowed.items():
        version(tag, site)
        require(fields(pin, {"source_sha", "digest"}) and matches(SHA, pin["source_sha"])
                and matches(DIGEST, pin["digest"]), "invalid_release_pin")
    return data


def validate_manifest(data, site, tag, pin):
    require(fields(data, MANIFEST_KEYS), "invalid_manifest_fields")
    require(type(data["schema"]) is int and data["schema"] == 1, "invalid_manifest_schema")
    require(data["site"] == site and data["version"] == tag, "release_identity_mismatch")
    target = version(tag, site)
    _, upstream, upstream_site = SITES[site]
    require(data["upstream"] == upstream and matches(SHA, data["upstream_sha"]), "wrong_upstream")
    require(version(data["upstream_tag"], upstream_site)[:3] == target[:3], "wrong_upstream_base")
    require(data["image"] == f"ghcr.io/yang96028/sub2api-{site}" and matches(DIGEST, data["digest"]),
            "wrong_image")
    require(matches(SHA, data["source_sha"]) and data["source_sha"] == pin["source_sha"]
            and data["digest"] == pin["digest"], "release_pin_mismatch")
    policy = data["database_rollback"]
    require(policy in ("same-schema", "unknown"), "invalid_database_policy")
    minimum = data["minimum_version"]
    require(minimum is not None or policy == "unknown", "missing_minimum_version")
    if minimum is not None:
        require(version(minimum, site) < target, "invalid_minimum_version")
    return data


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def allowed_asset_redirect(url):
    if not isinstance(url, str) or len(url) > 8192 or not all(32 < ord(c) < 127 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.netloc in ASSET_HOSTS and parsed.path.startswith("/")
                and not parsed.fragment)
    except ValueError:
        return False


class GitHub:
    def __init__(self, token, *, public_u32_catalog=False):
        self.public_u32_catalog = public_u32_catalog
        require((token is None and public_u32_catalog) or matches(r"[A-Za-z0-9_]{1,512}", token),
                "invalid_credential")
        self.token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def fetch(self, path, *, asset=False):
        headers = {"User-Agent": "sub2api-site-updater-scaffold",
                   "Accept": "application/octet-stream" if asset else "application/vnd.github+json"}
        if self.token is not None:
            headers["Authorization"] = "Bearer " + self.token
        request = Request(API + path, headers=headers)
        try:
            response = self.opener.open(request, timeout=5)
        except http.client.HTTPException:
            raise Rejected("github_unavailable") from None
        except URLError as error:
            try:
                location = getattr(error, "headers", {}).get("Location") if getattr(error, "headers", None) else None
                require(asset and getattr(error, "code", None) == 302 and allowed_asset_redirect(location),
                        "github_unavailable")
            finally:
                if hasattr(error, "close"):
                    error.close()
            # Independently construct the CDN request without any GitHub auth headers.
            try:
                response = self.opener.open(Request(location, headers={"Accept": "application/octet-stream"}), timeout=5)
            except (URLError, http.client.HTTPException, OSError) as redirect_error:
                if hasattr(redirect_error, "close"):
                    redirect_error.close()
                raise Rejected("asset_unavailable") from None
        with response:
            require(response.status == 200, "unexpected_github_status")
            limit = MAX_MANIFEST if asset else MAX_METADATA
            deadline = time.monotonic() + 8
            chunks = bytearray()
            while True:
                require(time.monotonic() < deadline, "github_timeout")
                chunk = response.read1(min(8192, limit + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
                require(len(chunks) <= limit, "github_response_too_large")
            return decode(chunks)

    def release(self, site, tag, pin):
        require(not self.public_u32_catalog or site == "u32ai", "public_catalog_site_mismatch")
        slug = PUBLIC_U32_CATALOG if self.public_u32_catalog else SITES[site][0]
        base = f"/repos/{slug}"
        repo = self.fetch(base)
        require(isinstance(repo, dict) and repo.get("private") is (not self.public_u32_catalog)
                and repo.get("full_name") == slug, "repository_visibility_or_identity_mismatch")
        encoded_tag = quote(tag, safe="")
        release = self.fetch(f"{base}/releases/tags/{encoded_tag}")
        require(isinstance(release, dict) and release.get("draft") is False and release.get("prerelease") is False
                and release.get("tag_name") == tag and isinstance(release.get("published_at"), str)
                and bool(release["published_at"]), "release_not_formal")
        assets = release.get("assets")
        require(isinstance(assets, list) and all(isinstance(asset, dict) for asset in assets), "invalid_release_assets")
        named = [asset for asset in assets if asset.get("name") == ASSET_NAME]
        require(len(named) == 1, "manifest_asset_not_unique")
        asset = named[0]
        require(asset.get("state") == "uploaded" and type(asset.get("id")) is int and 0 < asset["id"] < 2**63
                and type(asset.get("size")) is int and 0 < asset["size"] <= MAX_MANIFEST, "invalid_manifest_asset")
        ref = self.fetch(f"{base}/git/ref/tags/{encoded_tag}")
        require(isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}", "wrong_git_ref")
        obj = ref.get("object")
        seen = set()
        for _ in range(5):
            require(isinstance(obj, dict) and matches(SHA, obj.get("sha")), "invalid_git_ref")
            sha = obj["sha"]
            if obj.get("type") == "commit":
                require(sha == pin["source_sha"], "tag_commit_mismatch")
                break
            require(obj.get("type") == "tag" and sha not in seen, "invalid_git_ref")
            seen.add(sha)
            annotation = self.fetch(f"{base}/git/tags/{sha}")
            require(isinstance(annotation, dict) and annotation.get("sha") == sha, "invalid_annotated_tag")
            obj = annotation.get("object")
        else:
            raise Rejected("tag_depth_exceeded")
        return validate_manifest(self.fetch(f"{base}/releases/assets/{asset['id']}", asset=True), site, tag, pin)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def secure_read(path, limit, *, secret=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.geteuid())
                and not info.st_mode & (0o077 if secret else 0o022), "unsafe_host_file")
        raw = handle.read(limit + 1)
    require(len(raw) <= limit, "host_file_too_large")
    return raw


class State:
    def __init__(self, directory, site):
        self.directory = directory
        self.site = site
        self.path = directory / "latest.json"

    def get(self):
        try:
            value = decode(secure_read(self.path, MAX_METADATA, secret=True))
        except FileNotFoundError:
            return None
        require(isinstance(value, dict) and value.get("site") == self.site
                and value.get("phase") in ("checking", "verified", "rejected", "interrupted"), "invalid_state")
        return value

    def write(self, value):
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".latest-", delete=False) as handle:
            candidate = Path(handle.name)
            try:
                handle.write((json.dumps(value, ensure_ascii=True) + "\n").encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(candidate, self.path)
                directory_fd = os.open(self.directory, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                candidate.unlink(missing_ok=True)
        return value

    def recover(self):
        old = self.get()
        if old and old["phase"] == "checking":
            self.write(dict(old, phase="interrupted", code="service_restarted", finished_at=now()))


class Service:
    def __init__(self, config, github, state):
        self.config, self.github, self.state = config, github, state

    def dispatch(self, msg):
        require(isinstance(msg, dict), "invalid_request")
        op = msg.get("op")
        if op == "status":
            require(fields(msg, {"op"}), "invalid_request_fields")
            latest = self.state.get()
            if latest:
                site = self.config["site"]
                tag = latest.get("version")
                pin = self.config["allowed_releases"].get(tag)
                if not pin or version(tag, site) <= version(self.config["reference_version"], site):
                    latest = None
                elif latest["phase"] == "verified":
                    validate_manifest(latest.get("manifest"), site, tag, pin)
            return {"ok": True, "deployment_enabled": False, "latest_check": latest}
        if op in ("upgrade", "rollback"):
            return {"ok": False, "code": "operation_disabled"}
        site = self.config["site"]
        if op == "discover":
            require(fields(msg, {"op"}), "invalid_request_fields")
            current = version(self.config["reference_version"], site)
            tags = ((version(tag, site), tag) for tag in self.config["allowed_releases"])
            best = max((pair for pair in tags if pair[0] > current), default=None)
            if best is None:
                return {"ok": True, "deployment_enabled": False, "latest_check": None}
            tag = best[1]
        else:
            require(op == "check" and fields(msg, {"op", "version"}), "invalid_request_fields")
            tag = msg["version"]
        target = version(tag, site)
        pin = self.config["allowed_releases"].get(tag)
        require(pin is not None, "version_not_allowlisted")
        current = version(self.config["reference_version"], site)
        require(target > current, "not_newer_than_reference")
        check = {"site": site, "version": tag, "phase": "checking", "started_at": now()}
        self.state.write(check)
        try:
            manifest = self.github.release(site, tag, pin)
            minimum = manifest["minimum_version"]
            reason = "database_compatibility_unverified"
            if manifest["database_rollback"] == "unknown":
                reason = "database_rollback_unknown"
            elif current < version(minimum, site):
                reason = "reference_below_minimum_version"
            result = dict(check, phase="verified", manifest=manifest, eligible_for_upgrade=False, code=reason)
        except (Rejected, OSError, http.client.HTTPException) as error:
            result = dict(check, phase="rejected", code=str(error) if isinstance(error, Rejected) else "github_unavailable")
        result["finished_at"] = now()
        self.state.write(result)
        return {"ok": result["phase"] == "verified", "deployment_enabled": False, "latest_check": result}


def read_request(conn):
    deadline = time.monotonic() + 2
    raw = bytearray()
    while len(raw) <= MAX_REQUEST:
        wait = deadline - time.monotonic()
        require(wait > 0, "request_timeout")
        conn.settimeout(wait)
        block = conn.recv(MAX_REQUEST + 1 - len(raw))
        if not block:
            break
        raw.extend(block)
        if b"\n" in block:
            line, _, rest = raw.partition(b"\n")
            require(not rest and len(line) < MAX_REQUEST, "invalid_request_frame")
            return decode(line)
    raise Rejected("invalid_request_frame")


def handle(conn, peer_uid, service):
    try:
        size = struct.calcsize("iII")
        _, uid, _ = struct.unpack("iII", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        require(uid == peer_uid, "peer_not_allowed")
        result = service.dispatch(read_request(conn))
    except Rejected as error:
        result = {"ok": False, "code": str(error)}
    except TimeoutError:
        result = {"ok": False, "code": "request_timeout"}
    except OSError:
        result = {"ok": False, "code": "local_io_failure"}
    try:
        conn.settimeout(2)
        conn.sendall((json.dumps(result, ensure_ascii=True) + "\n").encode("ascii"))
    except OSError:
        pass


def safe_directory(path, *, private):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & (0o077 if private else 0o027), "unsafe_service_directory")
    return info


@contextlib.contextmanager
def exclusive(directory):
    fd = os.open(directory / "service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and info.st_nlink == 1, "unsafe_lock_file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Rejected("service_already_running") from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def listener(path, gid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        try:
            os.chown(path, -1, gid)
            os.chmod(path, 0o660)
            server.listen(8)
            yield server
        finally:
            path.unlink(missing_ok=True)


def run(args):
    require(sys.platform == "linux" and fcntl is not None and hasattr(socket, "SO_PEERCRED"), "linux_required")
    require(os.geteuid() != 0, "dedicated_unprivileged_service_uid_required")
    os.umask(0o077)
    paths = (args.config, args.state_dir, args.socket_dir)
    require(all(path.is_absolute() for path in paths)
            and (args.token_file is None or args.token_file.is_absolute()), "absolute_paths_required")
    config = validate_config(decode(secure_read(args.config, MAX_METADATA)))
    require(config["peer_uid"] != os.geteuid(), "peer_uid_must_differ_from_service_uid")
    require(not args.public_u32_catalog or config["site"] == "u32ai", "public_catalog_site_mismatch")
    token = None
    if args.token_file is not None:
        try:
            token = secure_read(args.token_file, 1024, secret=True).decode("ascii").strip()
        except UnicodeError:
            raise Rejected("invalid_credential") from None
    github = GitHub(token, public_u32_catalog=args.public_u32_catalog)
    safe_directory(args.state_dir, private=True)
    socket_dir = safe_directory(args.socket_dir, private=False)
    require(not os.path.samefile(args.state_dir, args.socket_dir), "distinct_directories_required")
    with exclusive(args.state_dir), listener(args.socket_dir / "updater.sock", socket_dir.st_gid) as server:
        state = State(args.state_dir, config["site"])
        state.recover()
        service = Service(config, github, state)
        if args.lab_deployment_config is not None:
            from deployment_bridge import DeploymentBridge
            from lab_run import build_lab_engine
            engine, pins = build_lab_engine(args.lab_deployment_config, args.state_dir, github)
            require(engine.site == config["site"] and pins == config["allowed_releases"], "lab_socket_pins_mismatch")
            service = DeploymentBridge(service, engine)
        while True:
            conn, _ = server.accept()
            with conn:
                handle(conn, config["peer_uid"], service)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("config", "state-dir", "socket-dir"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--token-file", type=Path, help="required for private release catalogs")
    parser.add_argument("--public-u32-catalog", action="store_true", help="read U32AI releases from its fixed public source repository")
    parser.add_argument("--lab-deployment-config", type=Path, help="enable mutations only for a qualified disposable lab project")
    try:
        run(parser.parse_args())
    except Rejected as error:
        sys.exit(str(error))
    except OSError:
        sys.exit("local_io_failure")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
