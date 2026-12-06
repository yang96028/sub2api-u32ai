"""Linux CI fixture: real local registry, Compose, backup and deployment journal.

Only the release metadata lookup is synthetic. No GitHub/GHCR credential is used.
"""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import re
import time

from compose_adapter import ComposeAdapter, LabConfig, _hash_file
from deployment import Build, Engine, IMAGE, Journal
from deployment_bridge import DeploymentBridge
from updater import require


class RegistryFixtureAdapter(ComposeAdapter):
    """Map canonical application pins to this runner's disposable registry only."""

    def __init__(self, config, qualified, registry):
        require(re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", registry), "fixture_registry_invalid")
        self.registry = registry
        super().__init__(config, qualified)

    def _reference(self, build):
        return f"{self.registry}/sub2api-{build.site}@{build.digest}"


class FixtureInspection:
    def __init__(self, current, pins):
        self.config = {"reference_version": current.version, "allowed_releases": pins}


def run(args):
    root = args.root
    config = LabConfig(args.site, args.project, "sub2api", "postgres", "postgres", "postgres",
                       root, root / "compose.yml", root / "empty.env", root / "backups",
                       args.docker, root / "docker.sock", root / "docker-config", 256 << 20, 128 << 20)
    baseline, candidate = [Build.read({"site": args.site, "version": f"v2.26.0-{args.site}.{idx}",
                             "image": IMAGE[args.site], "digest": digest, "source_sha": args.sha}, args.site)
                           for idx, digest in enumerate((args.baseline, args.candidate), 1)]
    probe = RegistryFixtureAdapter(config, {baseline: "0" * 64}, args.registry)
    probe.verify(baseline)
    db_id = probe._database()[0]
    probe._query(db_id, "CREATE TABLE updater_rehearsal_witness (value text PRIMARY KEY)")
    probe._query(db_id, "INSERT INTO updater_rehearsal_witness VALUES ('before-upgrade')")
    schema = probe.migration_state()
    # Qualify the second digest independently before allowing use of the engine.
    # This uses the disposable fixture only; it is not the deployment under test.
    fixture = RegistryFixtureAdapter(config, {baseline: schema, candidate: schema}, args.registry)
    for build in (candidate, baseline):
        fixture._compose(build, "up", "--detach", "--no-deps", "--force-recreate", "--pull", "never", "sub2api")
        fixture.verify(build)
        require(fixture.migration_state() == schema, "fixture_schema_changed")
    adapter = RegistryFixtureAdapter(config, {baseline: schema, candidate: schema}, args.registry)
    releases = {b.version: asdict(b) for b in (baseline, candidate)}
    releases[candidate.version].update(database_rollback="same-schema", minimum_version=baseline.version)
    pins = {b.version: {"digest": b.digest, "source_sha": b.source_sha} for b in (baseline, candidate)}
    journal = Journal(root / "deployment.jsonl")
    inspection = FixtureInspection(baseline, pins)
    engine = Engine(args.site, adapter, releases.__getitem__, journal)
    bridge = DeploymentBridge(inspection, engine)
    for op, build, expected in (("upgrade", candidate, "succeeded"), ("rollback", baseline, "rollback_succeeded")):
        queued = bridge.dispatch({"op": op, "version": build.version})["deployment_job"]
        require(queued["phase"] == "queued", "fixture_not_queued")
        deadline = time.monotonic() + 350
        while time.monotonic() < deadline:
            state = bridge.dispatch({"op": "deployment-status"})
            # The journal can report a terminal phase just before the bridge
            # publishes its updated reference version and clears the pending job.
            if (state["deployment_job"]["phase"] == expected
                    and state["rollback_target"] == (baseline.version if op == "upgrade" else None)
                    and inspection.config["reference_version"] == build.version):
                break
            # Do not mistake a previous successful journal entry for this result.
            if state["deployment_job"]["phase"] in ("error", "rejected", "failed_before_switch", "manual_intervention", "rolled_back"):
                raise RuntimeError({"status": state, "phases": [json.loads(line)["phase"]
                                    for line in journal.path.read_text().splitlines()]})
            time.sleep(1)
        else:
            raise RuntimeError(state)
        job = state["deployment_job"]
        files = root / "backups" / job["job"]
        receipt = json.loads((files / "verified.json").read_text())
        expected_receipt = {name: _hash_file(files / name) for name in ("database.dump", "compose.json")}
        require(receipt == expected_receipt, "fixture_backup_receipt_mismatch")
        require(Build.read(adapter.current(), args.site) == build and adapter.migration_state() == schema,
                "fixture_verification_failed")
        expected_rows = b"before-upgrade" if op == "upgrade" else b"after-upgrade\nbefore-upgrade"
        require(adapter._database()[0] == db_id
                and adapter._query(db_id, 'SELECT value FROM updater_rehearsal_witness ORDER BY value COLLATE "C"').strip() == expected_rows,
                "fixture_database_writes_lost")
        if op == "upgrade":
            adapter._query(db_id, "INSERT INTO updater_rehearsal_witness VALUES ('after-upgrade')")
        # Recreate the bridge and recover the actual version/status from disk.
        inspection = FixtureInspection(baseline, pins)
        bridge = DeploymentBridge(inspection, engine)
        status = bridge.dispatch({"op": "deployment-status"})
        require(status["deployment_job"]["job"] == job["job"]
                and status["rollback_target"] == (baseline.version if op == "upgrade" else None)
                and inspection.config["reference_version"] == build.version, "fixture_restart_failed")
        print(f"Compose {op}: {expected}; verified digest, unchanged schema, backup receipt, persisted job and preserved database writes", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("site", "project", "sha", "registry", "baseline", "candidate"):
        parser.add_argument(name)
    for name in ("root", "docker"):
        parser.add_argument(name, type=Path)
    run(parser.parse_args())
