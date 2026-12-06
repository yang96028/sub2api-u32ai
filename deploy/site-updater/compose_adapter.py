"""Explicitly constructed Linux lab adapter for deployment.Engine; no socket wiring.

Use disposable data and a dedicated local Docker daemon/socket. Trusted operators
own all paths, Compose inputs and image/schema pins and hold the same exclusive
lab lock for the entire Engine run (including against out-of-band changes). The
Compose template is self-contained, uses ${SITE_IMAGE:?required} for the app,
uses the image's entrypoint and health check, and points DATABASE_HOST/PORT/DBNAME
at the same Compose PostgreSQL service inspected here. Use local socket auth in
that container and PostgreSQL tools supporting pg_dump --restrict-key.

A schema pin is the migration_state() token independently qualified against the
*exact image digest* in a disposable fixture, not a release manifest assertion.
Backups are private logical database archives plus rendered Compose config, not
cluster backups. Archive validation decodes to /dev/null; it never restores SQL.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from deployment import Build, JOB_ID
from updater import DIGEST, Rejected, matches, require

HEX = r"[0-9a-f]{64}"
SCHEMA_KEY = "SiteUpdaterLabSchemaFingerprint"
DB_IMAGE = r"[a-z0-9][a-z0-9./_:-]*@" + DIGEST
NAME = r"[a-z][a-z0-9_-]{0,62}"
MIGRATIONS = """SELECT coalesce(json_agg(json_build_array(filename, checksum)
    ORDER BY filename COLLATE "C"), '[]'::json)::text FROM public.schema_migrations"""


@dataclass(frozen=True)
class LabConfig:
    site: str
    project: str
    app: str
    postgres: str
    db_name: str
    db_user: str
    project_dir: Path
    compose_file: Path
    env_file: Path
    backup_dir: Path
    docker: Path
    docker_socket: Path
    docker_config: Path
    # Both reserves must be configured for the lab's expected image and database sizes.
    image_free_bytes: int
    backup_free_bytes: int
    health_timeout: int = 90
    public_health_url: str = ""


class RejectHealthRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_public_health(url):
    opener = build_opener(ProxyHandler({}), RejectHealthRedirect())
    try:
        with opener.open(url, timeout=5) as reply:
            raw = reply.read(2049)
            return reply.status == 200 and len(raw) <= 2048 and json.loads(raw) == {"status": "ok"}
    except (OSError, ValueError):
        return False


def _trusted(path, kind, private=False):
    require(isinstance(path, Path) and path.is_absolute() and path.resolve(strict=True) == path,
            "lab_path_untrusted")
    for part in (path, *path.parents):
        info = part.lstat()
        require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022,
                "lab_path_untrusted")
    info = path.stat()
    require(kind(info.st_mode) and (not private or not info.st_mode & 0o077), "lab_path_untrusted")
    return path


def _hash_file(path):
    with path.open("rb") as stream:
        result = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
        return result.hexdigest()


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise Rejected("lab_output_invalid") from None


class ComposeAdapter:
    def __init__(self, config: LabConfig, qualified: dict[Build, str]):
        require(sys.platform == "linux", "lab_linux_required")
        c = self.c = config
        require(matches(r"site-updater-lab-[a-z0-9][a-z0-9-]{0,40}", c.project)
                and all(matches(NAME, x) for x in (c.app, c.postgres, c.db_name, c.db_user))
                and c.app != c.postgres, "lab_identity_invalid")
        require(all(type(n) is int and n > 0 for n in (c.image_free_bytes, c.backup_free_bytes))
                and type(c.health_timeout) is int and 1 <= c.health_timeout <= 300,
                "lab_limits_invalid")
        if c.public_health_url:
            try:
                public_url = urlsplit(c.public_health_url)
                require(public_url.scheme == "https" and public_url.hostname
                        and public_url.netloc == public_url.hostname and public_url.path == "/health"
                        and not public_url.query and not public_url.fragment,
                        "lab_public_health_url_invalid")
            except ValueError:
                raise Rejected("lab_public_health_url_invalid") from None
        _trusted(c.project_dir, stat.S_ISDIR, private=True)
        for path, kind, private in ((c.compose_file, stat.S_ISREG, False),
                                    (c.env_file, stat.S_ISREG, True),
                                    (c.backup_dir, stat.S_ISDIR, True),
                                    (c.docker_socket, stat.S_ISSOCK, False),
                                    (c.docker_config, stat.S_ISDIR, True)):
            _trusted(path, kind, private)
            require(c.project_dir in path.parents, "lab_path_outside_project")
        _trusted(c.docker, stat.S_ISREG)
        require(len({c.compose_file, c.env_file}) == 2 and os.access(c.docker, os.X_OK),
                "lab_path_untrusted")
        require(isinstance(qualified, dict) and qualified, "lab_qualification_missing")
        self._pins = {}
        for build, token in qualified.items():
            require(isinstance(build, Build) and Build.read(asdict(build), c.site) == build
                    and matches(HEX, token) and self._reference(build) not in self._pins,
                    "lab_qualification_invalid")
            self._pins[self._reference(build)] = (build, token)
        self._reset()

    def _reset(self):
        self._pair = None
        self._schema = None
        self._config = None
        self._db = None
        self._receipt = None
        self._attempted = []
        self._pulled = False

    def _run(self, *args, build=None, timeout=30, stdin=None, stdout=None, strict=False, combined=False):
        c = self.c
        # Do not inherit DOCKER_HOST/CONTEXT, Compose overrides, PG settings, or proxy env.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(c.docker_config), "LANG": "C", "COMPOSE_DISABLE_ENV_FILE": "1"}
        if build is not None:
            self._pin(build)
            env["SITE_IMAGE"] = self._reference(build)
        argv = (str(c.docker), "--config", str(c.docker_config), "--host", f"unix://{c.docker_socket}", *args)
        try:
            result = subprocess.run(argv, cwd=c.project_dir, env=env, shell=False,
                                    stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                    stdout=stdout if stdout is not None else subprocess.PIPE,
                                    stderr=subprocess.STDOUT if combined else subprocess.PIPE,
                                    timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise Rejected("lab_command_timeout") from None
        if result.returncode != 0 or (strict and result.stderr):
            # Fixed operation names, never command arguments or stderr: those
            # can contain database settings or credentials.
            kind = {
                ("compose",): "compose",
                ("image", "pull"): "image_pull",
                ("info",): "docker_info",
                ("container", "ls"): "container_list",
            }
            operation = kind.get(args[:2], kind.get(args[:1], "command"))
            if args[:1] == ("exec",):
                tool = args[3] if len(args) > 3 and args[1] == "-i" else args[2]
                operation = {"pg_dump": "pg_dump", "pg_restore": "pg_restore", "psql": "psql",
                             "/app/sub2api": "app_version"}.get(tool, "command")
            raise Rejected(f"lab_{operation}_failed")
        return result.stdout

    def _compose(self, build, *args, **kwargs):
        c = self.c
        return self._run("compose", "--project-directory", str(c.project_dir), "--project-name", c.project,
                         "--env-file", str(c.env_file), "--file", str(c.compose_file), *args,
                         build=build, **kwargs)

    @staticmethod
    def _reference(build):
        return build.reference()

    def _pin(self, build):
        require(isinstance(build, Build), "lab_build_unqualified")
        pinned = self._pins.get(self._reference(build))
        require(pinned is not None and pinned[0] == build, "lab_build_unqualified")
        return pinned[1]

    def _model(self, build):
        c = self.c
        model = _json(self._compose(build, "config", "--format", "json", strict=True))
        require(isinstance(model, dict) and model.get("name") == c.project
                and isinstance(model.get("services"), dict), "lab_compose_project_invalid")
        services = model["services"]
        for spec in services.values():
            require(isinstance(spec, dict) and not any(spec.get(k) for k in (
                "build", "privileged", "devices", "network_mode", "pid", "ipc", "secrets", "configs",
                "develop", "volumes_from", "use_api_socket")), "lab_compose_service_invalid")
            require(all(isinstance(m, dict) and m.get("type") == "volume" for m in spec.get("volumes", []))
                    and all(isinstance(p, dict) and p.get("host_ip") in ("127.0.0.1", "::1")
                            for p in spec.get("ports", [])), "lab_compose_exposure_invalid")
        for section in ("networks", "volumes"):
            require(all(isinstance(v, dict) and not v.get("external") and not v.get("driver_opts")
                        and str(v.get("name", "")).startswith(c.project + "_")
                        and v.get("driver") in (None, "local" if section == "volumes" else "bridge")
                        for v in model.get(section, {}).values()), "lab_compose_resources_invalid")
        app, db = services.get(c.app, {}), services.get(c.postgres, {})
        db_ref = db.get("image")
        require(app.get("image") == self._reference(build), "lab_compose_app_image_invalid")
        # Some Compose versions render inherited image defaults explicitly as null.
        # An empty command/entrypoint list is an override, so still reject it.
        require(all(app.get(k) is None for k in ("entrypoint", "command", "healthcheck"))
                and app.get("volumes") in (None, []), "lab_compose_app_override_invalid")
        require(matches(DB_IMAGE, db_ref),
                "lab_compose_db_image_invalid")
        self._app_db(app.get("environment"))
        return model

    def _app_db(self, env):
        c = self.c
        require(isinstance(env, dict) and env.get("DATABASE_HOST") == c.postgres
                and str(env.get("DATABASE_PORT")) == "5432" and env.get("DATABASE_DBNAME") == c.db_name
                and env.get("DATABASE_USER") == c.db_user,
                "lab_database_binding_invalid")

    def _container(self, service):
        result = self._run("container", "ls", "--all", "--quiet", "--no-trunc",
                           "--filter", f"label=com.docker.compose.project={self.c.project}",
                           "--filter", f"label=com.docker.compose.service={service}",
                           "--filter", "label=com.docker.compose.oneoff=False").decode("ascii", "replace").split()
        require(len(result) == 1 and matches(HEX, result[0]), "lab_container_ambiguous")
        data = self._inspect("container", result[0])
        labels = data.get("Config", {}).get("Labels", {})
        require(data.get("Id") == result[0] and labels.get("com.docker.compose.project") == self.c.project
                and labels.get("com.docker.compose.service") == service
                and labels.get("com.docker.compose.oneoff") == "False", "lab_container_mismatch")
        require(data.get("State", {}).get("Status") == "running"
                and data["State"].get("Running") is True, "lab_container_not_running")
        return data

    def _inspect(self, kind, reference):
        obj = _json(self._run(kind, "inspect", reference))
        require(isinstance(obj, list) and len(obj) == 1 and isinstance(obj[0], dict), "lab_inspect_invalid")
        return obj[0]

    def _image_id(self, reference):
        image = self._inspect("image", reference)
        digests = image.get("RepoDigests")
        require(isinstance(digests, list) and reference in digests and matches(DIGEST, image.get("Id")),
                "lab_image_digest_mismatch")
        return image["Id"]

    def _runtime(self):
        data = self._container(self.c.app)
        conf = data["Config"]
        pin = self._pins.get(conf.get("Image"))
        require(pin is not None and data.get("Image") == self._image_id(self._reference(pin[0])),
                "lab_runtime_image_mismatch")
        values = [v.split("=", 1) for v in conf.get("Env", [])]
        require(all(len(v) == 2 for v in values) and len(dict(values)) == len(values), "lab_runtime_env_invalid")
        self._app_db(dict(values))
        return pin[0], data

    def _network(self, app, db):
        def networks(container):
            entries = container.get("NetworkSettings", {}).get("Networks", {})
            require(isinstance(entries, dict) and entries
                    and all(name.startswith(self.c.project + "_") and isinstance(v, dict)
                            for name, v in entries.items()), "lab_network_mismatch")
            return entries

        app_nets, db_nets = networks(app), networks(db)
        require(any(matches(HEX, db_nets[name].get("NetworkID"))
                    and db_nets[name]["NetworkID"] == app_nets[name].get("NetworkID")
                    and self.c.postgres in (db_nets[name].get("Aliases") or [])
                    for name in app_nets.keys() & db_nets.keys()), "lab_network_mismatch")

    def current(self):
        build, data = self._runtime()
        self._network(data, self._container(self.c.postgres))
        self._version(build, data["Id"])
        return asdict(build)

    def _version(self, build, container):
        output = self._run("exec", container, "/app/sub2api", "-version", timeout=10, combined=True)
        require(self._version_text(build, output), "lab_runtime_version_mismatch")

    @staticmethod
    def _version_text(build, output):
        identity = re.escape(f"Sub2API {build.version} (commit: {build.source_sha}, built: ".encode("ascii"))
        plain = rb"(?:^|[ \t])" + identity + rb"[^()\t]+\)$"
        structured = re.compile(rb"(?:^|\t)" + identity + rb"[^()\t]+\)\t(\{.*\})$")
        for line in output.splitlines():
            if re.search(plain, line):
                return True
            match = structured.search(line)
            if match:
                try:
                    context = json.loads(match[1])
                except ValueError:
                    continue
                if isinstance(context, dict) and context.get("legacy_stdlog") is True:
                    return True
        return False

    def _database(self):
        info = self._container(self.c.postgres)
        ref = info["Config"].get("Image")
        require(matches(DB_IMAGE, ref)
                and self._image_id(ref) == info.get("Image"), "lab_database_image_mismatch")
        started = info["State"].get("StartedAt")
        require(isinstance(started, str) and started, "lab_database_identity_invalid")
        identity = (info["Id"], started, ref)
        require(self._db is None or identity == self._db, "lab_database_replaced")
        return identity

    def _pg(self, db, tool, *args, **kwargs):
        return self._run("exec", db, tool, "--no-password", "--host=/var/run/postgresql", "--port=5432",
                         "--username=" + self.c.db_user, "--dbname=" + self.c.db_name, *args, strict=True, **kwargs)

    def _query(self, db, sql):
        return self._pg(db, "psql", "-XAt", "--set=ON_ERROR_STOP=1", "--command", sql)

    def migration_state(self):
        db = self._database()
        rows = _json(self._query(db[0], MIGRATIONS))
        require(isinstance(rows, list) and rows and all(isinstance(r, list) and len(r) == 2
                and matches(r"[0-9A-Za-z_.-]+\.sql", r[0]) and matches(HEX, r[1]) for r in rows)
                and len({r[0] for r in rows}) == len(rows), "lab_migrations_invalid")
        schema = self._pg(db[0], "pg_dump", "--schema-only", "--format=plain", "--lock-wait-timeout=5s",
                          "--restrict-key=" + SCHEMA_KEY, timeout=60)
        # Validate pg_dump's matching control records, not a human-readable
        # footer comment whose wording may change between PostgreSQL builds.
        key = SCHEMA_KEY.encode("ascii")
        lines = schema.strip().splitlines()
        require(b"\\restrict " + key in lines and bool(lines) and lines[-1] == b"\\unrestrict " + key,
                "lab_schema_dump_incomplete")
        require(self._database() == db, "lab_database_replaced")
        require(_json(self._query(db[0], MIGRATIONS)) == rows, "lab_migration_ledger_changed")
        return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode() + b"\0" + schema).hexdigest()

    def _model_hash(self, build):
        model = self._model(build)
        model["services"][self.c.app]["image"] = "<pinned-by-adapter>"
        return hashlib.sha256(json.dumps(model, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _disk(self, db):
        raw = self._query(db, "SELECT pg_database_size(current_database())").strip()
        require(raw.isdigit() and 0 < len(raw) <= 20 and int(raw) > 0, "lab_database_size_invalid")
        docker_root = _json(self._run("info", "--format", "{{json .DockerRootDir}}"))
        require(isinstance(docker_root, str) and Path(docker_root).is_absolute()
                and Path(docker_root).is_dir(), "lab_docker_disk_unverified")
        reserve = max(self.c.backup_free_bytes, 2 * int(raw))
        same = Path(docker_root).stat().st_dev == self.c.backup_dir.stat().st_dev
        require(shutil.disk_usage(docker_root).free >= self.c.image_free_bytes + (reserve if same else 0)
                and shutil.disk_usage(self.c.backup_dir).free >= reserve, "lab_disk_space_insufficient")

    def preflight(self, current, target, target_release):
        self._reset()
        require(self._pin(current) == self._pin(target) and current != target
                and Build.read(target_release, self.c.site) == target, "lab_compatibility_unverified")
        require(Build.read(self.current(), self.c.site) == current, "lab_current_changed")
        config = self._model_hash(current)
        require(self._model_hash(target) == config, "lab_compose_changed")
        db = self._database()
        require(self._model(current)["services"][self.c.postgres]["image"] == db[2], "lab_database_binding_invalid")
        token = self.migration_state()
        require(token == self._pin(current) and self._database() == db, "lab_schema_unqualified")
        self._disk(db[0])
        self._pair, self._schema, self._config, self._db = (current, target), token, config, db

    def pull(self, target):
        require(self._pair is not None and self._pair[1] == target and not self._attempted, "lab_preflight_required")
        self._pulled = False
        self._run("image", "pull", self._reference(target), timeout=600)
        self._image_id(self._reference(target))
        self._pulled = True

    def backup(self, job_id):
        require(matches(JOB_ID, job_id) and self._pulled and self._receipt is None and not self._attempted,
                "lab_backup_not_authorized")
        c = self.c
        _trusted(c.backup_dir, stat.S_ISDIR, private=True)
        current = self._pair[0]
        require(self._model_hash(current) == self._config and self.migration_state() == self._schema,
                "lab_backup_state_changed")
        db = self._database()[0]
        self._disk(db)
        folder = c.backup_dir / job_id
        folder.mkdir(mode=0o700)  # Exclusive; a failed attempt is left for lab operator inspection.
        paths = [folder / name for name in ("database.dump", "compose.json")]
        with self._new(paths[0]) as stream:
            self._pg(db, "pg_dump", "--format=custom", "--lock-wait-timeout=5s", stdout=stream, timeout=600)
            stream.flush()
            os.fsync(stream.fileno())
        with paths[0].open("rb") as stream:
            require(stream.read(5) == b"PGDMP" and paths[0].stat().st_size > 5, "lab_backup_invalid")
        # Reopen rather than rewinding the buffered reader. A Python seek
        # within its read buffer need not rewind the OS descriptor inherited
        # by Docker, which could leave pg_restore reading a truncated archive.
        with paths[0].open("rb", buffering=0) as stream:
            self._run("exec", "-i", db, "pg_restore", "--exit-on-error", "--file=/dev/null",
                      stdin=stream, stdout=subprocess.DEVNULL, timeout=600, strict=True)
        with self._new(paths[1]) as stream:
            stream.write(json.dumps(self._model(current), sort_keys=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
        receipt = {p.name: _hash_file(p) for p in paths}
        marker = folder / "verified.json"
        with self._new(marker) as stream:
            stream.write(json.dumps(receipt, sort_keys=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_dir(folder)
        _fsync_dir(c.backup_dir)
        self._receipt = {p: receipt[p.name] for p in paths} | {marker: _hash_file(marker)}

    @staticmethod
    def _new(path):
        return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb")

    def switch(self, build):
        self._pin(build)
        require(self._receipt is not None and self._pair is not None and
                ((not self._attempted and build == self._pair[1]) or self._attempted == [self._pair[1]]
                 and build == self._pair[0]), "lab_switch_not_authorized")
        require(all(_hash_file(_trusted(p, stat.S_ISREG, private=True)) == h for p, h in self._receipt.items()),
                "lab_backup_changed")
        require(self._model_hash(build) == self._config and self.migration_state() == self._schema,
                "lab_switch_state_changed")
        if not self._attempted:
            require(Build.read(self.current(), self.c.site) == self._pair[0], "lab_current_changed")
        self._image_id(self._reference(build))
        if not self._attempted:
            self._image_id(self._reference(self._pair[0]))
        self._attempted.append(build)
        try:
            self._compose(build, "up", "--detach", "--no-deps", "--no-build", "--pull", "never",
                          "--force-recreate", "--", self.c.app, timeout=120)
        except (Rejected, OSError):
            # A failed CLI may have left daemon operations in flight. Do not race it.
            self._receipt = None
            raise

    def verify(self, build):
        self._pin(build)
        until = time.monotonic() + self.c.health_timeout
        while True:
            actual, data = self._runtime()
            require(actual == build, "lab_runtime_image_mismatch")
            health = data["State"].get("Health", {}).get("Status")
            if health == "healthy":
                self._version(build, data["Id"])
                if not self.c.public_health_url or check_public_health(self.c.public_health_url):
                    return
            require(health in ("starting", "healthy") and time.monotonic() < until, "lab_health_failed")
            time.sleep(1)
