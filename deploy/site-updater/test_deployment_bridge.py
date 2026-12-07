import unittest
from unittest.mock import Mock, patch

from deployment_bridge import DeploymentBridge
from updater import Rejected


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tag = "v2.26.0-u32ai.2"
        self.engine = Mock(site="u32ai")
        self.engine.journal.last.return_value = None
        self.inspection = Mock(config={"allowed_releases": {self.tag: {}}})
        self.bridge = DeploymentBridge(self.inspection, self.engine)
        self.message = {"op": "upgrade", "version": self.tag}

    def test_submission_returns_before_upgrade_and_rejects_duplicate(self):
        with patch("deployment_bridge.threading.Thread") as thread:
            self.assertEqual(self.bridge.dispatch(self.message)["deployment_job"]["phase"], "queued")
            self.engine.run.assert_not_called()
            thread.return_value.start.assert_called_once()
            with self.assertRaisesRegex(Rejected, "deployment_busy"):
                self.bridge.dispatch(self.message)
        self.engine.run.return_value = {"phase": "succeeded"}
        self.bridge._run("upgrade", self.tag)
        self.assertEqual(self.bridge.dispatch({"op": "deployment-status"})["deployment_job"]["phase"], "succeeded")

    def test_terminal_journal_does_not_stop_polling_before_worker_finalizes(self):
        old = "v2.26.0-u32ai.1"
        self.inspection.config.update(reference_version=old, allowed_releases={
            old: {"digest": "old-digest"}, self.tag: {"digest": "current-digest"},
        })
        with patch("deployment_bridge.threading.Thread"):
            self.bridge.dispatch(self.message)
        committed = {"job": "new-job", "phase": "succeeded", "operation": "upgrade",
                     "from": old, "to": self.tag, "from_digest": "old-digest", "to_digest": "current-digest"}
        self.engine.journal.last.return_value = committed
        status = self.bridge.dispatch({"op": "deployment-status"})
        self.assertNotEqual(status["deployment_job"]["phase"], "succeeded")
        self.assertIsNone(status["rollback_target"])
        self.engine.run.return_value = committed
        self.bridge._run("upgrade", self.tag)
        status = self.bridge.dispatch({"op": "deployment-status"})
        self.assertEqual(status["deployment_job"], committed)
        self.assertEqual(status["rollback_target"], old)

    def test_rejects_cross_site_and_arbitrary_parameters(self):
        for message in (dict(self.message, image="anything"), dict(self.message, version="v2.26.0-x32ai.2"),
                        dict(self.message, version="v2.26.0-u32ai.3")):
            with self.assertRaises(Rejected):
                self.bridge.dispatch(message)
        self.engine.run.assert_not_called()

    def test_success_moves_reference_for_next_release(self):
        self.engine.run.return_value = {"phase": "succeeded"}
        self.bridge._run("upgrade", self.tag)
        self.assertEqual(self.inspection.config["reference_version"], self.tag)

    def test_restart_refreshes_reference_from_running_build(self):
        self.engine.journal.last.return_value = {"phase": "succeeded"}
        self.engine.adapter.current.return_value = {"version": self.tag}
        DeploymentBridge(self.inspection, self.engine)
        self.assertEqual(self.inspection.config["reference_version"], self.tag)

    def test_reads_persisted_job_after_restart(self):
        self.engine.journal.last.return_value = {"phase": "switching"}
        self.assertEqual(self.bridge.dispatch({"op": "deployment-status"})["deployment_job"]["phase"], "switching")

    def test_rollback_offer_requires_matching_immutable_pair(self):
        old = "v2.26.0-u32ai.1"
        self.inspection.config.update(reference_version=self.tag, allowed_releases={
            old: {"digest": "old-digest"}, self.tag: {"digest": "current-digest"},
        })
        self.engine.journal.last.return_value = {"phase": "succeeded", "operation": "upgrade",
                                               "from": old, "to": self.tag,
                                               "from_digest": "old-digest", "to_digest": "current-digest"}
        self.assertEqual(self.bridge.dispatch({"op": "deployment-status"})["rollback_target"], old)
        self.inspection.config["allowed_releases"][old]["digest"] = "wrong-digest"
        self.assertIsNone(self.bridge.dispatch({"op": "deployment-status"})["rollback_target"])
