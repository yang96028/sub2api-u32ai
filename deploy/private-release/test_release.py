import unittest

from release import validate_request, version


class VersionTests(unittest.TestCase):
    def test_numeric_comparison(self):
        self.assertLess(version("v2.9.0-u32ai.12", "u32ai"), version("v2.26.0-u32ai.2", "u32ai"))
        self.assertLess(version("v2.26.0-u32ai.2", "u32ai"), version("v2.26.0-u32ai.12", "u32ai"))

    def test_strict_site_and_version(self):
        for tag in ("v2.26.0-x32ai.1", "v2.26.0-u32ai.01", "v2.26.0-u32ai.1-rc1", "v2.026.0-u32ai.1"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                version(tag, "u32ai")

    def test_x32_requires_u32_and_same_base(self):
        repo = "yang96028/sub2api-x32ai-private"
        req = dict(version="v2.26.0-x32ai.1", upstream="yang96028/sub2api-u32ai-private",
                   upstream_tag="v2.26.0-u32ai.2", upstream_sha="a" * 40,
                   minimum_version=None, database_rollback="unknown")
        self.assertEqual(req, validate_request(req, repo))
        for changes in (dict(upstream="ranxi2001/sub2api"), dict(upstream_tag="v2.25.0-u32ai.1"),
                        dict(database_rollback="same-schema"), dict(minimum_version="v2.26.0-u32ai.1")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_request(dict(req, **changes), repo)
