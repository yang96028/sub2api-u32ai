from pathlib import Path
import tempfile
import threading
import unittest
from dataclasses import asdict

from deployment import Build, Engine, IMAGE, Journal
from updater import Rejected

SITE = "u32ai"
OLD, NEW = "v2.26.0-u32ai.9", "v2.26.0-u32ai.10"


def release(tag, letter, minimum=None, compatibility="unknown"):
    return dict(site=SITE, version=tag, image=IMAGE[SITE], digest="sha256:" + letter * 64,
                source_sha=letter * 40, minimum_version=minimum, database_rollback=compatibility)


class FakeCompose:
    def __init__(self, builds):
        self.build = Build.read(builds[OLD], SITE)
        self.schema = "a" * 64
        self.events = []
        self.fail = set()
        self.after_switch = None

    def _step(self, name):
        self.events.append(name)
        if name in self.fail:
            raise Rejected("test_failure")

    def current(self):
        return asdict(self.build)

    def migration_state(self):
        return self.schema

    def preflight(self, current, target, target_release):
        self._step("preflight")

    def pull(self, build):
        self._step("pull:" + build.reference())

    def backup(self, job):
        self._step("backup")

    def switch(self, build):
        self.build = build  # Simulate replacement even if the command then fails.
        if self.after_switch:
            self.after_switch(build)
        self._step("switch:" + build.version)

    def verify(self, build):
        self._step("verify:" + build.version)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "audit.jsonl"
        self.builds = {OLD: release(OLD, "1"), NEW: release(NEW, "2", OLD, "same-schema")}
        self.compose = FakeCompose(self.builds)
        self.journal = Journal(self.path)
        self.engine = Engine(SITE, self.compose, self.builds.__getitem__, self.journal)

    def test_upgrade_then_explicit_rollback(self):
        self.assertEqual(self.engine.run("upgrade", NEW)["phase"], "succeeded")
        self.assertEqual(self.compose.build.version, NEW)
        self.assertEqual(self.engine.run("rollback", OLD)["phase"], "rollback_succeeded")
        self.assertEqual(self.compose.build.version, OLD)
        self.assertEqual(self.journal.last()["phase"], "rollback_succeeded")
        self.assertEqual(self.compose.events, ["preflight", "pull:" + IMAGE[SITE] + "@sha256:" + "2" * 64,
                         "backup", "switch:" + NEW, "verify:" + NEW, "preflight",
                         "pull:" + IMAGE[SITE] + "@sha256:" + "1" * 64, "backup", "switch:" + OLD, "verify:" + OLD])

    def test_backup_failure_does_not_switch(self):
        self.compose.fail.add("backup")
        self.assertEqual(self.engine.run("upgrade", NEW)["phase"], "failed_before_switch")
        self.assertEqual(self.compose.build.version, OLD)
        self.assertFalse(any(event.startswith("switch:") for event in self.compose.events))

    def test_failed_switch_may_have_replaced_container(self):
        self.compose.fail.add("switch:" + NEW)
        self.assertEqual(self.engine.run("upgrade", NEW)["phase"], "rolled_back")
        self.assertEqual(self.compose.build.version, OLD)
        self.assertIn("verify:" + OLD, self.compose.events)

    def test_health_failure_uses_previous_digest_only_when_db_unchanged(self):
        self.compose.fail.add("verify:" + NEW)
        self.assertEqual(self.engine.run("upgrade", NEW)["phase"], "rolled_back")
        self.assertEqual(self.compose.build.version, OLD)
        self.assertEqual(self.compose.events.count("backup"), 1)

    def test_changed_schema_blocks_automatic_rollback(self):
        self.compose.after_switch = lambda _: setattr(self.compose, "schema", "b" * 64)
        result = self.engine.run("upgrade", NEW)
        self.assertEqual((result["phase"], result["code"]), ("manual_intervention", "rollback_schema_changed"))
        self.assertNotIn("switch:" + OLD, self.compose.events)
        with self.assertRaisesRegex(Rejected, "manual_recovery_required"):
            Engine(SITE, self.compose, self.builds.__getitem__, Journal(self.path)).run("upgrade", NEW)

    def test_incompatible_manifest_and_wrong_site_never_touch_docker(self):
        self.builds[NEW]["database_rollback"] = "unknown"
        with self.assertRaisesRegex(Rejected, "database_compatibility_unverified"):
            self.engine.run("upgrade", NEW)
        with self.assertRaisesRegex(Rejected, "invalid_version"):
            self.engine.run("upgrade", "v2.26.0-x32ai.10")
        self.assertEqual(self.compose.events, [])

    def test_restarted_job_after_switch_cannot_be_replayed(self):
        self.journal.record("1" * 32, "upgrade", "switching", Build.read(self.builds[OLD], SITE),
                            Build.read(self.builds[NEW], SITE))
        with self.assertRaisesRegex(Rejected, "manual_recovery_required"):
            Engine(SITE, self.compose, self.builds.__getitem__, Journal(self.path)).run("upgrade", NEW)
        self.assertEqual(self.compose.events, [])

    def test_concurrent_click_rejected(self):
        started, resume = threading.Event(), threading.Event()
        result = []

        def backup(_):
            started.set()
            if not resume.wait(2):
                raise Rejected("test_timeout")

        self.compose.backup = backup
        thread = threading.Thread(target=lambda: result.append(self.engine.run("upgrade", NEW)))
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            with self.assertRaisesRegex(Rejected, "deployment_busy"):
                self.engine.run("upgrade", NEW)
        finally:
            resume.set()
            thread.join(3)
        self.assertEqual(result[0]["phase"], "succeeded")

    def test_corrupt_journal_blocks_deployment(self):
        self.path.write_bytes(b'{"missing":')
        with self.assertRaisesRegex(Rejected, "invalid_audit_record"):
            self.engine.run("upgrade", NEW)
        self.assertEqual(self.compose.events, [])
