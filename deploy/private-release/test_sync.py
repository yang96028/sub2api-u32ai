import json
from unittest import TestCase
from unittest.mock import patch

from sync import verified_upstream_sha


class SyncTests(TestCase):
    def test_formal_annotated_tag_and_site_manifest(self):
        sha, tag_sha = "a" * 40, "b" * 40
        tag = "v2.26.0-u32ai.10"
        formal = {"tag_name": tag, "draft": False, "prerelease": False}
        manifest = {"schema": 1, "site": "u32ai", "version": tag, "source_sha": sha,
                    "image": "ghcr.io/yang96028/sub2api-u32ai", "digest": "sha256:" + "c" * 64}
        values = [formal, {"object": {"type": "tag", "sha": tag_sha}},
                  {"object": {"type": "commit", "sha": sha}}, manifest]
        with patch("sync.gh", side_effect=map(json.dumps, values)) as gh:
            self.assertEqual(verified_upstream_sha("mock", "owner/repo", tag, "u32ai"), sha)
            self.assertEqual(gh.call_count, 4)
        with patch("sync.gh", side_effect=map(json.dumps, values[:-1] + [dict(manifest, source_sha=tag_sha)])):
            with self.assertRaisesRegex(RuntimeError, "manifest and formal"):
                verified_upstream_sha("mock", "owner/repo", tag, "u32ai")

    def test_release_must_be_formal_and_tag_cannot_cycle(self):
        tag, sha = "v2.26.0", "b" * 40
        formal = {"tag_name": tag, "draft": False, "prerelease": False}
        for field in ("draft", "prerelease"):
            with patch("sync.gh", return_value=json.dumps(dict(formal, **{field: True}))) as gh:
                with self.assertRaisesRegex(RuntimeError, "not formal"):
                    verified_upstream_sha("mock", "owner/repo", tag, None)
                self.assertEqual(gh.call_count, 1)
        obj = {"object": {"type": "tag", "sha": sha}}
        with patch("sync.gh", side_effect=map(json.dumps, [formal, obj, obj])):
            with self.assertRaisesRegex(RuntimeError, "cyclic"):
                verified_upstream_sha("mock", "owner/repo", tag, None)
