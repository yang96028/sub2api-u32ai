"""Fail-closed deployment transaction. Not wired to the production socket yet.

The transport must authenticate the requester. The adapter must implement the
fixed-host operations and the process or adapter must share a deployment lock
with every other host operation that can change the service or schema.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
from uuid import uuid4

from updater import DIGEST, SHA, SITES, Rejected, matches, require, version

IMAGE = {site: f"ghcr.io/yang96028/sub2api-{site}" for site in SITES}
TERMINAL = {"succeeded", "failed_before_switch", "rolled_back", "rollback_succeeded"}
REQUIRES_INTERVENTION = {"manual_intervention"}
JOB_ID = re.compile(r"[0-9a-f]{32}")
MAX_JOURNAL = 64 * 1024 * 1024


@dataclass(frozen=True)
class Build:
    site: str
    version: str
    image: str
    digest: str
    source_sha: str

    @staticmethod
    def read(data, site):
        require(isinstance(data, dict) and site in IMAGE and data.get("site") == site,
                "release_site_mismatch")
        version(data.get("version"), site)
        require(data.get("image") == IMAGE[site] and matches(DIGEST, data.get("digest"))
                and matches(SHA, data.get("source_sha")), "release_identity_invalid")
        return Build(*(data[key] for key in ("site", "version", "image", "digest", "source_sha")))

    def reference(self):
        return f"{self.image}@{self.digest}"


class Journal:
    """Append-only JSON Lines under a dedicated, trusted state directory.

    A corrupt or partially written entry blocks future jobs rather than guessing
    whether the container was switched. The one-entry socket status record is
    not the deployment audit trail.
    """
    def __init__(self, path):
        self.path = Path(path)

    def _sync_directory(self):
        if os.name == "posix":
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def record(self, job, operation, phase, current, target, code=None):
        require(JOB_ID.fullmatch(job), "invalid_job")
        row = {"job": job, "operation": operation, "phase": phase,
               "at": datetime.now(timezone.utc).isoformat(),
               "from": current.version, "to": target.version,
               "from_digest": current.digest, "to_digest": target.digest}
        if code:
            row["code"] = code
        raw = (json.dumps(row, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            require(os.fstat(fd).st_size + len(raw) <= MAX_JOURNAL, "audit_limit_reached")
            require(os.write(fd, raw) == len(raw), "audit_write_incomplete")
            os.fsync(fd)
        finally:
            os.close(fd)
        self._sync_directory()
        return row

    def last(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            require(os.fstat(stream.fileno()).st_size <= MAX_JOURNAL, "audit_limit_reached")
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
            block = stream.read(4096)
        try:
            require(block.endswith(b"\n"), "invalid_audit_record")
            row = json.loads(block.splitlines()[-1])
            require(isinstance(row, dict) and JOB_ID.fullmatch(row.get("job", ""))
                    and row.get("operation") in ("upgrade", "rollback")
                    and isinstance(row.get("phase"), str), "invalid_audit_record")
            return row
        except (ValueError, IndexError, TypeError):
            raise Rejected("invalid_audit_record") from None


class Engine:
    def __init__(self, site, adapter, release_for_version, journal):
        require(site in IMAGE, "invalid_site")
        self.site, self.adapter = site, adapter
        self.release_for_version, self.journal = release_for_version, journal
        self.lock = threading.Lock()

    def _state(self):
        # Compare the checksum of the full migration inventory plus the adapter's
        # schema fingerprint, not just the highest migration number.
        token = self.adapter.migration_state()
        require(matches(r"[0-9a-f]{64}", token), "migration_state_unverified")
        return token

    def run(self, operation, target_version):
        require(operation in ("upgrade", "rollback"), "invalid_operation")
        target_rank = version(target_version, self.site)
        require(self.lock.acquire(blocking=False), "deployment_busy")
        try:
            previous = self.journal.last()
            require(previous is None or previous["phase"] in TERMINAL, "manual_recovery_required")
            current = Build.read(self.adapter.current(), self.site)
            current_rank = version(current.version, self.site)
            target_release = self.release_for_version(target_version)
            target = Build.read(target_release, self.site)
            require(target.version == target_version and target.digest != current.digest, "release_target_mismatch")
            if operation == "upgrade":
                require(target_rank > current_rank, "upgrade_must_be_newer")
                compatibility = target_release
            else:
                require(target_rank < current_rank and previous is not None
                        and previous["phase"] == "succeeded" and previous["operation"] == "upgrade"
                        and previous["from"] == target.version and previous["from_digest"] == target.digest
                        and previous["to"] == current.version and previous["to_digest"] == current.digest,
                        "rollback_target_not_verified")
                compatibility = self.release_for_version(current.version)
                require(Build.read(compatibility, self.site) == current, "current_release_mismatch")
            # First rollout supports no pending schema changes. Require the exact
            # source version that was qualified, not a blanket version range.
            expected_from = current.version if operation == "upgrade" else target.version
            require(compatibility.get("database_rollback") == "same-schema"
                    and compatibility.get("minimum_version") == expected_from, "database_compatibility_unverified")
            return self._apply(operation, current, target, target_release)
        finally:
            self.lock.release()

    def _apply(self, operation, current, target, target_release):
        job = uuid4().hex

        def status(phase, code=None):
            return self.journal.record(job, operation, phase, current, target, code)

        status("preflight")
        try:
            # Must verify both embedded migration sets against the live DB, host
            # resources, and same-schema permission configured by the operator.
            self.adapter.preflight(current, target, target_release)
            original_state = self._state()
            status("pulling")
            self.adapter.pull(target)
            status("backing_up")
            self.adapter.backup(job)
            require(Build.read(self.adapter.current(), self.site) == current
                    and self._state() == original_state, "preflight_state_changed")
        except (Rejected, OSError) as exc:
            return status("failed_before_switch", self._code(exc, "preflight_failed"))
        # Persist phase BEFORE switch: even a command that returned an error
        # may have replaced a container. A process crash now needs review.
        status("switching")
        try:
            self.adapter.switch(target)
            status("verifying")
            self.adapter.verify(target)
            require(Build.read(self.adapter.current(), self.site) == target
                    and self._state() == original_state, "post_switch_state_mismatch")
        except (Rejected, OSError) as exc:
            failure = self._code(exc, "post_switch_failed")
            status("checking_recovery", failure)
            try:
                require(self._state() == original_state, "rollback_schema_changed")
                status("recovering", failure)
                self.adapter.switch(current)
                self.adapter.verify(current)
                require(Build.read(self.adapter.current(), self.site) == current
                        and self._state() == original_state, "recovery_state_mismatch")
                return status("rolled_back", failure)
            except (Rejected, OSError) as rollback_error:
                return status("manual_intervention", self._code(rollback_error, "recovery_failed"))
        return status("succeeded" if operation == "upgrade" else "rollback_succeeded")

    @staticmethod
    def _code(error, fallback):
        value = str(error) if isinstance(error, Rejected) else ""
        return value if re.fullmatch(r"[a-z][a-z_]{1,63}", value) else fallback
