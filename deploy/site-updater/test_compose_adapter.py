"""Offline contract tests: never connect to Docker, GHCR, SSH, or PostgreSQL."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import compose_adapter as mod
from deployment import Build, Engine, Journal
from updater import Rejected


def digest(char):
    return "sha256:" + char * 64


SITE = "u32ai"
IMAGE = "ghcr.io/yang96028/sub2api-u32ai"
OLD = Build(SITE, "v2.26.0-u32ai.1", IMAGE, digest("a"), "1" * 40)
NEW = Build(SITE, "v2.26.0-u32ai.2", IMAGE, digest("b"), "2" * 40)
OTHER = Build("x32ai", "v2.26.0-x32ai.2", "ghcr.io/yang96028/sub2api-x32ai", digest("b"), "2" * 40)
DB = "registry.example:5000/postgres@" + digest("c")
APP_ENV = {"DATABASE_HOST": "postgres", "DATABASE_PORT": "5432", "DATABASE_DBNAME": "labdb", "DATABASE_USER": "postgres"}
MIGRATIONS = b'[["001_lab.sql","' + b"3" * 64 + b'"]]'
SCHEMA = b"\\restrict SiteUpdaterLabSchemaFingerprint\nCREATE TABLE fixture (id integer);\n\\unrestrict SiteUpdaterLabSchemaFingerprint\n"
JOB = "1" * 32


class VersionOutputTests(unittest.TestCase):
    def test_matches_real_bootstrap_console_format(self):
        output = (f"2026-12-06T03:56:54.160Z\tINFO\tstdlog\tSub2API {OLD.version} "
                  f"(commit: {OLD.source_sha}, built: 2026-12-06T03:51:18Z)\t"
                  '{"service": "sub2api", "env": "bootstrap", "legacy_stdlog": true}\n').encode()
        self.assertTrue(mod.ComposeAdapter._version_text(OLD, output))
        self.assertFalse(mod.ComposeAdapter._version_text(NEW, output))
        self.assertFalse(mod.ComposeAdapter._version_text(OLD, output.replace(b"true", b"false")))


class FakeDocker:
    def __init__(self, config):
        self.c = config
        self.active = OLD
        self.images = {OLD.reference(): digest("d"), DB: digest("f")}
        self.schema = SCHEMA
        self.rows = MIGRATIONS
        self.health = "healthy"
        self.new_health = "healthy"
        self.version = None
        self.db_started = "initial"
        self.env = APP_ENV.copy()
        self.calls = []
        self.bad_archive = False
        self.bad_restore = False
        self.changed_model = False
        self.dupe = False
        self.bad_runtime_image = False
        self.switch_error = False

    def __call__(self, argv, **kwargs):
        args = tuple(argv[5:])
        self.calls.append((args, kwargs))
        c = self.c
        if args[0] == "compose":
            assert args[1:9] == ("--project-directory", str(c.project_dir), "--project-name", c.project,
                                 "--env-file", str(c.env_file), "--file", str(c.compose_file))
            reference = kwargs["env"]["SITE_IMAGE"]
            if args[9:] == ("config", "--format", "json"):
                model = {"name": c.project, "services": {c.app: {"image": reference, "environment": self.env,
                                                              "entrypoint": None, "command": None},
                          c.postgres: {"image": DB}}}
                if self.changed_model:
                    model["services"][c.app]["privileged"] = True
                return self.json(model)
            assert args[9:] == ("up", "--detach", "--no-deps", "--no-build", "--pull", "never",
                                "--force-recreate", "--", c.app)
            self.active = {b.reference(): b for b in (OLD, NEW)}[reference]
            self.health = self.new_health if self.active == NEW else "healthy"
            return subprocess.CompletedProcess(args, int(self.switch_error), b"", b"")
        if args[:2] == ("container", "ls"):
            app = any(a == "label=com.docker.compose.service=app" for a in args)
            out = (b"1" if app else b"2") * 64 + b"\n"
            return self.ok(out * (2 if self.dupe and app else 1))
        if args[:2] == ("container", "inspect"):
            app = args[2] == "1" * 64
            ref = self.active.reference() if app else DB
            return self.json([{"Id": args[2], "Image": (digest("0") if app and self.bad_runtime_image
                               else self.images[ref]), "Config": {"Image": ref,
                               "Env": [f"{k}={v}" for k, v in self.env.items()],
                               "Labels": {"com.docker.compose.project": c.project,
                                          "com.docker.compose.service": c.app if app else c.postgres,
                                          "com.docker.compose.oneoff": "False"}},
                               "State": {"Running": True, "Status": "running", "Health": {"Status": self.health},
                                         "StartedAt": "started" if app else self.db_started},
                               "NetworkSettings": {"Networks": {c.project + "_default": {
                                   "NetworkID": "5" * 64, "Aliases": [c.app if app else c.postgres]}}}}])
        if args[:2] == ("image", "inspect"):
            return self.json([{"Id": self.images[args[2]], "RepoDigests": [args[2]]}])
        if args == ("image", "pull", NEW.reference()):
            self.images[NEW.reference()] = digest("e")
            return self.ok()
        if args[0] == "info":
            return self.json(str(c.project_dir))
        if args[-2:] == ("/app/sub2api", "-version"):
            assert kwargs["stderr"] == subprocess.STDOUT
            b = self.version or self.active
            return self.ok(f"2026/12/06 Sub2API {b.version} (commit: {b.source_sha}, built: now)\n".encode())
        if len(args) > 2 and args[2] == "psql":
            assert args[1] == "2" * 64 and "--dbname=labdb" in args
            return self.ok(self.rows if args[-1] == mod.MIGRATIONS else b"1000\n")
        if len(args) > 2 and args[2] == "pg_dump":
            if "--schema-only" in args:
                assert "--restrict-key=SiteUpdaterLabSchemaFingerprint" in args
                return self.ok(self.schema)
            assert "--format=custom" in args
            kwargs["stdout"].write(b"BROKE" if self.bad_archive else b"PGDMPtest")
            return self.ok()
        if args[:4] == ("exec", "-i", "2" * 64, "pg_restore"):
            assert args[4:] == ("--exit-on-error", "--file=/dev/null")
            # Docker inherits the OS descriptor, not Python's buffered state.
            assert os.read(kwargs["stdin"].fileno(), 64) == b"PGDMPtest"
            return subprocess.CompletedProcess(args, int(self.bad_restore), None, b"")
        raise AssertionError(args)

    @staticmethod
    def ok(out=b""):
        return subprocess.CompletedProcess([], 0, out, b"")

    def json(self, value):
        return self.ok(json.dumps(value).encode())

    def switches(self):
        return [args for args, _ in self.calls if args[0] == "compose" and args[9] == "up"]


class AdapterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        c = mod.LabConfig(SITE, "site-updater-lab-test", "app", "postgres", "labdb", "postgres", root,
                          root / "compose.yml", root / "compose.env", root / "backup",
                          Path("/usr/bin/docker"), root / "docker.sock", root / "docker-config", 1000, 1000)
        self.c = c
        c.backup_dir.mkdir()
        self.runner = FakeDocker(c)
        for patcher in (patch.object(mod.sys, "platform", "linux"),
                        patch.object(mod, "_trusted", side_effect=lambda path, *_a, **_kw: path),
                        patch.object(mod.os, "access", return_value=True),
                        patch.object(mod, "_fsync_dir"), patch.object(mod.os, "O_NOFOLLOW", 0, create=True),
                        patch.object(mod.subprocess, "run", side_effect=self.runner)):
            self.addCleanup(patcher.stop)
            patcher.start()
        self.adapter = mod.ComposeAdapter(c, {OLD: "0" * 64, NEW: "0" * 64})
        self.token = self.adapter.migration_state()
        self.adapter = mod.ComposeAdapter(c, {OLD: self.token, NEW: self.token})
        self.release = dict(asdict(NEW), minimum_version=OLD.version, database_rollback="same-schema")
        self.engine = Engine(SITE, self.adapter, lambda _: self.release, Journal(root / "journal"))
        sync = patch.object(Journal, "_sync_directory")
        self.addCleanup(sync.stop)
        sync.start()

    def prepare(self):
        self.adapter.preflight(OLD, NEW, self.release)
        self.adapter.pull(NEW)
        self.adapter.backup(JOB)

    def test_engine_success_and_fixed_argv(self):
        with patch.dict(mod.os.environ, {"DOCKER_HOST": "tcp://not-local", "COMPOSE_FILE": "other"}):
            result = self.engine.run("upgrade", NEW.version)
        self.assertEqual(result["phase"], "succeeded")
        self.assertEqual(self.adapter.current(), asdict(NEW))
        self.assertEqual(len(self.runner.switches()), 1)
        self.assertTrue((self.c.backup_dir / result["job"] / "verified.json").is_file())
        for _, kwargs in self.runner.calls:
            self.assertFalse(kwargs["shell"])
            self.assertNotIn("DOCKER_HOST", kwargs["env"])
            self.assertNotIn("COMPOSE_FILE", kwargs["env"])

    def test_health_failure_rolls_back_image_only(self):
        self.runner.new_health = "unhealthy"
        result = self.engine.run("upgrade", NEW.version)
        self.assertEqual(result["phase"], "rolled_back")
        self.assertEqual(self.runner.active, OLD)
        self.assertEqual(len(self.runner.switches()), 2)
        restores = [cmd for cmd, _ in self.runner.calls if "pg_restore" in cmd]
        self.assertEqual(len(restores), 1)
        self.assertIn("--file=/dev/null", restores[0])

    def test_failed_compose_switch_requires_manual_review(self):
        self.runner.switch_error = True
        self.assertEqual(self.engine.run("upgrade", NEW.version)["phase"], "manual_intervention")
        self.assertEqual(len(self.runner.switches()), 1)

    def test_direct_switch_is_denied(self):
        with self.assertRaisesRegex(Rejected, "lab_switch_not_authorized"):
            self.adapter.switch(NEW)
        with self.assertRaisesRegex(Rejected, "lab_build_unqualified"):
            self.adapter.switch(OTHER)
        self.assertEqual(self.runner.switches(), [])

    def test_manifest_claim_does_not_override_schema_pin(self):
        self.runner.schema = SCHEMA.replace(b"id integer", b"id bigint")
        result = self.engine.run("upgrade", NEW.version)
        self.assertEqual(result["code"], "lab_schema_unqualified")
        self.assertEqual(self.runner.switches(), [])

    def test_truncated_schema_dump_never_qualifies(self):
        self.runner.schema = SCHEMA.rsplit(b"\\unrestrict", 1)[0]
        with self.assertRaisesRegex(Rejected, "lab_schema_dump_incomplete"):
            self.adapter.migration_state()

    def test_token_changes_for_migrations_and_ddl(self):
        self.runner.rows = MIGRATIONS.replace(b"3", b"4")
        self.assertNotEqual(self.token, self.adapter.migration_state())
        self.runner.rows = MIGRATIONS
        self.runner.schema = SCHEMA.replace(b"id integer", b"id bigint")
        self.assertNotEqual(self.token, self.adapter.migration_state())

    def test_db_replacement_after_backup_is_denied(self):
        self.prepare()
        self.runner.db_started = "restarted"
        with self.assertRaisesRegex(Rejected, "lab_database_replaced"):
            self.adapter.switch(NEW)

    def test_failed_or_truncated_backups_never_switch(self):
        for attribute, code in (("bad_archive", "lab_backup_invalid"), ("bad_restore", "lab_pg_restore_failed")):
            with self.subTest(attribute=attribute):
                setattr(self.runner, attribute, True)
                self.assertEqual(self.engine.run("upgrade", NEW.version)["code"], code)
                setattr(self.runner, attribute, False)
        self.assertEqual(self.runner.switches(), [])
        self.assertEqual(list(self.c.backup_dir.glob("*/verified.json")), [])

    def test_modified_backup_is_rejected(self):
        self.prepare()
        (self.c.backup_dir / JOB / "compose.json").write_text("unverified")
        with self.assertRaisesRegex(Rejected, "lab_backup_changed"):
            self.adapter.switch(NEW)

    def test_compose_policy_changes_are_denied(self):
        self.prepare()
        self.runner.changed_model = True
        with self.assertRaisesRegex(Rejected, "lab_compose_service_invalid"):
            self.adapter.switch(NEW)

    def test_current_rejects_wrong_digest_version_and_multiple_containers(self):
        for name, value, code in (("bad_runtime_image", True, "lab_runtime_image_mismatch"),
                                  ("version", NEW, "lab_runtime_version_mismatch"),
                                  ("dupe", True, "lab_container_ambiguous")):
            with self.subTest(name=name), patch.object(self.runner, name, value):
                with self.assertRaisesRegex(Rejected, code):
                    self.adapter.current()

    def test_disk_insufficient_prevents_pull(self):
        with patch.object(mod.shutil, "disk_usage") as usage:
            usage.return_value.free = 2000
            self.assertEqual(self.engine.run("upgrade", NEW.version)["code"], "lab_disk_space_insufficient")
        self.assertFalse(any(args[:2] == ("image", "pull") for args, _ in self.runner.calls))

    def test_unexpected_registry_digest_is_rejected(self):
        self.adapter.preflight(OLD, NEW, self.release)
        original = self.runner.json

        def alter(data):
            if isinstance(data, list) and data[0].get("RepoDigests") == [NEW.reference()]:
                data[0]["RepoDigests"] = [OTHER.reference()]
            return original(data)

        with patch.object(self.runner, "json", side_effect=alter):
            with self.assertRaisesRegex(Rejected, "lab_image_digest_mismatch"):
                self.adapter.pull(NEW)
        with self.assertRaisesRegex(Rejected, "lab_backup_not_authorized"):
            self.adapter.backup(JOB)

    def test_migration_drift_disables_recovery(self):
        self.prepare()
        self.adapter.switch(NEW)
        self.runner.schema = SCHEMA.replace(b"id integer", b"id bigint")
        with self.assertRaisesRegex(Rejected, "lab_switch_state_changed"):
            self.adapter.switch(OLD)
        self.assertEqual(len(self.runner.switches()), 1)

    def test_timeout_is_sanitized(self):
        with patch.object(mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("secret", 1)):
            with self.assertRaisesRegex(Rejected, "^lab_command_timeout$"):
                self.adapter.current()
