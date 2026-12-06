"""Operator-only end-to-end runner for a disposable Linux Compose project."""
from argparse import ArgumentParser
import json
from pathlib import Path
import sys

from compose_adapter import ComposeAdapter, LabConfig
from deployment import Build, Engine, Journal
from updater import GitHub, Rejected, decode, exclusive, fields, require, safe_directory, secure_read

PATH_FIELDS = {"project_dir", "compose_file", "env_file", "backup_dir", "docker", "docker_socket", "docker_config"}


def build_lab_engine(config_path, state_dir, github):
    require(sys.platform == "linux", "lab_linux_required")
    require(config_path.is_absolute() and state_dir.is_absolute(), "absolute_paths_required")
    settings = decode(secure_read(config_path, 512 * 1024, secret=True))
    require(fields(settings, {"compose", "qualified"}) and isinstance(settings["compose"], dict)
            and isinstance(settings["qualified"], list), "lab_config_invalid")
    compose = dict(settings["compose"])
    require(PATH_FIELDS <= compose.keys() and all(isinstance(compose[k], str) for k in PATH_FIELDS), "lab_config_invalid")
    for key in PATH_FIELDS:
        compose[key] = Path(compose[key])
    try:
        config = LabConfig(**compose)
    except TypeError:
        raise Rejected("lab_config_invalid") from None
    pins = {}
    qualified = {}
    for entry in settings["qualified"]:
        require(fields(entry, {"build", "schema_fingerprint"}), "lab_qualification_invalid")
        build = Build.read(entry["build"], config.site)
        require(build.version not in pins, "lab_version_duplicate")
        pins[build.version] = {"source_sha": build.source_sha, "digest": build.digest}
        qualified[build] = entry["schema_fingerprint"]
    require(state_dir.resolve(strict=True) == state_dir and config.project_dir in state_dir.parents,
            "lab_path_outside_project")
    safe_directory(state_dir, private=True)

    def resolve(tag):
        require(tag in pins, "version_not_allowlisted")
        return github.release(config.site, tag, pins[tag])

    adapter = ComposeAdapter(config, qualified)
    return Engine(config.site, adapter, resolve, Journal(state_dir / "deployment.jsonl")), pins


def run(args):
    require(sys.platform == "linux", "lab_linux_required")
    require(all(p.is_absolute() for p in (args.config, args.token_file, args.state_dir)), "absolute_paths_required")
    safe_directory(args.state_dir, private=True)
    token = secure_read(args.token_file, 1024, secret=True).decode("ascii").strip()
    with exclusive(args.state_dir):
        engine, _ = build_lab_engine(args.config, args.state_dir, GitHub(token))
        return engine.run(args.operation, args.version)


def main():
    parser = ArgumentParser(description=__doc__)
    for key in ("config", "token-file", "state-dir"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("operation", choices=("upgrade", "rollback"))
    parser.add_argument("version")
    try:
        result = run(parser.parse_args())
    except Rejected as error:
        sys.exit(str(error))
    except (ValueError, OSError):
        sys.exit("lab_runner_unavailable")
    print(json.dumps(result))
    if result["phase"] not in ("succeeded", "rollback_succeeded"):
        sys.exit(1)


if __name__ == "__main__":
    main()
