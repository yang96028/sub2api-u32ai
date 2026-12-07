"""Asynchronous, version-only bridge from the restricted socket to the engine."""
import threading

from deployment import REQUIRES_INTERVENTION, TERMINAL
from updater import Rejected, fields, require, version


class DeploymentBridge:
    def __init__(self, inspection, engine):
        self.inspection = inspection
        self.engine = engine
        self.lock = threading.Lock()
        self.pending = None
        self.result = None
        self.prior_job = None
        previous = self.engine.journal.last()
        if previous and previous.get("phase") in ("succeeded", "rollback_succeeded", "rolled_back"):
            # Read the actual image after a daemon restart, not an old config value.
            running = self.engine.adapter.current()["version"]
            version(running, self.engine.site)
            self.inspection.config["reference_version"] = running

    def dispatch(self, message):
        require(isinstance(message, dict), "invalid_request")
        operation = message.get("op")
        if operation == "deployment-status":
            require(fields(message, {"op"}), "invalid_request_fields")
            with self.lock:
                committed = self.engine.journal.last()
                job = self.result or committed
                # A durable terminal entry can briefly precede the worker's
                # update of the in-memory reference and rollback eligibility.
                # Don't tell clients to stop polling during that interval.
                if self.pending and (not job or job.get("to") != self.pending["to"]
                                     or job.get("job") == self.prior_job
                                     or job.get("phase") in TERMINAL | REQUIRES_INTERVENTION):
                    job = self.pending
                rollback_target = None
                pins = self.inspection.config["allowed_releases"]
                if (not self.pending and committed and committed.get("phase") == "succeeded"
                        and committed.get("operation") == "upgrade"
                        and committed.get("to") == self.inspection.config["reference_version"]
                        and committed.get("from_digest") and committed.get("to_digest")
                        and pins.get(committed.get("from"), {}).get("digest") == committed["from_digest"]
                        and pins.get(committed.get("to"), {}).get("digest") == committed["to_digest"]):
                    rollback_target = committed["from"]
                return {"ok": True, "deployment_job": job, "rollback_target": rollback_target}
        if operation not in ("upgrade", "rollback"):
            result = self.inspection.dispatch(message)
            latest = result.get("latest_check")
            if result.get("ok") and latest and latest.get("phase") == "verified":
                manifest = latest.get("manifest", {})
                result["deployment_enabled"] = (manifest.get("database_rollback") == "same-schema"
                    and manifest.get("minimum_version") == self.inspection.config["reference_version"])
            return result
        require(fields(message, {"op", "version"}), "invalid_request_fields")
        target = message["version"]
        version(target, self.engine.site)
        require(target in self.inspection.config["allowed_releases"], "version_not_allowlisted")
        with self.lock:
            require(self.pending is None, "deployment_busy")
            previous = self.engine.journal.last()
            self.prior_job = previous.get("job") if previous else None
            self.pending = {"operation": operation, "to": target, "phase": "queued"}
            self.result = None
            thread = threading.Thread(target=self._run, args=(operation, target), daemon=False)
            try:
                thread.start()
            except RuntimeError:
                self.pending = None
                raise Rejected("deployment_worker_unavailable") from None
        return {"ok": True, "deployment_job": {"operation": operation, "to": target, "phase": "queued"}}

    def _run(self, operation, target):
        try:
            result = self.engine.run(operation, target)
        except (Rejected, OSError) as error:
            result = {"operation": operation, "to": target, "phase": "rejected",
                      "code": self.engine._code(error, "deployment_failed")}
        except Exception:
            result = {"operation": operation, "to": target, "phase": "error",
                      "code": "inspect_deployment_journal"}
        with self.lock:
            if result.get("phase") in ("succeeded", "rollback_succeeded"):
                self.inspection.config["reference_version"] = target
            self.result, self.pending = result, None
