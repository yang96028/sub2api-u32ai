import copy
import io
import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import updater as u

SITE = "u32ai"
OLD = "v2.26.0-u32ai.2"
TAG = "v2.26.0-u32ai.10"
SHA = "a" * 40
PIN = {"source_sha": SHA, "digest": "sha256:" + "b" * 64}
MANIFEST = dict(PIN, schema=1, site=SITE, version=TAG, minimum_version=OLD,
                image="ghcr.io/yang96028/sub2api-u32ai", database_rollback="same-schema",
                upstream="ranxi2001/sub2api", upstream_tag="v2.26.0", upstream_sha="c" * 40)
CONFIG = {"site": SITE, "peer_uid": 10001, "reference_version": OLD, "allowed_releases": {TAG: PIN}}
BASE = "/repos/yang96028/sub2api-u32ai-private"
GIT_TAG = "d" * 40


def fixture():
    return {
        BASE: {"private": True, "full_name": u.SITES[SITE][0]},
        f"{BASE}/releases/tags/{TAG}": {"tag_name": TAG, "draft": False, "prerelease": False,
            "published_at": "2026-12-06T00:00:00Z", "assets": [
                {"name": u.ASSET_NAME, "id": 9, "state": "uploaded", "size": 500}]},
        f"{BASE}/git/ref/tags/{TAG}": {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": GIT_TAG}},
        f"{BASE}/git/tags/{GIT_TAG}": {"sha": GIT_TAG, "object": {"type": "commit", "sha": SHA}},
        f"{BASE}/releases/assets/9": copy.deepcopy(MANIFEST),
    }


class ValidationTests(unittest.TestCase):
    def test_numeric_versions_and_x32_inheritance(self):
        self.assertGreater(u.version(TAG, SITE), u.version(OLD, SITE))
        x32 = dict(MANIFEST, site="x32ai", version="v2.26.0-x32ai.1", upstream_tag=TAG,
                   upstream=u.SITES["u32ai"][0], image="ghcr.io/yang96028/sub2api-x32ai",
                   minimum_version=None, database_rollback="unknown")
        self.assertEqual(u.validate_manifest(x32, "x32ai", x32["version"], PIN), x32)
        with self.assertRaises(u.Rejected):
            u.validate_manifest(dict(x32, upstream_tag="v2.26.0"), "x32ai", x32["version"], PIN)

    def test_invalid_versions(self):
        for raw in (None, True, "latest", "v2.26.0-u32ai.01", "v2.26.0-u32ai.0", "v2.26.0-x32ai.1",
                    "../../v2.26.0-u32ai.1", TAG + "\n", "v2.26.0-u32ai.1234567890"):
            with self.subTest(raw=raw), self.assertRaisesRegex(u.Rejected, "invalid_version"):
                u.version(raw, SITE)

    def test_reject_manifest_mismatches(self):
        for bad in (dict(site="x32ai"), dict(image="docker.io/other"), dict(schema=True),
                    dict(source_sha="c" * 40), dict(digest="sha256:" + "0" * 64),
                    dict(upstream="Wei-Shaw/sub2api"), dict(upstream_tag="v2.27.0"),
                    dict(minimum_version=TAG), dict(minimum_version=None), dict(database_rollback="always"),
                    dict(command="not-a-request-field")):
            with self.subTest(bad=bad), self.assertRaises(u.Rejected):
                u.validate_manifest(dict(MANIFEST, **bad), SITE, TAG, PIN)

    def test_duplicate_json_and_boolean_uid(self):
        with self.assertRaisesRegex(u.Rejected, "duplicate_field"):
            u.decode(b'{"op":"status","op":"upgrade"}')
        with self.assertRaisesRegex(u.Rejected, "invalid_peer_uid"):
            u.validate_config(dict(CONFIG, peer_uid=True))
        self.assertEqual(u.validate_config(CONFIG), CONFIG)


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.github = u.GitHub("mock_token")
        self.data = fixture()

    def release(self):
        self.github.fetch = Mock(side_effect=lambda path, **_: self.data[path])
        return self.github.release(SITE, TAG, PIN)

    def test_release_annotated_or_lightweight(self):
        self.assertEqual(self.release(), MANIFEST)
        self.data[f"{BASE}/git/ref/tags/{TAG}"]["object"] = {"type": "commit", "sha": SHA}
        self.assertEqual(self.release(), MANIFEST)

    def test_wrong_visibility(self):
        self.data[BASE]["private"] = False
        with self.assertRaisesRegex(u.Rejected, "repository_visibility_or_identity_mismatch"):
            self.release()

    def test_public_catalog_is_opt_in_and_fixed_to_u32ai(self):
        public = "/repos/" + u.PUBLIC_U32_CATALOG
        metadata = {path.replace(BASE, public): data for path, data in fixture().items()}
        metadata[public] = {"private": False, "full_name": u.PUBLIC_U32_CATALOG}
        github = u.GitHub("mock_token", public_u32_catalog=True)
        github.fetch = Mock(side_effect=lambda path, **_: metadata[path])
        self.assertEqual(github.release(SITE, TAG, PIN), MANIFEST)
        with self.assertRaisesRegex(u.Rejected, "public_catalog_site_mismatch"):
            github.release("x32ai", TAG, PIN)
        metadata[public]["private"] = True
        with self.assertRaisesRegex(u.Rejected, "repository_visibility_or_identity_mismatch"):
            github.release(SITE, TAG, PIN)

    def test_public_catalog_can_fetch_without_sending_a_credential(self):
        with self.assertRaisesRegex(u.Rejected, "invalid_credential"):
            u.GitHub(None)
        github = u.GitHub(None, public_u32_catalog=True)
        response = io.BytesIO(b'{}')
        response.status = 200
        github.opener.open = Mock(return_value=response)
        self.assertEqual(github.fetch("/repos/" + u.PUBLIC_U32_CATALOG), {})
        self.assertIsNone(github.opener.open.call_args.args[0].get_header("Authorization"))

    def test_wrong_release_metadata(self):
        key = f"{BASE}/releases/tags/{TAG}"
        for bad in (dict(draft=True), dict(prerelease=True), dict(tag_name=OLD), dict(published_at=None),
                    dict(assets=[]), dict(assets=self.data[key]["assets"] * 2),
                    dict(assets=[dict(self.data[key]["assets"][0], size=u.MAX_MANIFEST + 1)])):
            with self.subTest(bad=bad), self.assertRaises(u.Rejected):
                self.data[key] = dict(fixture()[key], **bad)
                self.release()

    def test_tag_moved_and_annotated_cycle(self):
        key = f"{BASE}/git/tags/{GIT_TAG}"
        self.data[key]["object"]["sha"] = "0" * 40
        with self.assertRaisesRegex(u.Rejected, "tag_commit_mismatch"):
            self.release()
        self.data[key]["object"] = {"type": "tag", "sha": GIT_TAG}
        with self.assertRaisesRegex(u.Rejected, "invalid_git_ref"):
            self.release()

    def test_asset_redirect_only_to_known_https_cdn_without_secret(self):
        url = "https://release-assets.githubusercontent.com/fixture?opaque=1"
        response = io.BytesIO(json.dumps(MANIFEST).encode())
        response.status = 200
        self.github.opener.open = Mock(side_effect=[HTTPError("https://api.github.com", 302, "",
                                                            {"Location": url}, io.BytesIO()), response])
        self.assertEqual(self.github.fetch(f"{BASE}/releases/assets/9", asset=True), MANIFEST)
        reqs = [c.args[0] for c in self.github.opener.open.call_args_list]
        self.assertEqual(reqs[0].get_header("Authorization"), "Bearer mock_token")
        self.assertEqual(reqs[1].full_url, url)
        self.assertIsNone(reqs[1].get_header("Authorization"))
        for bad in ("http://release-assets.githubusercontent.com/", "https://evil.invalid/",
                    "https://release-assets.githubusercontent.com@evil.invalid/", "https://[bad/", None):
            with self.subTest(bad=bad):
                self.github.opener.open = Mock(side_effect=HTTPError("https://api.github.com", 302, "",
                                                                   {"Location": bad}, io.BytesIO()))
                with self.assertRaisesRegex(u.Rejected, "github_unavailable"):
                    self.github.fetch(f"{BASE}/releases/assets/9", asset=True)
                self.github.opener.open.assert_called_once()

    def test_download_size_limit(self):
        response = io.BytesIO(b" " * (u.MAX_MANIFEST + 1))
        response.status = 200
        self.github.opener.open = Mock(return_value=response)
        with self.assertRaisesRegex(u.Rejected, "github_response_too_large"):
            self.github.fetch(f"{BASE}/releases/assets/9", asset=True)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.github = Mock()
        self.github.release.return_value = copy.deepcopy(MANIFEST)
        self.state = Mock()
        self.service = u.Service(CONFIG, self.github, self.state)

    def check(self):
        return self.service.dispatch({"op": "check", "version": TAG})

    def test_no_mutating_operations_or_unlisted_requests(self):
        for op in ("upgrade", "rollback"):
            self.assertEqual(self.service.dispatch({"op": op, "version": TAG})["code"], "operation_disabled")
        with self.assertRaisesRegex(u.Rejected, "version_not_allowlisted"):
            self.service.dispatch({"op": "check", "version": "v2.26.0-u32ai.11"})
        with self.assertRaisesRegex(u.Rejected, "invalid_request_fields"):
            self.service.dispatch({"op": "check", "version": TAG, "image": MANIFEST["image"]})
        self.github.release.assert_not_called()
        self.state.write.assert_not_called()

    def test_discover_checks_highest_numeric_pinned_version(self):
        older = "v2.26.0-u32ai.9"
        config = copy.deepcopy(CONFIG)
        config["allowed_releases"][older] = config["allowed_releases"][TAG]
        service = u.Service(config, self.github, self.state)
        self.assertEqual(service.dispatch({"op": "discover"})["latest_check"]["version"], TAG)
        config["allowed_releases"].clear()
        self.assertIsNone(service.dispatch({"op": "discover"})["latest_check"])

    def test_status_hides_revoked_pin(self):
        self.state.get.return_value = self.check()["latest_check"]
        self.assertEqual(self.service.dispatch({"op": "status"})["latest_check"]["version"], TAG)
        config = dict(CONFIG, allowed_releases={})
        self.assertIsNone(u.Service(config, self.github, self.state).dispatch({"op": "status"})["latest_check"])

    def test_database_proof_is_never_assumed(self):
        for changes, code in (({}, "database_compatibility_unverified"),
                              ({"minimum_version": "v2.26.0-u32ai.3"}, "reference_below_minimum_version"),
                              ({"database_rollback": "unknown", "minimum_version": None}, "database_rollback_unknown")):
            self.github.release.return_value = dict(MANIFEST, **changes)
            result = self.check()
            self.assertTrue(result["ok"])
            self.assertFalse(result["deployment_enabled"])
            self.assertFalse(result["latest_check"]["eligible_for_upgrade"])
            self.assertEqual(result["latest_check"]["code"], code)
        self.assertEqual(self.state.write.call_args_list[0].args[0]["phase"], "checking")

    def test_failed_verification_persists_rejection(self):
        self.github.release.side_effect = u.Rejected("tag_commit_mismatch")
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual(self.state.write.call_args.args[0]["phase"], "rejected")
        self.assertNotIn("manifest", result["latest_check"])

    @patch.object(socket, 'SO_PEERCRED', 17, create=True)
    def test_peer_rejected_before_reading_or_dispatch(self):
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("iII", 17, CONFIG["peer_uid"] + 1, 500)
        u.handle(conn, CONFIG["peer_uid"], self.service)
        conn.recv.assert_not_called()
        self.state.get.assert_not_called()
        self.assertEqual(u.decode(conn.sendall.call_args.args[0])["code"], "peer_not_allowed")

    def test_oversize_and_concatenated_frames(self):
        for raw in (b"a" * (u.MAX_REQUEST + 1), b'{"op":"status"}\n{"op":"status"}\n'):
            conn = Mock()
            conn.recv.return_value = raw
            with self.assertRaisesRegex(u.Rejected, "invalid_request_frame"):
                u.read_request(conn)

    @patch.object(socket, 'SO_PEERCRED', 17, create=True)
    def test_valid_status_through_socket_handler(self):
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("iII", 17, CONFIG["peer_uid"], 500)
        conn.recv.return_value = b'{"op":"status"}\n'
        self.state.get.return_value = None
        u.handle(conn, CONFIG["peer_uid"], self.service)
        self.assertEqual(u.decode(conn.sendall.call_args.args[0]),
                         {"ok": True, "deployment_enabled": False, "latest_check": None})


@unittest.skipUnless(sys.platform == "linux", "Linux filesystem/socket controls")
class LinuxTests(unittest.TestCase):
    def test_restart_state_and_exclusive_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with u.exclusive(directory):
                with self.assertRaisesRegex(u.Rejected, "service_already_running"), u.exclusive(directory):
                    self.fail("second lock acquired")
                state = u.State(directory, SITE)
                self.assertIsNone(state.get())
                state.write({"site": SITE, "phase": "checking"})
            with u.exclusive(directory):
                state = u.State(directory, SITE)
                state.recover()
                self.assertEqual(state.get()["phase"], "interrupted")
                self.assertEqual(state.path.stat().st_mode & 0o777, 0o600)

    def test_listener_actual_peer_uid_and_stale_path_refusal(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "service.sock"
            with u.listener(path, os.getegid()) as server:
                with self.assertRaises(OSError), u.listener(path, os.getegid()):
                    self.fail("socket path replaced")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.connect(str(path))
                    client.sendall(b'{"op":"status"}\n')
                    conn, _ = server.accept()
                    with conn:
                        service = Mock()
                        service.dispatch.return_value = {"ok": True}
                        u.handle(conn, os.geteuid(), service)
                    self.assertEqual(u.decode(client.recv(1024)), {"ok": True})
                    service.dispatch.assert_called_once_with({"op": "status"})
            self.assertFalse(path.exists())

    def test_secure_read_rejects_symlink_and_world_readable_credential(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            secret = root / "secret"
            secret.write_text("mock_token", encoding="ascii")
            secret.chmod(0o644)
            with self.assertRaisesRegex(u.Rejected, "unsafe_host_file"):
                u.secure_read(secret, 100, secret=True)
            secret.chmod(0o600)
            link = root / "link"
            link.symlink_to(secret)
            with self.assertRaises(OSError):
                u.secure_read(link, 100, secret=True)


if __name__ == "__main__":
    unittest.main()
